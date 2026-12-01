"""海螺（MiniMax Hailuo）官方异步视频适配器（F-3）。

铁律：**断点续跑零重复扣费**。视频生成按次付费，提交一次就扣一次费；因此本适配器把
任务台账持久化到 `<out_dir>/minimax_tasks.json`（先写 `.part` 再 `os.replace` 原子落盘）：

- 首次提交 `POST /v1/video_generation` 拿到 `task_id` 后**立刻**原子写台账（哪怕下一毫秒
  进程强杀，重跑也只轮询不重提）；
- 同 `shot_id` 已有未完成任务：7 天内直接轮询该 `task_id`，绝不重新提交；超过 7 天标记
  `EXPIRED` 并抛 `TaskExpiredError`（明确告知已失效，不静默重提扣费）；
- 轮询拿到 `file_id` 后**立刻**换取下载链接并下载（防链接过期），经 ffprobe 验有视频流后
  原子落盘，台账更新为 `DOWNLOADED`。

凭据门：要求 `MINIMAX_API_KEY` 非空且不为 `REPLACE`（可选 `MINIMAX_API_BASE`），
缺凭据或 `REPLACE` 构造即抛含 `BLOCKED-CRED` 的中文 RuntimeError。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

TASK_EXPIRY_SECONDS = 7 * 86400
DEFAULT_MODEL = "MiniMax-Hailuo-2.3"
DEFAULT_RESOLUTION = "1080P"
DEFAULT_API_BASE = "https://api.minimax.io"
DEFAULT_POLL_INTERVAL = 3.0
DEFAULT_MAX_POLLS = 200
TASKS_FILENAME = "minimax_tasks.json"

STATUS_SUBMITTED = "SUBMITTED"
STATUS_PROCESSING = "PROCESSING"
STATUS_DOWNLOADED = "DOWNLOADED"
STATUS_FAILED = "FAILED"
STATUS_EXPIRED = "EXPIRED"
# 已提交且可复用 task_id 的状态（含已下载）：续跑只轮询/重下，绝不重复提交扣费。
# 仅 FAILED / EXPIRED 允许重新提交（前者未产出成品，后者已明确失效需人删台账）。
_RESUMABLE = {STATUS_SUBMITTED, STATUS_PROCESSING, STATUS_DOWNLOADED}


class TaskExpiredError(RuntimeError):
    """既有任务超过 7 天失效：不静默重提扣费。"""


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_iso(raw):
    try:
        return datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None


def _open(req, url, timeout=60):
    host = (urlparse(url).hostname or "").lower()
    if host in {"127.0.0.1", "localhost", "::1"}:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def _guard_credentials():
    key = os.environ.get("MINIMAX_API_KEY", "").strip()
    if not key:
        raise RuntimeError(
            "缺海螺视频凭据：MINIMAX_API_KEY 未设置——请设置 MINIMAX_API_KEY=<你的 key> 后重跑，"
            "或改用 RehearsalVideoAdapter 走零费演练（真实渲染不可用，BLOCKED-CRED）")
    if key == "REPLACE":
        raise RuntimeError(
            "海螺视频凭据仍是 REPLACE 占位：请填 MINIMAX_API_KEY=<真实 key> 后重跑；"
            "或改用 RehearsalVideoAdapter 走零费演练（真实渲染不可用，BLOCKED-CRED）")
    base = os.environ.get("MINIMAX_API_BASE", "").strip() or DEFAULT_API_BASE
    return key, base.rstrip("/")


class MiniMaxTaskLedger:
    """持久化任务台账：先写 `.part` 再 `os.replace` 原子落盘。"""

    def __init__(self, out_dir):
        self.path = Path(out_dir) / TASKS_FILENAME

    def _load(self):
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def write(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".part")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def get(self, shot_id):
        return self._load().get(shot_id)

    def put(self, shot_id, record):
        data = self._load()
        data[shot_id] = record
        self.write(data)
        return record


def _prompt_sha256(prompt):
    return hashlib.sha256((prompt or "").encode("utf-8")).hexdigest()


class MiniMaxHailuoVideoAdapter:
    """海螺异步视频适配器：台账防重提 + 7 天失效 + 立刻下载。"""

    def __init__(self, out_dir=None, *, model=DEFAULT_MODEL, resolution=DEFAULT_RESOLUTION,
                 poll_interval=DEFAULT_POLL_INTERVAL, max_polls=DEFAULT_MAX_POLLS,
                 sleep_fn=None, timeout=60):
        self.api_key, self.api_base = _guard_credentials()
        self.model = model
        self.resolution = resolution
        self.poll_interval = float(poll_interval)
        self.max_polls = int(max_polls)
        self.sleep_fn = sleep_fn or time.sleep
        self.timeout = timeout
        self._ledger = MiniMaxTaskLedger(out_dir) if out_dir is not None else None

    # ------------------------------------------------------------- HTTP 原语
    def _post(self, path, body):
        url = f"{self.api_base}{path}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Authorization", f"Bearer {self.api_key}")
        req.add_header("Content-Type", "application/json")
        with _open(req, url, self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _get(self, path):
        url = f"{self.api_base}{path}"
        req = urllib.request.Request(url, method="GET")
        req.add_header("Authorization", f"Bearer {self.api_key}")
        with _open(req, url, self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    # ------------------------------------------------------------- 台账
    def _record(self, shot_id, **fields):
        base = {"shot_id": shot_id, "created_at": _now_iso(),
                "task_id": None, "prompt_sha256": "", "model": self.model,
                "status": STATUS_SUBMITTED, "file_id": None, "clip_path": None}
        base.update(fields)
        return base

    # ------------------------------------------------------------- 主流程
    def generate(self, shot):
        if self._ledger is None:
            raise RuntimeError("MiniMaxHailuoVideoAdapter 需要 out_dir 才能持久化任务台账")
        shot_id = shot["shot_id"]
        prompt = shot.get("prompt", "")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("EMPTY_PROMPT: 镜头缺真实 prompt，拒绝发送视频渲染请求（空请求不得付费出片）")

        existing = self._ledger.get(shot_id)
        task_id = None
        if existing and existing.get("status") in _RESUMABLE and existing.get("task_id"):
            created = _parse_iso(existing.get("created_at"))
            age = (datetime.now(timezone.utc) - created).total_seconds() if created else 0.0
            if age > TASK_EXPIRY_SECONDS:
                expired = dict(existing)
                expired["status"] = STATUS_EXPIRED
                self._ledger.put(shot_id, expired)
                raise TaskExpiredError(
                    f"海螺任务 {existing.get('task_id')}（镜头 {shot_id}）创建于 "
                    f"{existing.get('created_at')}，已超 7 天失效，不静默重提扣费。"
                    "如需重新生成，请先删除台账中该镜任务记录后重跑。")
            task_id = existing["task_id"]  # 7 天内：只轮询，绝不重提

        if task_id is None:
            task_id = self._submit(shot, shot_id, prompt)

        file_id = self._poll(task_id, shot_id)
        clip_path = self._download(file_id, shot_id, shot)
        rec = self._ledger.get(shot_id) or self._record(shot_id)
        rec.update({"status": STATUS_DOWNLOADED, "file_id": file_id, "clip_path": clip_path})
        self._ledger.put(shot_id, rec)
        return clip_path

    def _submit(self, shot, shot_id, prompt):
        body = {
            "model": self.model,
            "prompt": prompt,
            "duration": int(shot.get("duration") or 6),
            "resolution": shot.get("resolution") or self.resolution,
        }
        ref = shot.get("first_frame_image") or shot.get("ref_image")
        if ref:
            body["first_frame_image"] = ref
        resp = self._post("/v1/video_generation", body)
        task_id = resp.get("task_id") or (resp.get("data") or {}).get("task_id")
        if not task_id:
            raise RuntimeError(f"海螺提交未返回 task_id：{resp!r}")
        # 立刻原子写台账：哪怕下一毫秒进程强杀，重跑也只轮询不重提
        rec = self._record(shot_id, task_id=task_id, prompt_sha256=_prompt_sha256(prompt),
                           status=STATUS_SUBMITTED)
        self._ledger.put(shot_id, rec)
        return task_id

    def _poll(self, task_id, shot_id):
        query = "/v1/query/video_generation?" + urllib.parse.urlencode({"task_id": task_id})
        for attempt in range(self.max_polls):
            resp = self._get(query)
            status = resp.get("status") or (resp.get("data") or {}).get("status")
            if status == "Success":
                file_id = resp.get("file_id") or (resp.get("data") or {}).get("file_id")
                if not file_id:
                    raise RuntimeError(f"海螺任务成功但缺 file_id：{resp!r}")
                rec = self._ledger.get(shot_id) or self._record(shot_id, task_id=task_id)
                rec.update({"status": STATUS_PROCESSING, "file_id": file_id})
                self._ledger.put(shot_id, rec)
                return file_id
            if status == "Fail":
                rec = self._ledger.get(shot_id) or self._record(shot_id, task_id=task_id)
                rec["status"] = STATUS_FAILED
                self._ledger.put(shot_id, rec)
                raise RuntimeError(f"海螺任务 {task_id} 生成失败（status=Fail）：{resp!r}")
            rec = self._ledger.get(shot_id) or self._record(shot_id, task_id=task_id)
            if rec.get("status") != STATUS_PROCESSING:
                rec["status"] = STATUS_PROCESSING
                self._ledger.put(shot_id, rec)
            if attempt < self.max_polls - 1:
                self.sleep_fn(self.poll_interval)
        raise RuntimeError(f"海螺任务 {task_id} 轮询 {self.max_polls} 次仍未成功")

    def _download(self, file_id, shot_id, shot=None):
        query = "/v1/files/retrieve?" + urllib.parse.urlencode({"file_id": file_id})
        resp = self._get(query)
        url = _extract_download_url(resp)
        if not url:
            raise RuntimeError(f"海螺文件 {file_id} 未返回下载链接：{resp!r}")
        req = urllib.request.Request(url, method="GET")
        with _open(req, url, self.timeout) as dl:
            raw = dl.read()
        if not raw:
            raise RuntimeError(f"海螺文件 {file_id} 下载为空：{url}")
        if shot and shot.get("_clip_path"):
            clip_path = Path(shot["_clip_path"])
        else:
            clip_path = Path(self._ledger.path).parent / "clips" / f"{shot_id}.mp4"
        clip_path.parent.mkdir(parents=True, exist_ok=True)
        from .adapters import _write_bytes_atomic_validated
        return _write_bytes_atomic_validated(
            clip_path, raw, "video", is_stub_allowed=False, use_ffprobe=True)


def _extract_download_url(resp):
    """兼容 file.download_url、content.url、download_url 三种返回形态。"""
    if not isinstance(resp, dict):
        return None
    file_obj = resp.get("file")
    if isinstance(file_obj, dict) and file_obj.get("download_url"):
        return file_obj["download_url"]
    content = resp.get("content")
    if isinstance(content, dict) and content.get("url"):
        return content["url"]
    if resp.get("download_url"):
        return resp["download_url"]
    data = resp.get("data")
    if isinstance(data, dict):
        return _extract_download_url(data)
    return None
