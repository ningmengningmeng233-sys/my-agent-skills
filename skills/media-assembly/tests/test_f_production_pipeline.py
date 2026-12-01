# -*- coding: utf-8 -*-
"""F 线（成片合成最后一公里）端到端与契约测试，全部断网离线可跑通。

覆盖 F-1 ~ F-11：
- F-1  付费前批量预览 + 5 元硬上限拦截；
- F-2  Edge-TTS 适配器（版本守卫 / 节流 / SRT 时间轴 / 异步流式）；
- F-3  海螺异步视频适配器（台账防重提交 / 7 天失效 / 立刻下载 / 本地 http.server 模拟）；
- F-4~F-8 真实 FFmpeg 端到端（规范化对齐、拼片、字幕、-14 LUFS、ffprobe 校验）；
- F-9  assemble-mode 四路行为；
- F-10 examples/3-shot-demo 零费演练；
- F-11 delivery_manifest.json SHA-256 与磁盘实算一致。

真实 FFmpeg 用例在缺 ffmpeg/ffprobe 的环境自动 skip，但本机与 CI 均安装，实际会真跑。
"""
import hashlib
import http.server
import json
import os
import socketserver
import threading
from pathlib import Path

import pytest

from renderplan import adapters as AD
from renderplan import stages as ST
from renderplan import ffmpeg_pipeline as FP
from renderplan.adapters import (
    RehearsalVideoAdapter,
    SyntheticTtsAdapter,
    MiniMaxHailuoVideoAdapter,
    EdgeTtsAdapter,
    _write_bytes_atomic_validated,
)
from renderplan.plan import build_plan, load_json
from renderplan.preview import (
    DEFAULT_BUDGET_CAP_CNY,
    DEFAULT_UNIT_COST_CNY,
    BudgetConfirmationRequired,
    build_batch_preview,
    enforce_spend_gate,
)

ROOT = Path(__file__).resolve().parent.parent
FIX = Path(__file__).resolve().parent / "fixtures"
HAVE_FFMPEG = bool(FP.find_ffmpeg() and FP.find_ffprobe())
requires_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="缺 ffmpeg/ffprobe，跳过真实拼片用例")


# --------------------------------------------------------------------------- 夹具
@pytest.fixture
def plan3(storyboard_dict, dubbing_path, asset_ledger_path):
    return build_plan(storyboard_dict, dubbing=load_json(dubbing_path),
                      asset_ledger=load_json(asset_ledger_path))


def _make_mp4(path, *, w, h, duration, fps=30, color="red", with_audio=True):
    """用真实 FFmpeg 造一个指定分辨率/时长的真 MP4（含真音轨）。"""
    ff = FP.find_ffmpeg()
    vf = f"color=c={color}:s={w}x{h}:r={fps}:d={duration}"
    cmd = [ff, "-y", "-v", "error", "-f", "lavfi", "-i", vf]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=330:sample_rate=48000"]
        cmd += ["-t", str(duration), "-c:a", "aac", "-b:a", "128k"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", str(path)]
    FP._run(cmd)
    return path


def _make_wav(path, *, duration, freq=440):
    """用真实 FFmpeg 造一段可听音调 48kHz 立体声 WAV（便于实测 LUFS）。"""
    ff = FP.find_ffmpeg()
    FP._run([ff, "-y", "-v", "error", "-f", "lavfi",
             "-i", f"sine=frequency={freq}:sample_rate=48000",
             "-t", str(duration), "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le", str(path)])
    return path


# =========================================================================== F-1 预览与预算门
def test_f1_preview_reports_shot_count_and_estimated_cost(plan3):
    pv = build_batch_preview(plan3, budget_cap_cny=DEFAULT_BUDGET_CAP_CNY,
                              unit_cost_cny=DEFAULT_UNIT_COST_CNY)
    assert pv["shot_count"] == 3
    assert len(pv["shots"]) == 3
    for row in pv["shots"]:
        assert row["shot_id"]
        assert "prompt" in row and "estimated_cost_cny" in row
        assert "ref_images" in row and "resolution" in row
    # 估价 = Σ 时长 × 单价
    expected = round(sum(s["duration"] for s in plan3["shots"]) * DEFAULT_UNIT_COST_CNY, 2)
    assert pv["total_estimated_cost_cny"] == expected
    assert pv["budget_cap_cny"] == DEFAULT_BUDGET_CAP_CNY
    assert isinstance(pv["summary_text"], str) and "合计" in pv["summary_text"]


def test_f1_requires_confirmation_before_any_paid_request(plan3):
    pv = build_batch_preview(plan3)
    assert pv["requires_confirmation"] is True
    with pytest.raises(BudgetConfirmationRequired):
        enforce_spend_gate(pv, confirmed=False)


def test_f1_blocks_over_budget_even_when_confirmed(plan3):
    # 单价调大制造超预算，即便 confirmed=True 也必须硬停
    pv = build_batch_preview(plan3, budget_cap_cny=DEFAULT_BUDGET_CAP_CNY,
                              unit_cost_cny=10.0)
    assert pv["exceeds_budget"] is True
    with pytest.raises(BudgetConfirmationRequired):
        enforce_spend_gate(pv, confirmed=True)


def test_f1_explicit_over_budget_allows(plan3):
    pv = build_batch_preview(plan3, unit_cost_cny=10.0)
    assert enforce_spend_gate(pv, confirmed=True, allow_over_budget=True) is True
    # 预算内 + 确认 → 放行
    ok = build_batch_preview(plan3, unit_cost_cny=0.1)
    assert enforce_spend_gate(ok, confirmed=True) is True


def test_f1_cli_preview_writes_json(tmp_path, storyboard_path, dubbing_path, asset_ledger_path):
    from renderplan.cli import main
    pf = tmp_path / "plan.json"
    assert main(["plan", "--storyboard", str(storyboard_path), "--dubbing", str(dubbing_path),
                 "--asset-ledger", str(asset_ledger_path), "--out", str(pf)]) == 0
    out = tmp_path / "preview.json"
    assert main(["preview", "--plan", str(pf), "--out", str(out)]) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["shot_count"] == 3
    assert "summary_text" in data


def test_f1_cli_minimax_blocks_without_confirm(
        tmp_path, storyboard_path, dubbing_path, asset_ledger_path, monkeypatch):
    """--video-provider minimax 未 --confirm-spend → exit 2，且不触达付费接口。"""
    from renderplan.cli import main
    monkeypatch.setenv("MINIMAX_API_KEY", "real-test-key")
    pf = tmp_path / "plan.json"
    assert main(["plan", "--storyboard", str(storyboard_path), "--dubbing", str(dubbing_path),
                 "--asset-ledger", str(asset_ledger_path), "--out", str(pf)]) == 0
    rc = main(["run", "--plan", str(pf), "--stage", "video", "--video-provider", "minimax",
               "--out", str(tmp_path / "run")])
    assert rc == 2
    assert not (tmp_path / "run" / "clips").exists() or \
        not list((tmp_path / "run" / "clips").glob("*.mp4"))


# =========================================================================== F-2 Edge-TTS
def test_f2_boundaries_to_srt_three_lines_accurate():
    from renderplan.tts_edge import boundaries_to_srt
    boundaries = [
        {"offset_sec": 0.0, "duration_sec": 1.2, "text": "你还记得这条渡口吗？"},
        {"offset_sec": 1.2, "duration_sec": 1.5, "text": "票还在，人却变了。"},
        {"offset_sec": 2.7, "duration_sec": 1.0, "text": "江水不曾回头。"},
    ]
    srt = boundaries_to_srt(boundaries)
    assert srt.count("-->") == 3
    # 三句起点：0 / 1.2 / 2.7，精度 < 0.1s
    assert "00:00:00,000 --> 00:00:01,200" in srt
    assert "00:00:01,200 --> 00:00:02,700" in srt
    assert "00:00:02,700 --> 00:00:03,700" in srt
    assert "你还记得这条渡口吗？" in srt and "江水不曾回头。" in srt


def test_f2_version_guard_rejects_old(monkeypatch):
    from renderplan import tts_edge
    fake = type("M", (), {"__version__": "7.2.5"})()
    monkeypatch.setitem(__import__("sys").modules, "edge_tts", fake)
    with pytest.raises(RuntimeError) as exc:
        tts_edge.check_edge_tts_version()
    assert "7.3.0" in str(exc.value)


def test_f2_version_guard_accepts_ok(monkeypatch):
    from renderplan import tts_edge
    fake = type("M", (), {"__version__": "7.3.0"})()
    monkeypatch.setitem(__import__("sys").modules, "edge_tts", fake)
    assert tts_edge.check_edge_tts_version() >= (7, 3, 0)


def test_f2_request_interval_throttle():
    """相邻请求须至少间隔 min_interval_sec（用注入时钟验证，无真实 sleep）。"""
    from renderplan.tts_edge import _MonotonicThrottle
    slept = []
    clock = {"t": 100.0}

    def fake_sleep(sec):
        slept.append(sec)
        clock["t"] += sec

    th = _MonotonicThrottle(0.6, sleep_fn=fake_sleep, clock_fn=lambda: clock["t"])
    th.wait()          # 首次不睡
    th.wait()          # 第二次需补足 0.6s
    assert slept and abs(slept[0] - 0.6) < 0.05


def test_f2_adapter_streams_audio_and_writes_srt(tmp_path):
    """桩 Communicate 异步流式输出真实音频字节 + 边界 → 落盘音频与标准 SRT。"""
    from renderplan.tts_edge import EdgeTtsAdapter
    if not HAVE_FFMPEG:
        pytest.skip("缺 ffmpeg")
    raw = _make_wav(tmp_path / "seed.wav", duration=1.4).read_bytes()

    class FakeCommunicate:
        def __init__(self, text):
            self.text = text

        async def stream(self):
            yield {"type": "audio", "data": raw}
            yield {"type": "SentenceBoundary", "offset": 0, "duration": 14_000_000,
                   "text": self.text}

    ad = EdgeTtsAdapter(sleep_fn=lambda s: None,
                         communicate_factory=lambda text, voice, rate: FakeCommunicate(text),
                         ffmpeg_available=False)
    audio = tmp_path / "a.mp3"
    shot = {"shot_id": "E01-01-f1", "dialogue": "票还在，人却变了。", "_audio_path": str(audio)}
    out = ad.synthesize(shot)
    assert Path(out["path"]).exists()
    assert abs(out["duration_seconds"] - 1.4) < 0.15
    srt = Path(out["srt_path"]).read_text(encoding="utf-8")
    assert "--> " in srt and "票还在，人却变了。" in srt
    assert out["boundaries"]


def test_f2_edge_adapter_synthetic_audio_path(tmp_path):
    """分层验证：给桩 Communicate 返回真 WAV 字节，且 ffmpeg 转码 + ffprobe 回报真实时长。"""
    from renderplan.tts_edge import EdgeTtsAdapter
    if not HAVE_FFMPEG:
        pytest.skip("缺 ffmpeg")
    wav = _make_wav(tmp_path / "src.wav", duration=1.5)
    raw = wav.read_bytes()

    class FakeCommunicate:
        async def stream(self):
            yield {"type": "audio", "data": raw}
            yield {"type": "SentenceBoundary", "offset": 0, "duration": 15_000_000, "text": "你好"}

    ad = EdgeTtsAdapter(sleep_fn=lambda s: None,
                         communicate_factory=lambda t, v, r: FakeCommunicate(),
                         ffmpeg_available=False)
    audio = tmp_path / "out.mp3"
    shot = {"shot_id": "E01-01-f1", "dialogue": "你好", "_audio_path": str(audio)}
    res = ad.synthesize(shot)
    assert abs(res["duration_seconds"] - 1.5) < 0.15
    assert Path(res["srt_path"]).exists()


def test_f2_cli_tts_synthetic_creates_real_wav(tmp_path, storyboard_path, dubbing_path,
                                               asset_ledger_path):
    from renderplan.cli import main
    if not HAVE_FFMPEG:
        pytest.skip("缺 ffmpeg")
    pf = tmp_path / "plan.json"
    assert main(["plan", "--storyboard", str(storyboard_path), "--dubbing", str(dubbing_path),
                 "--asset-ledger", str(asset_ledger_path), "--out", str(pf)]) == 0
    run = tmp_path / "run"
    assert main(["run", "--plan", str(pf), "--stage", "tts", "--tts-provider", "synthetic",
                 "--out", str(run)]) == 0
    wavs = list((run / "audio").glob("*.wav"))
    assert len(wavs) == 3
    info = FP.probe_media(wavs[0])
    assert info["audio_sample_rate"] == 48000
    assert info["has_audio"]


# =========================================================================== F-3 海螺异步
class _MiniMaxHandler(http.server.BaseHTTPRequestHandler):
    """模拟海螺 3 个异步接口 + 下载。"""
    post_calls = 0
    state = {}
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path == "/v1/video_generation":
            type(self).post_calls += 1
            self._json({"task_id": "task-abc", "base_resp": {"status_code": 0}})
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_GET(self):
        if self.path.startswith("/v1/query/video_generation"):
            self._json({"task_id": "task-abc", "status": "Success", "file_id": "file-xyz"})
        elif self.path.startswith("/v1/files/retrieve"):
            host = self.headers.get("Host")
            self._json({"file": {"download_url": f"http://{host}/download/file-xyz"}})
        elif self.path == "/download/file-xyz":
            body = _MiniMaxHandler.state.get("payload", b"")
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                pass
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()


class _ThreadingServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


@pytest.fixture
def minimax_server(tmp_path):
    """本地模拟服务器：返回指向自身的下载链接，下载内容是真 MP4。"""
    real = _make_mp4(tmp_path / "seed.mp4", w=320, h=568, duration=1.0)
    _MiniMaxHandler.state["payload"] = real.read_bytes()
    _MiniMaxHandler.post_calls = 0
    server = _ThreadingServer(("127.0.0.1", 0), _MiniMaxHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


def test_f3_blocks_on_missing_or_placeholder_key(monkeypatch):
    monkeypatch.delenv("MINIMAX_API_KEY", raising=False)
    with pytest.raises(RuntimeError) as e:
        MiniMaxHailuoVideoAdapter(out_dir=Path("."))
    assert "BLOCKED-CRED" in str(e.value)
    monkeypatch.setenv("MINIMAX_API_KEY", "REPLACE")
    with pytest.raises(RuntimeError) as e2:
        MiniMaxHailuoVideoAdapter(out_dir=Path("."))
    assert "BLOCKED-CRED" in str(e2.value)


def test_f3_submits_once_and_never_reposts_on_resume(
        tmp_path, minimax_server, monkeypatch):
    """首次提交落盘 task_id；模拟中途崩溃再续跑，POST 调用次数严格为 1。"""
    if not HAVE_FFMPEG:
        pytest.skip("缺 ffmpeg")
    monkeypatch.setenv("MINIMAX_API_KEY", "real-test-key")
    monkeypatch.setenv("MINIMAX_API_BASE", minimax_server)

    shot = {"shot_id": "E01-01-f1", "prompt": "a woman waits at a ferry landing",
            "duration": 6, "_clip_path": str(tmp_path / "clips" / "E01-01-f1.mp4")}
    ad = MiniMaxHailuoVideoAdapter(out_dir=tmp_path, sleep_fn=lambda s: None, poll_interval=0)
    path = ad.generate(shot)
    assert Path(path).exists()
    assert _MiniMaxHandler.post_calls == 1

    ledger = json.loads((tmp_path / "minimax_tasks.json").read_text(encoding="utf-8"))
    assert ledger["E01-01-f1"]["status"] == "DOWNLOADED"
    assert ledger["E01-01-f1"]["task_id"] == "task-abc"

    # 续跑：删掉已下载文件，再从相同 shot 生成 → 只轮询既有 task_id，绝不重提
    Path(path).unlink()
    shot2 = dict(shot, _clip_path=str(tmp_path / "clips" / "re2.mp4"))
    ad2 = MiniMaxHailuoVideoAdapter(out_dir=tmp_path, sleep_fn=lambda s: None, poll_interval=0)
    ad2.generate(shot2)
    assert _MiniMaxHandler.post_calls == 1, "续跑绝不允许重复提交扣费"


def test_f3_expired_task_is_marked_and_blocked(tmp_path, minimax_server, monkeypatch):
    if not HAVE_FFMPEG:
        pytest.skip("缺 ffmpeg")
    monkeypatch.setenv("MINIMAX_API_KEY", "real-test-key")
    monkeypatch.setenv("MINIMAX_API_BASE", minimax_server)
    # 预置一个超过 7 天的未完成任务
    ledger = {"E01-01-f1": {
        "shot_id": "E01-01-f1", "task_id": "task-abc", "model": "MiniMax-Hailuo-2.3",
        "status": "PROCESSING", "created_at": "2020-01-01T00:00:00+00:00",
        "prompt_sha256": "", "file_id": None, "clip_path": None}}
    (tmp_path / "minimax_tasks.json").write_text(json.dumps(ledger), encoding="utf-8")

    ad = MiniMaxHailuoVideoAdapter(out_dir=tmp_path, sleep_fn=lambda s: None, poll_interval=0)
    shot = {"shot_id": "E01-01-f1", "prompt": "x", "duration": 6,
            "_clip_path": str(tmp_path / "clips" / "E01-01-f1.mp4")}
    from renderplan.video_minimax import TaskExpiredError
    with pytest.raises(TaskExpiredError):
        ad.generate(shot)
    after = json.loads((tmp_path / "minimax_tasks.json").read_text(encoding="utf-8"))
    assert after["E01-01-f1"]["status"] == "EXPIRED"
    assert _MiniMaxHandler.post_calls == 0, "失效任务绝不得重提扣费"


def test_f3_download_url_shapes():
    from renderplan.video_minimax import _extract_download_url
    assert _extract_download_url({"file": {"download_url": "u1"}}) == "u1"
    assert _extract_download_url({"content": {"url": "u2"}}) == "u2"
    assert _extract_download_url({"download_url": "u3"}) == "u3"
    assert _extract_download_url({"data": {"download_url": "u4"}}) == "u4"
    assert _extract_download_url({}) is None


# =========================================================================== F-8 ffprobe 校验
@requires_ffmpeg
def test_f8_probe_media_reports_streams(tmp_path):
    mp4 = _make_mp4(tmp_path / "a.mp4", w=1080, h=1920, duration=2)
    info = FP.probe_media(mp4)
    assert info["has_video"] and info["has_audio"]
    assert info["width"] == 1080 and info["height"] == 1920
    assert abs(info["duration"] - 2.0) < 0.15
    assert info["audio_sample_rate"] == 48000


@requires_ffmpeg
def test_f8_validate_final_rejects_stub_empty_audio_only_video_only(tmp_path):
    # 占位桩
    stub = tmp_path / "stub.mp4"
    stub.write_bytes(b"STUB-CLIP::x")
    with pytest.raises(FP.FinalMP4Error):
        FP.validate_final_mp4(stub)
    # 0 字节
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    with pytest.raises(FP.FinalMP4Error):
        FP.validate_final_mp4(empty)
    # 纯音频（无视频轨）
    ff = FP.find_ffmpeg()
    audio_only = tmp_path / "audio_only.mp4"
    FP._run([ff, "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
             "-t", "1", "-c:a", "aac", str(audio_only)])
    with pytest.raises(FP.FinalMP4Error):
        FP.validate_final_mp4(audio_only)
    # 纯视频（无音轨）
    video_only = tmp_path / "video_only.mp4"
    FP._run([ff, "-y", "-v", "error", "-f", "lavfi",
             "-i", "color=c=red:s=320x568:r=30:d=1", "-c:v", "libx264", str(video_only)])
    with pytest.raises(FP.FinalMP4Error):
        FP.validate_final_mp4(video_only)


@requires_ffmpeg
def test_f8_use_ffprobe_option_in_validate_rendered_artifact(tmp_path):
    bad = tmp_path / "fake.mp4"
    bad.write_bytes(b"\x00\x00\x00 ftypisom" + b"\x00" * 100)  # 有魔数却无真轨
    # 默认纯魔数：通过
    assert AD.validate_rendered_artifact(bad, "video", is_stub_allowed=False) is True
    # use_ffprobe=True：无真视频流，拒收
    with pytest.raises(AD.ArtifactValidationError):
        AD.validate_rendered_artifact(bad, "video", is_stub_allowed=False, use_ffprobe=True)


# =========================================================================== F-4~F-8 端到端
def _seed_mixed_shots(plan, out_dir):
    """造 3 个不同时长/分辨率真 MP4 + 3 段真音频：
    镜1 视频长于音频（需裁剪）、镜2 视频短于音频（需定格补齐）、镜3 横屏（需转竖屏）。
    """
    clips = Path(out_dir) / "clips"
    audio = Path(out_dir) / "audio"
    clips.mkdir(parents=True, exist_ok=True)
    audio.mkdir(parents=True, exist_ok=True)
    shots = plan["shots"]
    # 镜1：竖屏、视频 4s；音频 2.0s → 裁剪到 2.0
    _make_mp4(clips / f"{shots[0]['shot_id']}.mp4", w=1080, h=1920, duration=4)
    _make_wav(audio / f"{shots[0]['shot_id']}.wav", duration=2.0)
    # 镜2：竖屏、视频 1.0s；音频 2.5s → 定格补到 2.5
    _make_mp4(clips / f"{shots[1]['shot_id']}.mp4", w=1080, h=1920, duration=1.0)
    _make_wav(audio / f"{shots[1]['shot_id']}.wav", duration=2.5)
    # 镜3：横屏 640x360，视频 1.5s；音频 1.5s → 转竖屏 1080x1920
    _make_mp4(clips / f"{shots[2]['shot_id']}.mp4", w=640, h=360, duration=1.5)
    _make_wav(audio / f"{shots[2]['shot_id']}.wav", duration=1.5)
    return 2.0 + 2.5 + 1.5


@requires_ffmpeg
def test_f4_f8_full_ffmpeg_end_to_end(tmp_path, plan3):
    out = tmp_path / "run"
    expected_total = _seed_mixed_shots(plan3, out)
    bgm = _make_wav(tmp_path / "bgm.wav", duration=3.0, freq=220)

    res = ST.run_assemble_stage(plan3, out, assemble_mode="ffmpeg", bgm_path=bgm)
    assert res["status"] == "SUCCEEDED", res
    final = out / "final.mp4"
    assert final.is_file()
    info = FP.validate_final_mp4(final)
    assert info["width"] == 1080 and info["height"] == 1920
    assert info["fps"] == 30.0
    assert info["pix_fmt"] == "yuv420p"
    assert info["audio_sample_rate"] == 48000
    assert info["has_video"] and info["has_audio"]
    # 总时长误差 < 0.5s（含 AAC 尾帧屏显；分段内部 < 0.1s 已由 normalize_shot 断言）
    assert abs(info["duration"] - expected_total) < 0.5

    # 字幕：剧本原文，累计时间轴
    srt = (out / "subtitles.srt").read_text(encoding="utf-8")
    assert "你还记得这条渡口吗？" in srt

    # 响度 -14 ± 1.5 LUFS
    loud = FP.measure_loudness(final)
    assert abs(loud["input_i"] - (-14.0)) <= 1.5, loud

    # 交付清单 SHA 与磁盘实算一致
    manifest = json.loads((out / "delivery_manifest.json").read_text(encoding="utf-8"))
    names = {a["path"] for a in manifest["artifacts"]}
    assert {"final.mp4", "subtitles.srt", "assemble.json"} <= names
    for a in manifest["artifacts"]:
        disk = hashlib.sha256((out / a["path"]).read_bytes()).hexdigest()
        assert disk == a["sha256"], f"{a['path']} SHA 不符"


@requires_ffmpeg
def test_f4_segment_durations_within_0_1s(tmp_path, plan3):
    """每个规范化分段与配音目标时长误差 < 0.1s。"""
    out = tmp_path / "run"
    clips = out / "clips"
    audio = out / "audio"
    clips.mkdir(parents=True, exist_ok=True)
    audio.mkdir(parents=True, exist_ok=True)
    sid = plan3["shots"][0]["shot_id"]
    _make_mp4(clips / f"{sid}.mp4", w=1080, h=1920, duration=3.0)
    _make_wav(audio / f"{sid}.wav", duration=2.2)
    target = FP.probe_media(audio / f"{sid}.wav")["duration"]
    seg = FP.normalize_shot(clips / f"{sid}.mp4", audio / f"{sid}.wav", target,
                            tmp_path / "seg.mp4")
    assert abs(seg["duration"] - target) < 0.1


@requires_ffmpeg
def test_f8_ffmpeg_mode_rejects_stub_clips(tmp_path, plan3):
    """ffmpeg 模式下输入是 STUB-CLIP 占位桩 → 拒绝伪造成片，status=FAILED。"""
    out = tmp_path / "run"
    clips = out / "clips"
    clips.mkdir(parents=True, exist_ok=True)
    for s in plan3["shots"]:
        (clips / f"{s['shot_id']}.mp4").write_bytes(
            b"STUB-CLIP::" + s["shot_id"].encode("utf-8"))
    res = ST.run_assemble_stage(plan3, out, assemble_mode="ffmpeg")
    assert res["status"] == "FAILED"
    assert not (out / "final.mp4").exists()


# =========================================================================== F-9 四路 assemble-mode
def test_f9_off_mode_skips(tmp_path, plan3):
    res = ST.run_assemble_stage(plan3, tmp_path, assemble_mode="off")
    assert res["status"] == "SKIPPED"
    assert res["engine"] == "off"
    assert res["jianying"] == "NOT_RUN"
    assert not (tmp_path / "final.mp4").exists()
    a = json.loads((tmp_path / "assemble.json").read_text(encoding="utf-8"))
    assert a["engine"] == "off"


def test_f9_jianying_mode_falls_back(tmp_path, plan3, monkeypatch):
    monkeypatch.setattr(ST, "_jianying_module", lambda: None)
    res = ST.run_assemble_stage(plan3, tmp_path, assemble_mode="jianying")
    assert res["engine"] == "jianying"
    assert res["jianying"] == "NOT_RUN"
    assert res["status"] in {"NOT_RUN", "PARTIAL"}


@requires_ffmpeg
def test_f9_ffmpeg_mode_without_ffmpeg_reports_not_run(tmp_path, plan3, monkeypatch):
    monkeypatch.setattr(FP, "find_ffmpeg", lambda: None)
    monkeypatch.setattr(FP, "find_ffprobe", lambda: None)
    monkeypatch.setattr(ST, "_ffmpeg_available", lambda: False)
    res = ST.run_assemble_stage(plan3, tmp_path, assemble_mode="ffmpeg")
    assert res["status"] == "NOT_RUN"
    assert "ffmpeg" in res["note"].lower() or "FFmpeg" in res["note"]


@requires_ffmpeg
def test_f9_auto_mode_prefers_ffmpeg_with_real_clips(tmp_path, plan3):
    out = tmp_path / "run"
    _seed_mixed_shots(plan3, out)
    res = ST.run_assemble_stage(plan3, out, assemble_mode="auto")
    assert res["engine"] == "ffmpeg"
    assert res["status"] == "SUCCEEDED"
    assert (out / "final.mp4").is_file()


def test_f9_auto_mode_falls_back_with_stub_clips(tmp_path, plan3, monkeypatch):
    """auto：镜头全为 STUB-CLIP → 回退剪映/降级路径（与旧测试同口径）。"""
    monkeypatch.setattr(ST, "_jianying_module", lambda: None)
    clips = tmp_path / "clips"
    clips.mkdir(parents=True, exist_ok=True)
    for s in plan3["shots"]:
        (clips / f"{s['shot_id']}.mp4").write_bytes(
            b"STUB-CLIP::" + s["shot_id"].encode("utf-8"))
    res = ST.run_assemble_stage(plan3, tmp_path, assemble_mode="auto")
    assert res["engine"] == "jianying"
    assert res["jianying"] == "NOT_RUN"
    assert res["status"] in {"NOT_RUN", "PARTIAL"}


# =========================================================================== F-5~F-7 字体 / 字幕
def test_f6_resolve_cjk_font_prefers_explicit(tmp_path):
    fake = tmp_path / "myfont.ttc"
    fake.write_bytes(b"\x00" * 8)
    assert FP.resolve_cjk_font(str(fake)) == fake


def test_f6_resolve_cjk_font_finds_platform_font():
    """本机/CI 至少能解析到一份中文字体（Windows 微软雅黑 / Ubuntu Noto CJK）。"""
    font = FP.resolve_cjk_font()
    if font is None:
        pytest.skip("本机无任何中文字体（Windows/CI 应命中）")
    assert Path(font).is_file()


@requires_ffmpeg
def test_f7_subtitles_use_script_text_not_asr(tmp_path, plan3):
    """字幕内容直接取剧本原文，绝不 ASR 回填；长句换行不超宽。"""
    segments = {"E01-01-f1": (0.0, 2.0), "E01-01-f2": (2.0, 2.5), "E01-01-f3": (4.5, 1.5)}
    cues = FP.build_subtitle_cues(plan3["shots"], segments)
    texts = [c["text"] for c in cues]
    assert "你还记得这条渡口吗？" in texts
    srt = FP.render_srt(cues)
    assert srt.count("-->") == 3
    ass = FP.render_ass(cues)
    assert "[Events]" in ass and "Dialogue:" in ass
    # 长句换行：拆行后每行长度受控
    long_lines = FP._split_cjk("这是一个非常非常长的中文台词句子用来测试自动换行不会超过屏幕宽度")
    assert all(len(line) <= 16 for line in long_lines)


@requires_ffmpeg
def test_f7_burn_subtitles_works_with_cwd_relative_ass(tmp_path):
    src = _make_mp4(tmp_path / "src.mp4", w=1080, h=1920, duration=2)
    cues = [{"start": 0.0, "end": 2.0, "text": "你还记得这条渡口吗？"}]
    _, ass = FP.write_subtitles(tmp_path, cues, font_path=FP.resolve_cjk_font())
    out = tmp_path / "burned.mp4"
    FP.burn_subtitles(src, ass, out, font_path=FP.resolve_cjk_font())
    assert out.is_file() and out.stat().st_size > 0
    assert FP.probe_media(out)["has_video"]


# =========================================================================== F-6 响度
@requires_ffmpeg
def test_f6_measure_and_normalize_loudness(tmp_path):
    wav = _make_wav(tmp_path / "voice.wav", duration=2.0)
    measured = FP.measure_loudness(wav)
    assert measured["input_i"] != float("-inf")
    out = tmp_path / "norm.wav"
    # 对音频做 loudnorm 后用 m4a 校验
    ff = FP.find_ffmpeg()
    FP._run([ff, "-y", "-v", "error", "-i", str(wav),
             "-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-ar", "48000", "-ac", "2", str(out)])
    after = FP.measure_loudness(out)
    assert abs(after["input_i"] - (-14.0)) <= 1.5


@requires_ffmpeg
def test_f6_silent_audio_skips_second_pass(tmp_path):
    """整片纯静音（input_i=-inf）→ 安全跳过二遍 loudnorm 不报错。"""
    ff = FP.find_ffmpeg()
    silent = tmp_path / "silent.wav"
    FP._run([ff, "-y", "-v", "error", "-f", "lavfi",
             "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
             "-t", "1", "-c:a", "pcm_s16le", str(silent)])
    res = FP.normalize_loudness(silent, tmp_path / "out.wav")
    assert res["skipped"] is True


# =========================================================================== F-10 零费演练
@requires_ffmpeg
def test_f10_rehearsal_produces_playable_final(tmp_path):
    """跑通 examples/3-shot-demo/run_rehearsal.py --tts synthetic，产出真 final.mp4。"""
    import subprocess
    import sys
    out = tmp_path / "demo"
    script = ROOT / "examples" / "3-shot-demo" / "run_rehearsal.py"
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
               HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9")
    res = subprocess.run([sys.executable, "-X", "utf8", str(script),
                          "--tts", "synthetic", "--out", str(out)],
                         capture_output=True, env=env, timeout=600)
    assert res.returncode == 0, res.stderr.decode("utf-8", "replace")[-3000:]
    final = out / "final.mp4"
    assert final.is_file() and final.stat().st_size > 1000
    info = FP.validate_final_mp4(final)
    assert info["width"] == 1080 and info["height"] == 1920
    assert (out / "subtitles.srt").is_file()
    assert (out / "delivery_manifest.json").is_file()


# =========================================================================== F-11 交付清单
@requires_ffmpeg
def test_f11_delivery_manifest_sha_matches_disk(tmp_path, plan3):
    out = tmp_path / "run"
    _seed_mixed_shots(plan3, out)
    ST.run_assemble_stage(plan3, out, assemble_mode="ffmpeg")
    manifest = json.loads((out / "delivery_manifest.json").read_text(encoding="utf-8"))
    assert manifest["artifacts"]
    for a in manifest["artifacts"]:
        p = out / a["path"]
        assert p.is_file()
        assert p.stat().st_size == a["bytes"]
        assert hashlib.sha256(p.read_bytes()).hexdigest() == a["sha256"]
    assert "loudness_lufs" in manifest


# =========================================================================== 适配器导出回归
def test_adapters_export_real_adapters():
    assert AD.RehearsalVideoAdapter is RehearsalVideoAdapter
    assert AD.SyntheticTtsAdapter is SyntheticTtsAdapter
    assert AD.MiniMaxHailuoVideoAdapter is MiniMaxHailuoVideoAdapter
    assert AD.EdgeTtsAdapter is EdgeTtsAdapter
    # Rehearsal 生成的是真 MP4（非占位桩魔数）
    if HAVE_FFMPEG:
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            ad = RehearsalVideoAdapter()
            path = ad.generate({"shot_id": "s1", "duration": 1.0,
                                 "_clip_path": str(Path(td) / "c.mp4")})
            raw = Path(path).read_bytes()[:16]
            assert not raw.startswith(b"STUB-CLIP::")
            assert FP.probe_media(path)["has_video"]
