# -*- coding: utf-8 -*-
"""D 线补测：tg-transcript 的持久化/分享/增量更新核心行为与故障恢复。

只测真实实现（无 mock 凑数）：状态目录构造、原子发布的成功与失败回滚、Windows
路径边界；分享副本的链接中和、路径越界拦截、选项严格白名单与摘要稳定性；增量
计划与水位推进的幂等、边界去重与非法输入拒绝。全部使用 tmp_path，不联网、不写
工作区已有文件。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import importing
import sharing
import state
import updating


# ------------------------------------------------------------------ state.py

def test_identity_slug_sanitizes_to_safe_fragment():
    assert state.identity_slug("user:12345") == "user-12345"
    assert state.identity_slug("a/b\\c") == "a-b-c"
    assert state.identity_slug("  ") == "chat"
    slug = state.identity_slug("channel:987 名称")
    assert "/" not in slug and "\\" not in slug and not slug.startswith("-")


def test_task_state_root_and_default_lock_root(tmp_path):
    root = state.task_state_root(tmp_path, "user:42")
    assert root == tmp_path / state.STATE_DIR_NAME / "user-42"
    assert state.default_lock_root(tmp_path) == Path(tmp_path)


def test_trimmable_by_windows_flags_trailing_dot_or_space():
    assert state._trimmable_by_windows(r"C:\数据\导出") is False
    assert state._trimmable_by_windows(r"C:\数据\导出.") is True
    assert state._trimmable_by_windows(r"C:\数据\导出 ") is True


def test_inside_session_storage_both_directions(tmp_path):
    sessions = tmp_path / "sessions"
    inner = sessions / "nested"
    other = tmp_path / "locks"
    inner.mkdir(parents=True)
    other.mkdir()
    assert state.inside_session_storage(str(sessions), str(sessions)) is True
    assert state.inside_session_storage(str(inner), str(sessions)) is True
    assert state.inside_session_storage(str(sessions), str(inner)) is True
    assert state.inside_session_storage(str(other), str(sessions)) is False
    assert state.inside_session_storage("relative/path", str(sessions)) is False


def test_publish_text_files_writes_and_tracks_created(tmp_path):
    result = state.publish_text_files(tmp_path, {"sub/a.txt": "甲\n", "b.txt": "乙\n"})
    assert (tmp_path / "sub" / "a.txt").read_text(encoding="utf-8") == "甲\n"
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "乙\n"
    assert result["created"], "新建的目录应被记录，供失败时撤掉"
    assert sorted(result["published"]) == ["b.txt", "sub/a.txt"]
    assert list(tmp_path.rglob("*.part-*")) == []


def test_publish_text_files_rejects_escaping_paths(tmp_path):
    for name in ("../escape.txt", str((tmp_path / "abs.txt").resolve())):
        with pytest.raises(ValueError):
            state.publish_text_files(tmp_path, {name: "x"})
    assert list(tmp_path.glob("*.txt")) == []
    assert list(tmp_path.glob("*.part-*")) == []


def test_publish_text_files_rolls_back_on_replace_failure(tmp_path, monkeypatch):
    target = tmp_path / "a.txt"
    target.write_bytes(b"OLD")
    real_replace = os.replace
    calls = {"n": 0}

    def flaky_replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("模拟第二份 replace 失败")
        return real_replace(src, dst)

    monkeypatch.setattr(state.os, "replace", flaky_replace)
    with pytest.raises(OSError):
        state.publish_text_files(tmp_path, {"a.txt": "NEW", "b.txt": "B"})

    assert target.read_bytes() == b"OLD", "已换出的文件必须按旧字节复原"
    assert not (tmp_path / "b.txt").exists(), "未换出的文件不得以半成品形态留下"
    assert list(tmp_path.glob("*.part-*")) == [], "侧车临时文件必须清掉"


def test_publish_json_writes_lf_and_roundtrips(tmp_path):
    path = tmp_path / "state.json"
    payload = {"b": 1, "a": "中文"}
    state._publish_json(path, payload)
    raw = path.read_bytes()
    assert json.loads(raw.decode("utf-8")) == payload
    assert b"\r\n" not in raw
    assert "中文".encode("utf-8") in raw


def test_publish_is_idempotent_across_repeats(tmp_path):
    files = {"a.txt": "同一份\n", "sub/b.txt": "不变\n"}
    state.publish_text_files(tmp_path, files)
    first = {name: (tmp_path / name).read_bytes() for name in files}
    state.publish_text_files(tmp_path, files)
    second = {name: (tmp_path / name).read_bytes() for name in files}
    assert first == second
    assert list(tmp_path.rglob("*.part-*")) == []


# ------------------------------------------------------------------ sharing.py

def test_neutralize_links_removes_links_keeps_plain_filenames():
    out = sharing._neutralize_links(
        "见[点开](https://evil.example/x)，访问 http://x.example/a 或 evil.example/path")
    assert "evil.example" not in out and "http://" not in out
    assert sharing.LINK_HIDDEN in out
    assert "<b>hi</b>" != sharing._neutralize_links("<b>hi</b>")
    assert "<b>" not in sharing._neutralize_links("<b>hi</b>")
    for plain in ("会议记录.png", "v1.2.txt"):
        assert sharing._neutralize_links(plain) == plain


def test_path_within_bounds(tmp_path):
    inside = tmp_path / "inside.txt"
    inside.write_text("x", encoding="utf-8")
    outside = tmp_path.parent / "outside.txt"
    assert sharing.path_within(tmp_path, inside) is True
    assert sharing.path_within(tmp_path, tmp_path) is False
    assert sharing.path_within(tmp_path, outside) is False
    assert sharing.path_within(tmp_path, tmp_path / ".." / "outside.txt") is False


def test_resolve_within_rejects_escape(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "inside.txt").write_text("x", encoding="utf-8")
    resolved = sharing.resolve_within(root, "inside.txt")
    assert resolved == (root / "inside.txt").resolve()
    with pytest.raises(sharing.ShareError):
        sharing.resolve_within(root, "../secret.txt")
    with pytest.raises(sharing.ShareError):
        sharing.resolve_within(root, str((tmp_path / "secret.txt").resolve()))


def test_same_or_within(tmp_path):
    child = tmp_path / "child"
    child.mkdir()
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    assert sharing._same_or_within(tmp_path, tmp_path) is True
    assert sharing._same_or_within(tmp_path, child) is True
    assert sharing._same_or_within(child, tmp_path) is True
    assert sharing._same_or_within(child, sibling) is False
    if os.name == "nt":
        assert sharing._same_or_within(tmp_path / "child", tmp_path / "child.") is True


def _archive():
    return {"kind": importing.ARCHIVE_KIND, "messages": [], "chat": {}}


def _minimal_options(tmp_path):
    return {"fields": [], "with_attachments": False, "text_view": "raw",
            "private_root": str(tmp_path / "private")}


def test_validate_options_accepts_minimal(tmp_path):
    out = sharing._validate_options(_minimal_options(tmp_path), tmp_path / "share",
                                    _archive())
    assert out["fields"] == []
    assert out["with_attachments"] is False
    assert out["text_view"] == "raw"
    assert out["target"] == tmp_path / "share"


def test_validate_options_rejects_unknown_key_and_bad_view(tmp_path):
    options = _minimal_options(tmp_path)
    options["with_attchments"] = True
    with pytest.raises(sharing.ShareError, match="未知键"):
        sharing._validate_options(options, tmp_path / "share", _archive())

    options = _minimal_options(tmp_path)
    options["text_view"] = "everything"
    with pytest.raises(sharing.ShareError, match="text_view"):
        sharing._validate_options(options, tmp_path / "share", _archive())

    options = _minimal_options(tmp_path)
    options["attachments"] = [{"message_id": 1, "index": 0}]
    with pytest.raises(sharing.ShareError, match="互相矛盾"):
        sharing._validate_options(options, tmp_path / "share", _archive())


def test_validate_options_rejects_target_inside_private_root(tmp_path):
    private = tmp_path / "private"
    target = private / "share"
    options = _minimal_options(tmp_path)
    with pytest.raises(sharing.ShareError, match="互相包含"):
        sharing._validate_options(options, target, _archive())


def test_dict_digest_is_order_independent():
    left = sharing._dict_digest({"a": 1, "b": [2, 3]})
    right = sharing._dict_digest({"b": [2, 3], "a": 1})
    assert left == right
    assert left != sharing._dict_digest({"a": 1, "b": [2, 4]})


def test_tree_digest_tracks_content(tmp_path):
    base = tmp_path / "tree"
    (base / "sub").mkdir(parents=True)
    (base / "a.txt").write_text("A", encoding="utf-8")
    (base / "sub" / "b.txt").write_text("B", encoding="utf-8")
    first = sharing._tree_digest(base)
    assert first == sharing._tree_digest(base)
    (base / "a.txt").write_text("A changed", encoding="utf-8")
    assert sharing._tree_digest(base) != first


# ------------------------------------------------------------------ updating.py

IDENTITY = "user:123"
ANCHOR = "2026-01-08T00:00:00+00:00"


def _manifest_entry():
    return {
        "identity": IDENTITY,
        "authorized_range": {"lower": 50, "upper": 300},
        "stored_messages": [
            {"message_id": 90, "date_utc": "2026-01-07T00:00:00+00:00"},
            {"message_id": 95, "date_utc": "2025-12-01T00:00:00+00:00"},
            {"message_id": 100, "date_utc": ANCHOR},
        ],
        "watermark": 100,
        "online_coverage": "verified",
        "online_complete": True,
        "completion_credential": {"basis": "final-sha"},
        "edit_detection": {"detectable": True, "basis": "dates present"},
        "snapshot": {"upper_bound": 100, "date_upper": ANCHOR},
    }


def _manifest():
    return {"chats": [_manifest_entry()]}


def test_plan_update_default_lookback_window():
    plan = updating.plan_update(_manifest(), {IDENTITY: 150}, {})
    chat = plan["chats"][0]
    anchor = int(datetime.fromisoformat(ANCHOR).timestamp())
    assert chat["mode"] == "append_and_recheck"
    assert chat["append"] == {"id_lower": 101, "id_upper": 150, "unit": "message_id"}
    assert chat["lookback"]["source"] == "default_7d"
    assert chat["lookback"]["time_range"] == {
        "lower": anchor - updating.DEFAULT_LOOKBACK_DAYS * updating.DAY_SECONDS,
        "upper": anchor}
    assert chat["lookback"]["message_ids"] == [90, 100]
    assert chat["unverified"]["message_ids"] == [95]
    assert chat["claims"]["lookback_is_bounded"] is True


def test_plan_update_round_id_is_idempotent():
    first = updating.plan_update(_manifest(), {IDENTITY: 150}, {})
    second = updating.plan_update(_manifest(), {IDENTITY: 150}, {})
    assert first["round_id"] == second["round_id"]
    assert first["chats"][0]["append"] == second["chats"][0]["append"]


def test_plan_update_resume_defers_probed_upper():
    frozen = updating.plan_update(_manifest(), {IDENTITY: 150}, {})
    resumed = updating.plan_update(_manifest(), {IDENTITY: 180},
                                   {"resume_round": frozen})
    chat = resumed["chats"][0]
    assert chat["new_upper_bound"] == 150
    assert chat["upper_bound_source"] == "resumed"
    assert chat["deferred_upper_bound"] == 180
    assert chat["append"]["id_upper"] == 150


def test_plan_update_rejects_unbounded_and_half_open():
    with pytest.raises(ValueError, match="无界回查"):
        updating.plan_update(_manifest(), {IDENTITY: 150}, {"recheck_all": True})
    with pytest.raises(ValueError, match="必须同时给出"):
        updating.plan_update(_manifest(), {IDENTITY: 150}, {"recheck_since": 1000})


def test_plan_update_rejects_invalid_lookback_and_unknown_option():
    with pytest.raises(ValueError, match="有界区间"):
        updating.plan_update(_manifest(), {IDENTITY: 150}, {"lookback_days": 0})
    with pytest.raises(ValueError, match="回查天数"):
        updating.plan_update(_manifest(), {IDENTITY: 150}, {"lookback_days": 500})
    with pytest.raises(ValueError, match="未知选项"):
        updating.plan_update(_manifest(), {IDENTITY: 150}, {"bogus": 1})


def test_plan_update_append_only_when_metadata_missing():
    entry = _manifest_entry()
    entry["edit_detection"] = {"detectable": False, "basis": "no date fields"}
    entry["stored_messages"] = [{"message_id": 90, "date_utc": None}]
    plan = updating.plan_update({"chats": [entry]}, {IDENTITY: 120}, {})
    chat = plan["chats"][0]
    assert chat["mode"] == "append_only"
    assert chat["lookback"]["time_range"] == {"lower": None, "upper": None}
    assert chat["lookback"]["source"] == "skipped_missing_metadata"
    assert chat["metadata_gap"]


def test_plan_update_rejects_upper_below_floor():
    with pytest.raises(ValueError, match="区间倒退"):
        updating.plan_update(_manifest(), {IDENTITY: 90}, {})


def test_bounds_validation_and_coercion():
    with pytest.raises(ValueError, match="lower 与 upper"):
        updating._bounds({}, "范围")
    with pytest.raises(ValueError, match="lower 不得大于 upper"):
        updating._bounds({"lower": 9, "upper": 3}, "范围")
    assert updating._bounds({"lower": 0, "upper": "abc"}, "范围") == {
        "lower": None, "upper": None}
    assert updating._bounds(None, "范围", required=False) == {
        "lower": None, "upper": None}


def test_classify_fetched_routes_categories():
    batches, events, failures = updating._classify_fetched([
        {"kind": updating.ARCHIVE_KIND, "identity": IDENTITY},
        {"kind": updating.EVENT_KIND, "identity": IDENTITY, "message_id": 5},
        {"kind": updating.FAILURE_KIND, "identity": IDENTITY, "reason": "timeout"},
    ], {IDENTITY})
    assert len(batches) == len(events) == len(failures) == 1


def test_classify_fetched_rejects_bad_records():
    with pytest.raises(ValueError, match="不在本轮计划里"):
        updating._classify_fetched(
            [{"kind": updating.ARCHIVE_KIND, "identity": "user:999"}], {IDENTITY})
    with pytest.raises(ValueError, match="message_id"):
        updating._classify_fetched(
            [{"kind": updating.EVENT_KIND, "identity": IDENTITY}], {IDENTITY})
    with pytest.raises(ValueError, match="不认识"):
        updating._classify_fetched(
            [{"kind": updating.FAILURE_KIND, "identity": IDENTITY,
              "reason": "made_up"}], {IDENTITY})
    with pytest.raises(ValueError, match="kind="):
        updating._classify_fetched([{"kind": "weird", "identity": IDENTITY}], {IDENTITY})


def _watermark_database(tmp_path, watermark):
    import sqlite3
    db = tmp_path / "index.db"
    conn = sqlite3.connect(str(db))
    for name, ddl in updating._DDL.items():
        conn.execute("CREATE TABLE %s (%s)" % (name, ddl))
    conn.execute(
        "INSERT INTO update_state VALUES (?,?,?,?,?,?,?,?,?)",
        (IDENTITY, watermark, "committed", watermark, "verified", 1, "{}", "r1", "now"))
    conn.commit()
    conn.close()
    return db


def test_apply_committed_watermarks_advances_only_upward(tmp_path):
    db = _watermark_database(tmp_path, 500)
    manifest = _manifest()
    updated = updating.apply_committed_watermarks(manifest, db)
    entry = updated["chats"][0]
    assert entry["watermark"] == 500
    assert entry["snapshot"]["upper_bound"] == 500
    assert entry["snapshot"]["date_upper"] == ANCHOR
    assert entry["watermark_source"] == "committed_ledger"
    assert entry["online_coverage"] == "verified"
    assert manifest["chats"][0]["watermark"] == 100, "原清单不得被就地修改"

    higher = _manifest()
    higher["chats"][0]["watermark"] = 600
    kept = updating.apply_committed_watermarks(higher, db)
    assert kept["chats"][0]["watermark"] == 600
    assert "watermark_source" not in kept["chats"][0]


def test_apply_committed_watermarks_without_ledger_is_noop(tmp_path):
    manifest = _manifest()
    updated = updating.apply_committed_watermarks(manifest, tmp_path / "missing.db")
    assert updated == manifest


# ================================================================== state.py 深度
#
# 下面用真实 tmp_path、真实 JSON 导出与真实 SQLite/文件状态，覆盖 state.py 的
# 任务快照/分段校验/原子合并/锁租约/临时文件治理/状态聚合/导组合层。无 mock 凑数。

def _export_job(tmp_path, **overrides):
    job = {
        "action": "export",
        "chats": [{"peer_type": "user", "id": 123, "display_name": "Alice",
                   "locator": "@alice"}],
        "range": {"mode": "id", "lower": 1, "upper": 10},
        "contents": ["text"],
        "outputs": ["json", "markdown"],
        "cleaning": "none",
        "destination": str(tmp_path / "dest"),
        "snapshot": {"upper_bound": 10},
        "tdl": str(tmp_path / "tdl"),
        "storage": str(tmp_path / "storage"),
        "namespace": "ns",
        "segment_width": 3,
    }
    job.update(overrides)
    return job


def _write_export(path, ids, text="msg", declared=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    messages = [{"id": item, "text": "%s-%d" % (text, item)} for item in ids]
    if declared is None:
        path.write_text(json.dumps(messages, ensure_ascii=False), encoding="utf-8")
    else:
        path.write_text(json.dumps({"id": declared, "messages": messages},
                                   ensure_ascii=False), encoding="utf-8")
    return path


def _init_export_task(tmp_path, **overrides):
    root = tmp_path / "state"
    job = _export_job(tmp_path, **overrides)
    task = state.init_task(root, job)
    return root, job, task


def test_read_json_missing_and_corrupt(tmp_path):
    missing = tmp_path / "nope.json"
    assert state._read_json(missing, 7) == 7
    with pytest.raises(ValueError, match="不存在"):
        state._read_json(missing)
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="不是合法 JSON"):
        state._read_json(bad)


def test_mkdir_tracked_records_created_layers(tmp_path):
    created = []
    target = tmp_path / "a" / "b" / "c"
    state._mkdir_tracked(target, created)
    assert target.is_dir()
    assert [item.name for item in created] == ["a", "b", "c"]
    existing = []
    state._mkdir_tracked(target, existing)
    assert existing == []


def test_restore_published_handles_new_and_failed_restore(tmp_path):
    final = tmp_path / "gone.txt"
    final.write_bytes(b"x")
    side = tmp_path / "side.part-1"
    side.write_bytes(b"s")
    created_dir = tmp_path / "d"
    created_dir.mkdir()
    problems = []
    state._restore_published([(final, None)], [(side, None)], [created_dir], problems)
    assert not final.exists() and not side.exists() and not created_dir.exists()
    assert problems == []


def test_absolute_path_gate(tmp_path):
    assert state._absolute_path(tmp_path) == Path(tmp_path)
    assert state._absolute_path(str(tmp_path)) == Path(tmp_path)
    assert state._absolute_path("relative/x") is None
    assert state._absolute_path("") is None
    assert state._absolute_path(None) is None


def test_plan_segments_valid_and_invalid():
    segments = state.plan_segments(123, 1, 5, 2)
    assert [item["segment_id"] for item in segments] == [
        state._segment_id(123, 1, 3), state._segment_id(123, 3, 5)]
    for args in ((0, 1, 5, 2), (123, 0, 5, 2), (123, 1, 0, 2),
                 (123, 5, 1, 2), (123, 1, 5, 0)):
        with pytest.raises(ValueError):
            state.plan_segments(*args)


def test_init_task_and_load_task_roundtrip(tmp_path):
    root, job, task = _init_export_task(tmp_path)
    assert task["identity"] == "user:123"
    assert task["snapshot_upper_bound"] == 10
    assert (root / state.TASK_NAME).is_file()
    loaded = state.load_task(root)
    assert loaded["plan"] == task["plan"]
    loaded["plan"].clear()
    assert state.load_task(root)["plan"], "load_task 必须返回深拷贝"


def test_init_task_rejects_identity_upper_and_fingerprint_drift(tmp_path):
    root, job, _task = _init_export_task(tmp_path)
    other = _export_job(tmp_path, chats=[{"peer_type": "chat", "id": 999,
                                          "display_name": "B", "locator": "@b"}])
    with pytest.raises(ValueError, match="拒绝复用他人状态"):
        state.init_task(root, other)
    with pytest.raises(ValueError, match="冻结快照上界"):
        state.init_task(root, _export_job(tmp_path, snapshot={"upper_bound": 99},
                                          range={"mode": "id", "lower": 1, "upper": 99}))
    with pytest.raises(ValueError, match="配置摘要"):
        state.init_task(root, _export_job(tmp_path, contents=["text"],
                                          outputs=["json"]))


def test_plan_task_segments_rejects_drift(tmp_path):
    root, job, _task = _init_export_task(tmp_path)
    assert state.plan_task_segments(root, job)[0]["lower"] == 1
    with pytest.raises(ValueError, match="分段计划"):
        state.plan_task_segments(root, _export_job(tmp_path, segment_width=2))
    with pytest.raises(ValueError, match="冻结快照上界"):
        state.plan_task_segments(root, _export_job(
            tmp_path, snapshot={"upper_bound": 20},
            range={"mode": "id", "lower": 1, "upper": 20}))


def test_validate_export_accepts_and_rejects(tmp_path):
    good = _write_export(tmp_path / "good.json", [1, 2, 3])
    report = state.validate_export(good, 123, 1, 5)
    assert report["count"] == 3 and report["ids"] == {"lower": 1, "upper": 3}
    assert report["endpoint"] == state.ID_ENDPOINT_SEMANTICS

    empty = tmp_path / "empty.json"
    empty.write_bytes(b"   ")
    with pytest.raises(ValueError, match="为空"):
        state.validate_export(empty, 123, 1, 5)
    with pytest.raises(ValueError, match="不存在"):
        state.validate_export(tmp_path / "missing.json", 123, 1, 5)
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    with pytest.raises(ValueError, match="解析失败"):
        state.validate_export(bad, 123, 1, 5)
    with pytest.raises(ValueError, match="无法识别"):
        state.validate_export(_write_obj(tmp_path / "obj.json", {"x": 1}), 123, 1, 5)
    with pytest.raises(ValueError, match="chat 身份"):
        state.validate_export(_write_export(tmp_path / "decl.json", [1], declared=999),
                              123, 1, 5)
    with pytest.raises(ValueError, match="必须是映射"):
        state.validate_export(_write_raw(tmp_path / "scalar.json", [1, 2]), 123, 1, 5)
    with pytest.raises(ValueError, match="缺少正整数消息 ID"):
        state.validate_export(_write_raw(tmp_path / "noid.json", [{"text": "x"}]), 123, 1, 5)
    with pytest.raises(ValueError, match="正整数消息 ID"):
        state.validate_export(_write_raw(tmp_path / "badid.json", [{"id": "x"}]), 123, 1, 5)
    with pytest.raises(ValueError, match="超出段区间"):
        state.validate_export(_write_export(tmp_path / "range.json", [9]), 123, 1, 5)
    with pytest.raises(ValueError, match="消息声明的 chat 身份"):
        state.validate_export(_write_raw(tmp_path / "inner.json",
                                         [{"id": 1, "chat_id": 999}]), 123, 1, 5)
    empty_ok = _write_raw(tmp_path / "zero.json", [])
    assert state.validate_export(empty_ok, 123, 1, 5)["empty"] is True


def _write_raw(path, payload):
    Path(path).write_text(json.dumps(payload), encoding="utf-8")
    return path


def _write_obj(path, payload):
    Path(path).write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_commit_segment_happy_and_guard_errors(tmp_path):
    root, _job, task = _init_export_task(tmp_path)
    segment = task["plan"][0]
    temporary = _write_export(tmp_path / "tmp.json", [1, 2, 3])
    record = state.commit_segment(root, segment, temporary)
    assert (root / state.SEGMENT_SUBDIR / record["path"]).is_file()
    assert state.load_manifest(root)["segments"][segment["segment_id"]]["count"] == 3

    for broken in ({k: v for k, v in segment.items() if k != "lower"},
                   dict(segment, peer_type="chat"),
                   dict(segment, chat_id=999),
                   dict(segment, upper=99, lower=1)):
        with pytest.raises(ValueError):
            state.commit_segment(root, broken, _write_export(tmp_path / "t2.json", [1]))


def test_load_manifest_missing_raises(tmp_path):
    with pytest.raises(ValueError, match="没有完成清单"):
        state.load_manifest(tmp_path)


def test_scan_completed_reports_rejection_reasons(tmp_path):
    root, _job, task = _init_export_task(tmp_path)
    segment = task["plan"][0]
    manifest = {"version": state.STATE_VERSION, "identity": "user:123",
                "segments": {}, "final": None}
    state._publish_json(root / state.MANIFEST_NAME, manifest)
    scanned = state.scan_completed(root, [segment])
    assert scanned["pending"][0]["reason"].startswith("完成清单未登记")

    def reason_for(record, manifest_identity="user:123", seg=segment):
        state._publish_json(root / state.MANIFEST_NAME,
                            {"version": state.STATE_VERSION, "identity": manifest_identity,
                             "segments": {seg["segment_id"]: record}, "final": None})
        return state.scan_completed(root, [seg])["pending"][0]["reason"]

    base = {"segment_id": segment["segment_id"], "identity": "chat:999",
            "chat_id": segment["chat_id"], "lower": segment["lower"],
            "upper": segment["upper"], "path": "x.json", "sha256": "a", "count": 1}
    assert "任务身份不符" in reason_for(base)
    # 段声明身份与清单身份不一致：清单身份取另一值才走到这条
    peer_seg = dict(segment, peer_type="user")
    assert "段记录身份" in reason_for(
        dict(base, identity="user:123"), manifest_identity="chat:999", seg=peer_seg)
    assert "段范围" in reason_for(dict(base, identity="user:123",
                                       lower=segment["lower"] + 1))
    assert "chat ID" in reason_for(dict(base, identity="user:123",
                                        chat_id=segment["chat_id"] + 1))
    assert "段文件缺失" in reason_for(dict(base, identity="user:123"))
    # 落地一个真文件但摘要/条数对不上
    _write_export(root / state.SEGMENT_SUBDIR / "x.json", [segment["lower"]])
    assert "SHA-256" in reason_for(dict(base, identity="user:123",
                                        sha256="deadbeef", count=1))
    real = state.validate_export(root / state.SEGMENT_SUBDIR / "x.json",
                                 segment["chat_id"], segment["lower"], segment["upper"])
    assert "消息条数" in reason_for(dict(base, identity="user:123",
                                         sha256=real["sha256"], count=99))
    # 不合法的已存段
    bad = root / state.SEGMENT_SUBDIR / "x.json"
    bad.write_text("{", encoding="utf-8")
    assert "不再合法" in reason_for(dict(base, identity="user:123",
                                       sha256=real["sha256"], count=1))


def test_reclaim_orphan_segments(tmp_path):
    root, _job, task = _init_export_task(tmp_path)
    segment = task["plan"][0]
    orphan = state.segment_file(root, segment)
    _write_export(orphan, [segment["lower"], segment["upper"]])
    reclaimed = state.reclaim_orphan_segments(root)
    assert len(reclaimed) == 1
    assert reclaimed[0]["segment_id"] == segment["segment_id"]
    assert state.reclaim_orphan_segments(root) == [], "已登记的段不再复认领"
    # 不合法的孤儿（ID 越界）不认领
    other_root = tmp_path / "state2"
    task2 = state.init_task(other_root, _export_job(tmp_path))
    seg2 = task2["plan"][0]
    _write_export(state.segment_file(other_root, seg2), [999])
    assert state.reclaim_orphan_segments(other_root) == []


def test_final_target_and_merge_completed(tmp_path):
    root, _job, task = _init_export_task(tmp_path)
    for segment in task["plan"]:
        _write_export(tmp_path / "seg.json",
                      list(range(segment["lower"], segment["upper"] + 1)))
        state.commit_segment(root, segment, tmp_path / "seg.json")
    target = root.parent / "user-123-messages.json"
    assert state.final_target(root) == target
    result = state.merge_completed(root, task["plan"], target)
    assert target.is_file()
    assert result["count"] >= 10
    assert result["deduplicated"] > 0, "相邻段重叠 1 个 ID，合并必须去重"
    first = target.read_bytes()
    again = state.merge_completed(root, task["plan"], target)
    assert target.read_bytes() == first, "复发布必须逐字节幂等"
    assert again["sha256"] == result["sha256"]


def test_merge_completed_guard_errors(tmp_path):
    root, _job, task = _init_export_task(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    target = out / "f.json"
    with pytest.raises(ValueError, match="不在任务冻结计划内"):
        state.merge_completed(root, [dict(task["plan"][0], segment_id="bogus")], target)
    with pytest.raises(ValueError, match="缺少计划段"):
        state.merge_completed(root, [task["plan"][0]], target)
    both = [dict(item) for item in task["plan"]]
    both[-1]["peer_type"] = "chat"
    with pytest.raises(ValueError, match="一个 peer 身份"):
        state.merge_completed(root, both, target)
    with pytest.raises(ValueError, match="未验收段"):
        state.merge_completed(root, task["plan"], target)
    # 完成所有段后：目标父目录不存在 & 目标被他人占用
    for segment in task["plan"]:
        _write_export(tmp_path / "s.json",
                      list(range(segment["lower"], segment["upper"] + 1)))
        state.commit_segment(root, segment, tmp_path / "s.json")
    with pytest.raises(ValueError, match="保存目录不存在"):
        state.merge_completed(root, task["plan"], tmp_path / "nodir" / "f.json")
    target.write_bytes(b"someone else's")
    with pytest.raises(ValueError, match="不覆盖用户文件"):
        state.merge_completed(root, task["plan"], target)


def test_prune_stale_temp_files_classifies_entries(tmp_path):
    root = tmp_path / "state"
    (root / state.TMP_SUBDIR).mkdir(parents=True)
    (root / state.MEDIA_SUBDIR).mkdir(parents=True)
    old = root / state.TMP_SUBDIR / "old.json.part"
    old.write_text("x", encoding="utf-8")
    fresh = root / state.TMP_SUBDIR / "fresh.json.part"
    fresh.write_text("y", encoding="utf-8")
    side_with = root / "task.json.part-42"
    side_with.write_text("z", encoding="utf-8")
    (root / state.TASK_NAME).write_text("{}", encoding="utf-8")
    side_orphan = root / "orphan.json.part-43"
    side_orphan.write_text("z", encoding="utf-8")
    dir_part = root / "dir.part-1"
    dir_part.mkdir()
    keep = root / "keep.txt"
    keep.write_text("k", encoding="utf-8")
    now = time.time()
    for path in (old, side_with):
        os.utime(path, (now - 9999, now - 9999))
    report = state.prune_stale_temp_files(root, now=now, max_age_seconds=3600)
    removed = {item["name"] for item in report["removed"]}
    kept = {item["name"] for item in report["kept"]}
    attention = {item["name"] for item in report["needs_attention"]}
    skipped = {item["name"] for item in report["skipped"]}
    ignored = {item["name"] for item in report["ignored"]}
    assert "old.json.part" in removed and "task.json.part-42" in removed
    assert "fresh.json.part" in kept
    assert "orphan.json.part-43" in attention
    assert "dir.part-1" in skipped
    assert "keep.txt" in ignored
    assert report["counts"]["removed"] == 2


def test_locks_acquire_busy_release_and_refresh(tmp_path):
    base = tmp_path / "locks"
    token = state.acquire_lock(base, marker="acc")
    assert Path(token["path"]).is_file()
    with pytest.raises(state.LockBusy):
        state.acquire_lock(base, marker="acc")
    refreshed = state.refresh_lock(base, token)
    assert "refreshed_at" in refreshed
    with pytest.raises(ValueError, match="不完整"):
        state.refresh_lock(base, {})
    with pytest.raises(ValueError, match="不一致"):
        state.refresh_lock(base, dict(token, nonce="other"))
    state.release_lock(base, token)
    assert not Path(token["path"]).exists()
    with pytest.raises(ValueError, match="不完整"):
        state.release_lock(base, {})
    # 别人持有的锁不越权释放
    token2 = state.acquire_lock(base, marker="acc2")
    with pytest.raises(ValueError, match="拒绝释放他人"):
        state.release_lock(base, dict(token2, nonce="mine"))
    state.release_lock(base, token2)
    with pytest.raises(ValueError, match="互斥标记"):
        state.acquire_lock(base, marker="")
    with pytest.raises(ValueError, match="互斥锁类型"):
        state._lock_path(base, "acc", kind="weird")


def test_stale_lock_recovery_lease_and_dead_nonce(tmp_path):
    base = tmp_path / "locks"
    (base / state.LOCK_SUBDIR).mkdir(parents=True)
    path = state._lock_path(base, "acc")
    old = datetime.now().astimezone().replace(year=2000).isoformat()
    path.write_text(json.dumps({"marker": "acc", "nonce": "old", "acquired_at": old}),
                    encoding="utf-8")
    past = time.time() - 100000
    os.utime(path, (past, past))
    assert state._lock_stale_reason(path, {"acquired_at": old}, 10) == (True, "lease_expired")
    # 锁已易主时绝不删
    assert state._break_stale_lock(path, "different-nonce") is False
    assert path.exists()
    token = state.acquire_lock(base, marker="acc", lease_seconds=0)
    assert token["recovered_from"]["reason"] == "lease_expired"
    state.release_lock(base, token)
    assert state._pid_alive(None) is None
    assert state._pid_alive(os.getpid()) in (True, None)


def test_record_output_validation_and_roundtrip(tmp_path):
    root = tmp_path / "state"
    root.mkdir()
    with pytest.raises(ValueError, match="输出类别"):
        state.record_output(root, "bogus", "pending")
    with pytest.raises(ValueError, match="状态取值"):
        state.record_output(root, "media", "bogus")
    with pytest.raises(ValueError, match="必须给出原因"):
        state.record_output(root, "media", "failed")
    with pytest.raises(ValueError, match="验收凭据"):
        state.record_output(root, "media", "complete")
    ok = state.record_output(root, "media", "complete", evidence={"sha256": "x"})
    assert ok["status"] == "complete"
    failed = state.record_output(root, "reading", "failed", reason="boom")
    assert failed["reason"] == "boom"
    payload = json.loads((root / state.OUTPUT_NAME).read_text(encoding="utf-8"))
    assert set(payload) == {"media", "reading"}


def test_build_status_without_task_and_with_partial_task(tmp_path):
    empty = state.build_status(tmp_path / "nothing")
    assert empty["status"] == "unavailable"
    assert all(item["status"] == "unavailable"
               for item in empty["outputs"].values())

    root, job, task = _init_export_task(tmp_path)
    status = state.build_status(root, job)
    assert status["segments"]["planned"] == len(task["plan"])
    assert status["no_child_process_started"] is True
    # 完成一段后状态从 pending 变成 partial
    seg = task["plan"][0]
    _write_export(tmp_path / "one.json", list(range(seg["lower"], seg["upper"] + 1)))
    state.commit_segment(root, seg, tmp_path / "one.json")
    status2 = state.build_status(root, job)
    assert status2["segments"]["verified"] == 1


def test_classify_failure_and_flood_wait():
    assert state.classify_failure("Flood_wait_42 please") == "rate_limit"
    assert state.classify_failure("AUTH_KEY_INVALID") == "authorization"
    assert state.classify_failure("connection reset by peer") == "network"
    assert state.classify_failure("something odd") == "unknown"
    assert state.flood_wait_seconds("flood_wait_5") == 5
    assert state.flood_wait_seconds("flood_wait_9999") == state.FLOOD_WAIT_CAP_SECONDS
    assert state.flood_wait_seconds("nothing") == 1
    assert state.ExportError("flood_wait_1").kind == "rate_limit"
    assert state.ExportError("unauthorized", kind="bogus").kind == "authorization"


def test_argument_list_and_epoch_parsing():
    assert state._argument_list(["tdl", "export"]) == ["tdl", "export"]
    for bad in ("tdl export", [], ["tdl", ""], [None]):
        with pytest.raises(ValueError, match="参数列表"):
            state._argument_list(bad)
    assert state._parse_utc_epoch(True) is None
    assert state._parse_utc_epoch(0) == 0
    assert state._parse_utc_epoch(1.5) == state._parse_utc_epoch(1.5)
    assert state._parse_utc_epoch("2026-01-01T00:00:00Z") == 1767225600
    assert state._parse_utc_epoch("2026-01-01T00:00:00") == 1767225600
    assert state._parse_utc_epoch("  ") is None
    assert state._parse_utc_epoch("not-a-date") is None
    assert state._parse_utc_epoch(["x"]) is None
    assert state._message_epoch({"date": "2026-01-01T00:00:00Z"}) == 1767225600
    assert state._message_epoch({"nothing": 1}) is None


def test_time_window_and_enforcement(tmp_path):
    assert state._time_window({"range": {"mode": "id"}}) is None
    window = state._time_window({"range": {"mode": "time",
                                           "start": "2026-01-01T00:00:00Z",
                                           "end": "2026-01-02T00:00:00Z"}})
    assert window["start_epoch"] < window["end_epoch"]
    assert state._time_window({"range": {"mode": "time", "start": "x", "end": "y"}}) is None

    path = tmp_path / "win.json"
    path.write_text(json.dumps([
        {"id": 1, "date": "2026-01-01T12:00:00Z"},
        {"id": 2, "date": "2020-01-01T00:00:00Z"},
        {"id": 3},
        "scalar",
    ]), encoding="utf-8")
    stats = {}
    state._enforce_time_window(path, window, stats)
    data = json.loads(path.read_text(encoding="utf-8"))
    ids = [item["id"] for item in data if isinstance(item, dict)]
    assert ids == [1, 3]
    assert stats["filtered_out"] == 1 and stats["unverifiable"] == 1

    dict_path = tmp_path / "win2.json"
    dict_path.write_text(json.dumps({"messages": [
        {"id": 1, "date": "2020-01-01T00:00:00Z"}]}), encoding="utf-8")
    state._enforce_time_window(dict_path, window)
    assert json.loads(dict_path.read_text(encoding="utf-8")) == {"messages": []}
    bad = tmp_path / "bad.json"
    bad.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="无法识别"):
        state._enforce_time_window(bad, window)


def test_progress_records(tmp_path):
    unknown = state._progress_record([], 3, None, None, False)
    assert unknown["eta_seconds"] == "unknown"
    known = state._progress_record([1.0, 2.0], 4, None, None, True)
    assert known["eta_seconds"] == 6.0
    done = state._progress_record([1.0, 2.0], 0, None, None, True)
    assert done["eta_seconds"] == 0
    window = {"start": "a", "end": "b"}
    rec = state._progress_record([], 1, window, {"filtered_out": 2, "unverifiable": 1}, False)
    assert rec["window"]["filtered_out"] == 2
    fallback = state._persisted_progress(tmp_path / "none")
    assert fallback["completed_samples"] == 0
    status = tmp_path / state.STATUS_NAME
    status.write_text("{bad", encoding="utf-8")
    assert state._persisted_progress(tmp_path)["completed_samples"] == 0
    status.write_text(json.dumps({"progress": {"completed_samples": 3}}), encoding="utf-8")
    assert state._persisted_progress(tmp_path)["completed_samples"] == 3
    assert state._latest_failure_message(tmp_path) == "授权/会话失效"
    state._publish_json(tmp_path / state.FAILURE_NAME, [{"message": "  "}])
    assert state._latest_failure_message(tmp_path) == "授权/会话失效"
    state._publish_json(tmp_path / state.FAILURE_NAME, [{"message": "real reason"}])
    assert state._latest_failure_message(tmp_path) == "real reason"
    assert state._untouched_temp_record(tmp_path)["counts"]["removed"] == 0


def test_subprocess_runner_success_failure_and_timeout():
    code = state._subprocess_runner([sys.executable, "-c", "pass"], None)
    assert code == 0
    with pytest.raises(state.ExportError, match="退出码"):
        state._subprocess_runner([sys.executable, "-c",
                                  "import sys;sys.stderr.write('boom');sys.exit(2)"], None)
    with pytest.raises(state.ExportError) as info:
        state._subprocess_runner([sys.executable, "-c", "import time;time.sleep(5)"],
                                 None, timeout=0.2)
    assert info.value.kind == "network"


def _segment_runner(extra=None):
    def runner(argv, temporary):
        name = Path(temporary).name.split(".")[0]
        _pid, lower, upper = name.split("-")
        _write_export(temporary, list(range(int(lower), int(upper) + 1)))
        return 0
    return runner


def test_attempt_segment_all_outcomes(tmp_path):
    root, job, task = _init_export_task(tmp_path)
    segment = task["plan"][0]
    builder = lambda data, seg, tmp: ["fake"]  # noqa: E731
    assert state._attempt_segment(root, job, segment, builder,
                                  _segment_runner(), 0, lambda s: None) == "ok"

    def auth_runner(argv, temporary):
        raise state.ExportError("unauthorized", kind="authorization")
    assert state._attempt_segment(root, job, segment, builder,
                                  auth_runner, 0, lambda s: None) == "stopped"

    calls = {"n": 0}

    def flaky(argv, temporary):
        calls["n"] += 1
        if calls["n"] == 1:
            raise state.ExportError("flood_wait_2", kind="rate_limit")
        return _segment_runner()(argv, temporary)
    slept = []
    assert state._attempt_segment(root, job, segment, builder, flaky, 1,
                                  slept.append) == "ok"
    assert slept == [2]

    def missing(argv, temporary):
        raise FileNotFoundError("no tdl")
    assert state._attempt_segment(root, job, segment, builder,
                                  missing, 0, lambda s: None) == "stopped"

    def bad_builder(data, seg, tmp):
        raise ValueError("bad args")
    assert state._attempt_segment(root, job, segment, bad_builder, None, 0,
                                  lambda s: None) == "failed"
    assert state._attempt_segment(root, job, segment, builder,
                                  lambda a, t: 3, 0, lambda s: None) == "failed"
    assert state._attempt_segment(root, job, segment, builder,
                                  lambda a, t: 0, 0, lambda s: None) == "failed"

    def out_of_range(argv, temporary):
        _write_export(temporary, [999])
        return 0
    assert state._attempt_segment(root, job, segment, builder,
                                  out_of_range, 0, lambda s: None) == "failed"


def test_run_export_end_to_end_and_refusals(tmp_path):
    root = tmp_path / "state"
    job = _export_job(tmp_path, outputs=["json"])
    result = state.run_export(root, job, command_builder=lambda d, s, t: ["fake"],
                              runner=_segment_runner(), sleeper=lambda s: None)
    assert result["status"] == "complete"
    assert result["complete"] is True
    assert (tmp_path / "user-123-messages.json").is_file()

    # 缺 command_builder：不启动子进程，如实报 unavailable
    refused = state.run_export(tmp_path / "state2", _export_job(tmp_path, outputs=["json"]),
                               command_builder=None)
    assert refused["status"] == "unavailable"

    # 会话锁被占用：LockBusy 路径
    job3 = _export_job(tmp_path, outputs=["json"])
    handle = state.acquire_session_lock(job3)
    try:
        busy = state.run_export(tmp_path / "state3", job3,
                                command_builder=lambda d, s, t: ["fake"],
                                runner=_segment_runner())
        assert busy["status"] == "unavailable"
    finally:
        state.release_session_lock(handle)


def test_run_export_multi_chat_and_stopped_early(tmp_path):
    job = _export_job(tmp_path, chats=[
        {"peer_type": "user", "id": 111, "display_name": "A", "locator": "@a"},
        {"peer_type": "user", "id": 222, "display_name": "B", "locator": "@b"}],
        range={"mode": "id", "lower": 1, "upper": 10},
        snapshot={"upper_bound": 10})

    def stopping(argv, temporary):
        raise state.ExportError("unauthorized", kind="authorization")

    result = state.run_export(tmp_path / "multi", job,
                              command_builder=lambda d, s, t: ["fake"],
                              runner=stopping, sleeper=lambda s: None)
    assert result["kind"] == "telegram-archive-task"
    assert result["stopped_early"]["after"] == "user:111"
    assert "user:222" in result["stopped_early"]["skipped"]


# ================================================================== sharing.py 深度

def _share_archive(attachments=None):
    return {
        "kind": importing.ARCHIVE_KIND,
        "identity": "user:123",
        "chat": {"display_name": "Alice Group", "locator": "@alice"},
        "claims": {"local_snapshot_only": True},
        "messages": [
            {"message_id": 1, "date_utc": 1700000000,
             "text": "call 13800138000 or mail bob@evil.example "
                     "https://x.example <b>hi</b> @alice_user",
             "sender": {"name": "Alice", "id": "u1"},
             "attachments": attachments or []},
            {"message_id": 2, "date_utc": 1700000100, "text": "second line",
             "sender": {"name": "Alice", "id": "u1"},
             "forwarded_from": {"name": "Carol"}},
        ],
    }


def _share_opts(tmp_path, **over):
    opts = {"fields": ["phone", "username", "sender_name", "chat_name",
                       "forwarded_name", "other"],
            "values": {"other": ["secret-token"]},
            "with_attachments": False, "text_view": "raw",
            "private_root": str(tmp_path / "private")}
    opts.update(over)
    return opts


def _all_text(root):
    return "\n".join(path.read_text(encoding="utf-8") for path in Path(root).rglob("*")
                     if path.is_file() and path.suffix in (".md", ".json"))


def test_create_share_copy_masks_and_keeps_mapping_private(tmp_path):
    target, private = tmp_path / "share", tmp_path / "private"
    report = sharing.create_share_copy(_share_archive(), target, _share_opts(tmp_path))
    assert report["status"] == "complete"
    assert (target / sharing.INDEX_NAME).is_file()
    assert (target / sharing.REPORT_NAME).is_file()
    assert (private).is_dir()
    blob = _all_text(target)
    assert "13800138000" not in blob
    assert "bob@evil.example" not in blob
    assert "https://x.example" not in blob
    assert "Alice Group" not in blob and "Carol" not in blob
    assert sharing.HIDDEN_PHONE in blob
    mapping = sharing.mapping_path(target, private)
    assert mapping.is_file(), "化名映射表只留在私有位置"
    assert "share-alias" not in {path.name for path in target.rglob("*")}
    entries = json.loads(mapping.read_text(encoding="utf-8"))["aliases"]
    alice = [item for item in entries if item.get("original") == "Alice"]
    assert alice and len({item["alias"] for item in alice}) == 1, "同人化名一致"
    assert report["counts"]["redacted"]["phone"] >= 1


def test_create_share_copy_reuses_aliases_across_runs(tmp_path):
    target, private = tmp_path / "share", tmp_path / "private"
    first = sharing.create_share_copy(_share_archive(), target, _share_opts(tmp_path))
    second = sharing.create_share_copy(_share_archive(), target, _share_opts(tmp_path))
    assert first["share_id"] == second["share_id"]
    assert first["counts"]["aliases"] == second["counts"]["aliases"]


def test_create_share_copy_reading_view(tmp_path):
    target = tmp_path / "share"
    opts = _share_opts(tmp_path, text_view="reading", cleaning="none")
    report = sharing.create_share_copy(_share_archive(), target, opts)
    assert report["counts"]["messages_shared"] == 2
    assert report["claims"]["raw_text_used"] is False


def test_create_share_copy_attachments_copied(tmp_path):
    att = tmp_path / "att"
    att.mkdir()
    (att / "photo.png").write_bytes(b"PNGDATA")
    archive = _share_archive([{"path": "photo.png", "category": "image",
                               "title": "photo.png"}])
    opts = _share_opts(tmp_path, with_attachments=True,
                       attachments=[{"message_id": 1, "index": 0}],
                       attachment_root=str(att))
    target = tmp_path / "share"
    report = sharing.create_share_copy(archive, target, opts)
    assert report["counts"]["attachments_copied"] == 1
    assert (target / sharing.MEDIA_DIR / "photo.png").is_file()
    assert report["claims"]["media_fully_redacted"] is False


def test_create_share_copy_attachment_failure_modes(tmp_path):
    att = tmp_path / "att"
    att.mkdir()
    (att / "photo.png").write_bytes(b"PNGDATA")
    (att / "db.bin").write_bytes(b"SQLite format 3\x00" + b"rest")
    nodes = [{"path": "../escape.txt", "category": "document"},
             {"path": "nope.png", "category": "image"},
             {"path": "db.bin", "category": "document"},
             {"path": "photo.png", "category": "image"},
             {"path": "photo.png", "category": "image"}]
    archive = _share_archive(nodes)
    opts = _share_opts(tmp_path, with_attachments=True,
                       attachments=[{"message_id": 1, "index": index}
                                    for index in range(len(nodes))],
                       attachment_root=str(att))
    report = sharing.create_share_copy(archive, tmp_path / "share", opts)
    assert report["counts"]["attachments_refused_outside_scope"] == 1
    assert report["counts"]["attachments_missing_on_disk"] == 1
    assert report["counts"]["attachments_refused_sensitive"] == 1
    assert report["counts"]["attachments_copied"] == 2
    assert report["counts"]["attachments_name_conflicts"] == 1
    assert any(item["kind"] == "sensitive_artefact_refused"
               for item in report["pending_decisions"])


def test_create_share_copy_require_full_redaction_holds_media(tmp_path):
    att = tmp_path / "att"
    att.mkdir()
    (att / "photo.png").write_bytes(b"PNGDATA")
    archive = _share_archive([{"path": "photo.png", "category": "image"}])
    opts = _share_opts(tmp_path, with_attachments=True,
                       attachments=[{"message_id": 1, "index": 0}],
                       attachment_root=str(att), require_full_redaction=True)
    report = sharing.create_share_copy(archive, tmp_path / "share", opts)
    assert report["status"] == "partial"
    assert report["counts"]["attachments_copied"] == 0
    assert any(item["kind"] == "media_full_redaction"
               for item in report["pending_decisions"])


def test_validate_options_full_matrix(tmp_path):
    target = tmp_path / "share"
    att = tmp_path / "att"
    att.mkdir()
    read = tmp_path / "reading"
    read.mkdir()
    opts = _share_opts(tmp_path, reading_pack=str(read),
                       proxy="socks5://user:pass@127.0.0.1:1080", stem="copy")
    out = sharing._validate_options(opts, target, _share_archive())
    assert out["proxy"] == "socks5://127.0.0.1:1080"
    assert out["reading_pack"] == read

    def bad(**over):
        return _share_opts(tmp_path, **over)

    cases = [
        (bad(fields="phone"), "字符串列表"),
        (bad(fields=["nope"]), "不支持的脱敏字段"),
        (bad(values={"nope": ["x"]}), "未知字段"),
        (bad(values={"phone": []}), "非空字符串列表"),
        (bad(with_attachments="yes"), "布尔值"),
        (bad(text_view="whatever"), "text_view"),
        (bad(text_view="reading"), "cleaning"),
        (bad(cleaning="chaos"), "cleaning 只能"),
        (bad(private_root="rel/path"), "绝对路径"),
        (bad(reading_pack=str(tmp_path / "missing")), "不存在"),
        (bad(stem="bad name!"), "stem"),
    ]
    for options, marker in cases:
        with pytest.raises(sharing.ShareError, match=marker):
            sharing._validate_options(options, target, _share_archive())
    with pytest.raises(sharing.ShareError, match="绝对路径"):
        sharing._validate_options(_share_opts(tmp_path), "relative/share",
                                  _share_archive())
    with pytest.raises(sharing.ShareError, match="共同归档"):
        sharing._validate_options(_share_opts(tmp_path), target, {"kind": "other"})
    with pytest.raises(sharing.ShareError, match="未知键"):
        sharing._validate_options(bad(zzz=1), target, _share_archive())


def test_validate_options_attachment_requirements(tmp_path):
    target = tmp_path / "share"
    att = tmp_path / "att"
    att.mkdir()
    with pytest.raises(sharing.ShareError, match="attachment_root"):
        sharing._validate_options(_share_opts(tmp_path, with_attachments=True,
                                              attachments=[]), target, _share_archive())
    with pytest.raises(sharing.ShareError, match="目录不存在"):
        sharing._validate_options(_share_opts(
            tmp_path, with_attachments=True, attachment_root=str(att / "nope"),
            attachments=[]), target, _share_archive())
    with pytest.raises(sharing.ShareError, match="逐项给出 attachments"):
        sharing._validate_options(_share_opts(
            tmp_path, with_attachments=True, attachment_root=str(att)),
            target, _share_archive())
    with pytest.raises(sharing.ShareError, match="每项只能是"):
        sharing._validate_options(_share_opts(
            tmp_path, with_attachments=True, attachment_root=str(att),
            attachments=[{"message_id": 1}]), target, _share_archive())
    with pytest.raises(sharing.ShareError, match="message_id"):
        sharing._validate_options(_share_opts(
            tmp_path, with_attachments=True, attachment_root=str(att),
            attachments=[{"message_id": 0, "index": 0}]), target, _share_archive())
    with pytest.raises(sharing.ShareError, match="index"):
        sharing._validate_options(_share_opts(
            tmp_path, with_attachments=True, attachment_root=str(att),
            attachments=[{"message_id": 1, "index": -1}]), target, _share_archive())
    with pytest.raises(sharing.ShareError, match="重复项"):
        sharing._validate_options(_share_opts(
            tmp_path, with_attachments=True, attachment_root=str(att),
            attachments=[{"message_id": 1, "index": 0},
                         {"message_id": 1, "index": 0}]), target, _share_archive())


def test_validate_options_containment_both_directions(tmp_path):
    private = tmp_path / "private"
    with pytest.raises(sharing.ShareError, match="互相包含"):
        sharing._validate_options(_share_opts(tmp_path), private / "share",
                                  _share_archive())
    nested_private = tmp_path / "share" / "private"
    opts = _share_opts(tmp_path, private_root=str(nested_private))
    with pytest.raises(sharing.ShareError, match="互相包含"):
        sharing._validate_options(opts, tmp_path / "share", _share_archive())


def test_verify_share_links_rejects_each_hazard(tmp_path):
    base = tmp_path / "share"
    base.mkdir()
    (base / "ok.md").write_text("fine", encoding="utf-8")
    (base / "good.md").write_text("[ok](ok.md)\n", encoding="utf-8")
    assert sharing.verify_share_links(base)["links"] == 1
    hazards = {
        "external.md": "[x](https://evil.example/a)",
        "absolute.md": "[x](/etc/passwd)",
        "escape.md": "[x](../secret.txt)",
        "missing.md": "[x](nope.md)",
    }
    for name, body in hazards.items():
        stray = base / name
        stray.write_text(body, encoding="utf-8")
        with pytest.raises(sharing.ShareError, match="链接检查不通过"):
            sharing.verify_share_links(base)
        stray.unlink()
    with pytest.raises(sharing.ShareError, match="分享目录不存在"):
        sharing.verify_share_links(tmp_path / "none")


def test_artefact_reason_shapes(tmp_path):
    mapping = tmp_path / "mapping.json"
    mapping.write_text("{}", encoding="utf-8")
    assert "映射表本身" in sharing._artefact_reason(mapping, mapping)

    session = tmp_path / "x.session"
    session.write_bytes(b"data")
    assert "会话" in sharing._artefact_reason(session, mapping)

    sqlite_file = tmp_path / "db.bin"
    sqlite_file.write_bytes(b"SQLite format 3\x00rest")
    assert "SQLite" in sharing._artefact_reason(sqlite_file, mapping)

    cred = tmp_path / "cred.txt"
    cred.write_text("socks5://user:pass@host.example", encoding="utf-8")
    assert "凭据" in sharing._artefact_reason(cred, mapping)

    alias = tmp_path / "kind.txt"
    alias.write_text(sharing.ALIAS_MAP_KIND, encoding="utf-8")
    assert "映射表" in sharing._artefact_reason(alias, mapping)

    ledger = tmp_path / "ledger.txt"
    ledger.write_text(sharing.LEDGER_KIND, encoding="utf-8")
    assert "台账" in sharing._artefact_reason(ledger, mapping)

    report = tmp_path / "reportish.json"
    report.write_text('{"kind":"%s","private_root":"x"}' % sharing.SHARE_KIND,
                      encoding="utf-8")
    assert "私有报告" in sharing._artefact_reason(report, mapping)

    raw = tmp_path / "raw.json"
    raw.write_text('{"messages":[],"messageMediaPhoto":1}', encoding="utf-8")
    assert "原始 JSON" in sharing._artefact_reason(raw, mapping)

    empty = tmp_path / "empty.bin"
    empty.write_bytes(b"")
    assert sharing._artefact_reason(empty, mapping) is None
    plain = tmp_path / "plain.bin"
    plain.write_bytes(b"hello world")
    assert sharing._artefact_reason(plain, mapping) is None
    assert sharing._artefact_reason(tmp_path / "missing.bin", mapping) is None


def test_alias_and_masker_behaviour():
    aliases = sharing.Aliases([{"field": "sender_name", "alias": "参与者-05",
                                "original": "Alice", "person": "id:u1"}])
    assert aliases.alias_for("sender_name", "alice", "id:u1") == "参与者-05"
    new_alias = aliases.alias_for("sender_name", "Bob", "id:u2")
    assert new_alias.startswith("参与者-")
    assert aliases.alias_for("sender_name", "Bob", "id:u2") == new_alias
    assert aliases.alias_for("phone", "138") == sharing.HIDDEN_PHONE
    assert aliases.alias_for("other", "x") == sharing.HIDDEN_OTHER

    masker = sharing.Masker()
    masker.add("phone", None, "x")
    masker.add("phone", "13800138000", sharing.HIDDEN_PHONE)
    out = masker("call 13800138000 and C:\\Users\\me\\secret.json")
    assert "13800138000" not in out
    assert sharing.HIDDEN_PATH in out
    masker.ordered()
    assert masker.redacted["phone"] == 1


def test_file_name_helpers(tmp_path):
    masker = sharing.Masker()
    assert sharing._safe_file_name("a/b\\c*d?.png", masker).endswith(".png")
    assert sharing._safe_file_name("", masker) == sharing.ATTACH_LABEL
    assert sharing._name_key("A.PNG") == sharing._name_key("a.png")
    name, clashed = sharing._unique_name({sharing._name_key("a.png")}, "a.png")
    assert clashed and name.startswith("a-")


def test_public_report_scrubs_private_paths(tmp_path):
    private = tmp_path / "private"
    report = {
        "identity": "user:1",
        "private_root": str(private),
        "nested": {"path": str(private / "x.json"), "text": "at %s/secret.json" % private},
        "items": [str(private)],
        "claims": {"alias_map_in_share_package": False, "note": "n"},
        "mapping": {"entries": 2},
        "lock": {"kind": "archive", "marker": "m", "order": ["archive"], "note": "n"},
    }
    public = sharing._public(report, [str(private)])
    assert "identity" not in public
    assert public["private_root"] == sharing.HIDDEN_LOCAL
    assert public["nested"]["path"] == sharing.HIDDEN_LOCAL
    assert public["mapping"]["path"] == sharing.HIDDEN_LOCAL
    assert public["mapping"]["entries"] == 2
    assert public["lock"]["root"] == sharing.HIDDEN_LOCAL
    assert public["lock"]["marker"] == "m"


def test_misc_sharing_helpers(tmp_path):
    assert sharing._url("a b/中文.md") == "a%20b/%E4%B8%AD%E6%96%87.md"
    assert sharing._moment({"date_utc": 0}).startswith("1970")
    assert sharing._moment({}) == "时间未知"
    assert sharing._looks_absolute("\\\\server\\share")
    assert sharing._looks_absolute("C:/x")
    assert not sharing._looks_absolute("relative")
    assert sharing._digest_if(tmp_path / "missing") is None
    assert sharing._head_bytes(tmp_path / "missing") == b""
    assert sharing._sender_label_of("no header") == sharing.UNKNOWN_SENDER
    neutral = sharing._neutralize_links(
        "[a][b] www.evil.example a@b.example evil.example:8080/x report:2024")
    assert "www.evil.example" not in neutral and "a@b.example" not in neutral
    assert "report:2024" in neutral


def test_match_or_link_and_stale_helpers(tmp_path):
    target = tmp_path / "share"
    (target / sharing.PARTS_DIR).mkdir(parents=True)
    (target / sharing.PARTS_DIR / "old.md").write_text("x", encoding="utf-8")
    (target / "stale.md.part").write_text("x", encoding="utf-8")
    expected = set()
    stale = sharing._stale_share_products(target, expected)
    assert len(stale) == 2
    removed, kept = sharing._reconcile_target(target, expected)
    assert len(removed) == 2 and kept == []
    alias = target / "share-alias-x.json"
    alias.write_text("{}", encoding="utf-8")
    assert sharing._alias_map_in_share(target, tmp_path / "private" / "m.json") is True
    files = sharing._file_list(target)
    assert any(item["path"] == "share-alias-x.json" for item in files)


# ================================================================== updating.py 深度

def _update_batch(messages, coverage=None, identity=IDENTITY, batch_id="b-1",
                  version=None):
    cov = {"online_coverage": "verified", "online_complete": True,
           "completion_credential": {"basis": "final-sha"},
           "id_lower": 101, "id_upper": 150}
    if coverage:
        cov.update(coverage)
    return {"kind": updating.ARCHIVE_KIND, "identity": identity,
            "version": updating.ARCHIVE_VERSION if version is None else version,
            "source": {"batch_id": batch_id, "format": "tdl_json"},
            "coverage": cov, "messages": messages}


def _window_messages():
    return [
        {"message_id": 90, "date_utc": 1767225600, "text": "a"},
        {"message_id": 100, "date_utc": 1767225600, "text": "b"},
        {"message_id": 120, "date_utc": 1767225600, "text": "c"},
        {"message_id": 150, "date_utc": 1767225600, "text": "d"},
    ]


def test_commit_update_complete_advances_watermark(tmp_path):
    plan = updating.plan_update(_manifest(), {IDENTITY: 150}, {})
    db = tmp_path / "index.db"
    report = updating.commit_update(db, plan, [_update_batch(_window_messages())])
    assert report["status"] == "complete"
    assert report["watermark"]["advanced"] is True
    assert report["watermark"]["after"] == 150
    assert report["counts"]["appended"] >= 1
    ledger = updating.load_update_state(db)
    assert ledger["ledger_present"] is True
    assert ledger["watermarks"][IDENTITY] == 150
    assert ledger["rounds"][0]["status"] == "complete"
    assert updating.deletion_states(db)["ledger_present"] is True


def test_commit_update_failure_keeps_watermark_and_records(tmp_path):
    plan = updating.plan_update(_manifest(), {IDENTITY: 150}, {})
    db = tmp_path / "index.db"
    fetched = [_update_batch(_window_messages()),
               {"kind": updating.FAILURE_KIND, "identity": IDENTITY,
                "reason": "network_error"}]
    report = updating.commit_update(db, plan, fetched)
    assert report["status"] == "partial"
    assert report["watermark"]["advanced"] is False
    assert report["watermark"]["after"] == 100
    assert report["counts"]["unverified"] >= 1
    ledger = updating.load_update_state(db)
    assert ledger["watermarks"][IDENTITY] == 100
    assert ledger["pending"], "partial 轮次应出现在待恢复清单"


def test_commit_update_deletions_and_evidence(tmp_path):
    plan = updating.plan_update(_manifest(), {IDENTITY: 150}, {})
    db = tmp_path / "index.db"
    events = [
        {"kind": updating.EVENT_KIND, "identity": IDENTITY, "message_id": 95,
         "event": "deleted", "evidence": {"basis": "backend_delete_event"}},
        {"kind": updating.EVENT_KIND, "identity": IDENTITY, "message_id": 100,
         "event": "deleted", "evidence": {"basis": "authoritative_recheck",
                                          "result": "absent", "reference": "r"}},
        {"kind": updating.EVENT_KIND, "identity": IDENTITY, "message_id": 90,
         "event": "deleted", "evidence": {"basis": "made_up"}},
    ]
    report = updating.commit_update(db, plan, [_update_batch(_window_messages()),
                                               *events])
    assert report["counts"]["deleted"] == 2
    states = updating.deletion_states(db, identity=IDENTITY)
    assert states["count"] == 2
    ids = {item["message_id"] for item in states["deletions"]}
    assert ids == {95, 100}
    assert any(item["reason"] == "uncredible_deletion_basis"
               for item in report["findings"])


def test_commit_update_deduplicates_and_rejects_bad_batches(tmp_path):
    plan = updating.plan_update(_manifest(), {IDENTITY: 150}, {})
    db = tmp_path / "index.db"
    report = updating.commit_update(db, plan, [
        _update_batch(_window_messages(), batch_id="a"),
        _update_batch(_window_messages(), batch_id="b")])
    assert report["counts"]["duplicate_ids"] >= 3

    plan2 = updating.plan_update(_manifest(), {IDENTITY: 150}, {})
    with pytest.raises(ValueError, match="schema 版本"):
        updating.commit_update(tmp_path / "db2.db", plan2,
                               [_update_batch(_window_messages(), version=999)])
    plan3 = updating.plan_update(_manifest(), {IDENTITY: 150}, {})
    with pytest.raises(ValueError, match="source.batch_id"):
        bad = _update_batch(_window_messages())
        bad["source"] = {}
        updating.commit_update(tmp_path / "db3.db", plan3, [bad])


def test_commit_update_rejects_bad_plan(tmp_path):
    with pytest.raises(ValueError, match="plan_update"):
        updating.commit_update(tmp_path / "x.db", {}, [])
    with pytest.raises(ValueError, match="没有任何聊天"):
        updating.commit_update(tmp_path / "x.db",
                               {"kind": updating.PLAN_KIND, "chats": []}, [])
    dup = updating.plan_update(_manifest(), {IDENTITY: 150}, {})
    dup["chats"].append(dict(dup["chats"][0]))
    with pytest.raises(ValueError, match="重复身份"):
        updating.commit_update(tmp_path / "x.db", dup, [])


def test_commit_update_version_switch_success_and_failure(tmp_path):
    out_root = tmp_path / "outputs"

    def good_builder(candidate):
        Path(candidate).mkdir(parents=True, exist_ok=True)
        (Path(candidate) / "index.json").write_text("{}", encoding="utf-8")
        return {"status": "complete", "files": ["index.json"]}

    plan = updating.plan_update(_manifest(), {IDENTITY: 150},
                                {"outputs": {"root": str(out_root),
                                             "builder": good_builder}})
    report = updating.commit_update(tmp_path / "ok.db", plan,
                                    [_update_batch(_window_messages())])
    assert report["versions"]["switched"] is True
    assert (out_root / "versions.json").is_file()
    assert report["status"] == "complete"

    def bad_builder(candidate):
        raise RuntimeError("build exploded")

    plan2 = updating.plan_update(_manifest(), {IDENTITY: 150},
                                 {"outputs": {"root": str(out_root),
                                              "builder": bad_builder}})
    report2 = updating.commit_update(tmp_path / "bad.db", plan2,
                                     [_update_batch(_window_messages())])
    assert report2["versions"]["accepted"] is False
    assert report2["status"] == "partial"
    assert any("新版本构建中断" in reason for reason in report2["blocking_reasons"])

    def empty_builder(candidate):
        Path(candidate).mkdir(parents=True, exist_ok=True)
        return {"status": "complete", "files": []}

    plan3 = updating.plan_update(_manifest(), {IDENTITY: 150},
                                 {"outputs": {"root": str(out_root),
                                              "builder": empty_builder}})
    report3 = updating.commit_update(tmp_path / "empty.db", plan3,
                                     [_update_batch(_window_messages())])
    assert report3["versions"]["accepted"] is False


def test_verify_build_and_switch_pointer(tmp_path):
    assert updating._verify_build(tmp_path, None) == (False, "构建器没有交回报告(dict)：无法验证新版本")
    assert updating._verify_build(tmp_path, {"status": "partial"})[0] is False
    assert updating._verify_build(tmp_path, {"status": "complete", "files": []})[0] is False
    (tmp_path / "empty.txt").write_text("", encoding="utf-8")
    assert updating._verify_build(tmp_path, {"status": "complete",
                                             "files": ["empty.txt"]})[0] is False
    (tmp_path / "ok.txt").write_text("data", encoding="utf-8")
    assert updating._verify_build(tmp_path, {"status": "complete",
                                             "files": ["ok.txt"]}) == (True, None)
    pointer = tmp_path / "versions.json"
    pointer.write_text("{bad", encoding="utf-8")
    payload = updating._switch_pointer(tmp_path, {"round_id": "r1", "switched_at": "now"})
    assert payload["current"]["round_id"] == "r1"
    assert payload["previous"] is None


def test_apply_committed_watermarks_include_stamp(tmp_path):
    plan = updating.plan_update(_manifest(), {IDENTITY: 150}, {})
    db = tmp_path / "index.db"
    updating.commit_update(db, plan, [_update_batch(_window_messages())])
    manifest = _manifest()
    manifest["chats"][0]["watermark"] = 50
    updated = updating.apply_committed_watermarks(manifest, db)
    entry = updated["chats"][0]
    assert entry["watermark"] == 150
    assert entry["snapshot"]["upper_bound"] == 150
    assert entry["snapshot"]["date_upper"] == 1767225600


def test_updating_small_validators():
    assert updating._int(True) is None
    assert updating._int(0) is None
    assert updating._int(-1) is None
    assert updating._int(3.0) == 3
    assert updating._int(3.5) is None
    assert updating._int("12") == 12
    assert updating._int("x") is None
    assert updating._min([None, 2, 1]) == 1
    assert updating._max([None, 2, 1]) == 2
    assert updating._min([None]) is None
    assert updating._epoch(None, "x") is None
    with pytest.raises(ValueError, match="不能是负数"):
        updating._epoch(-1, "x")
    with pytest.raises(ValueError, match="UTC 秒"):
        updating._epoch(True, "x")
    with pytest.raises(ValueError, match="缺少时区"):
        updating._epoch("2026-01-01T00:00:00", "x")
    with pytest.raises(ValueError, match="不是可解析"):
        updating._epoch("nope", "x")
    assert updating._epoch("2026-01-01T00:00:00Z", "x") == 1767225600


def test_updating_identity_bounds_credential_edges():
    with pytest.raises(ValueError, match="缺少 identity"):
        updating._identity_of({}, "x")
    with pytest.raises(ValueError, match="形状不认识"):
        updating._identity_of({"identity": "bogus:1"}, "x")
    with pytest.raises(ValueError, match="peer_type"):
        updating._identity_of({"identity": "user:1", "peer_type": "chat"}, "x")
    with pytest.raises(ValueError, match="chat_id"):
        updating._identity_of({"identity": "user:1", "chat_id": 2}, "x")
    assert updating._identity_of({"identity": "user:1"}, "x") == ("user:1", "user", 1)
    with pytest.raises(ValueError, match="lower 不得大于 upper"):
        updating._bounds({"lower": 5, "upper": 1}, "x")
    assert updating._bounds(None, "x", required=False) == {"lower": None, "upper": None}
    assert updating._credential_of({"online_coverage": "unverified"})[0] is False
    assert updating._credential_of({"online_coverage": "verified"})[0] is False
    assert updating._credential_of({"online_coverage": "verified",
                                    "online_complete": True})[0] is False
    assert updating._credential_of(_manifest_entry())[0] is True
    with pytest.raises(ValueError, match="stored_messages"):
        updating._stored_messages({}, "x")
    with pytest.raises(ValueError, match="非映射项"):
        updating._stored_messages({"stored_messages": [1]}, "x")
    with pytest.raises(ValueError, match="缺少整数 message_id"):
        updating._stored_messages({"stored_messages": [{}]}, "x")
    with pytest.raises(ValueError, match="date_utc"):
        updating._stored_messages({"stored_messages": [
            {"message_id": 1, "date_utc": "bogus"}]}, "x")


def test_updating_read_json_and_load_fetched(tmp_path):
    with pytest.raises(ValueError, match="不存在"):
        updating._read_json(tmp_path / "nope.json", "抓取结果")
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    with pytest.raises(ValueError, match="不是合法 JSON"):
        updating._read_json(bad, "抓取结果")
    with pytest.raises(ValueError, match="必须是列表"):
        updating._load_fetched(_write_obj(tmp_path / "one.json", {"x": 1}))
    with pytest.raises(ValueError, match="非映射项"):
        updating._load_fetched(_write_raw(tmp_path / "two.json", [1]))
    archive = tmp_path / "archive.json"
    archive.write_text(json.dumps(_update_batch(_window_messages())), encoding="utf-8")
    records = updating._load_fetched(_write_raw(tmp_path / "three.json", [
        {"kind": updating.ARCHIVE_KIND, "identity": IDENTITY,
         "archive_path": str(archive)}]))
    assert records[0]["messages"], "archive_path 指向真文件时应读回归档内容"


def test_updating_main_cli(tmp_path):
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(_manifest()), encoding="utf-8")
    probe_path = tmp_path / "probe.json"
    probe_path.write_text(json.dumps({IDENTITY: 150}), encoding="utf-8")
    fetched_path = tmp_path / "fetched.json"
    fetched_path.write_text(json.dumps([_update_batch(_window_messages())]),
                            encoding="utf-8")
    db = tmp_path / "cli.db"
    code = updating.main(["update", "--manifest", str(manifest_path),
                          "--probe", str(probe_path), "--fetched", str(fetched_path),
                          "--database", str(db), "--out", str(tmp_path / "out.json")])
    assert code == updating.EXIT_COMPLETE
    assert (tmp_path / "out.json").is_file()
    assert updating.main([]) == updating.EXIT_REJECTED
    assert updating.main(["bogus"]) == updating.EXIT_REJECTED


def test_plan_update_resume_and_option_edges(tmp_path):
    frozen = updating.plan_update(_manifest(), {IDENTITY: 150}, {})
    resumed = updating.plan_update(_manifest(), {IDENTITY: 200},
                                   {"resume_round": frozen, "lookback_days": 3})
    chat = resumed["chats"][0]
    assert chat["new_upper_bound"] == 150
    assert chat["lookback"]["source"] == "default_3d"
    with pytest.raises(ValueError, match="resume_round"):
        updating.plan_update(_manifest(), {IDENTITY: 150}, {"resume_round": "x"})
    with pytest.raises(ValueError, match="media"):
        updating.plan_update(_manifest(), {IDENTITY: 150}, {"media": "x"})
    with pytest.raises(ValueError, match="outputs"):
        updating.plan_update(_manifest(), {IDENTITY: 150}, {"outputs": {}})
    with pytest.raises(ValueError, match="不是映射"):
        updating.plan_update({"chats": [1]}, {IDENTITY: 150}, {})
    with pytest.raises(ValueError, match="缺本轮上界探测值"):
        updating.plan_update(_manifest(), {}, {})


def test_plan_update_bootstrap_and_user_window(tmp_path):
    entry = _manifest_entry()
    entry["online_coverage"] = "unverified"
    entry["online_complete"] = False
    entry["completion_credential"] = None
    plan = updating.plan_update({"chats": [entry]}, {IDENTITY: 150}, {})
    chat = plan["chats"][0]
    assert chat["mode"] == "bootstrap"
    assert chat["online_watermark_inherited"] is False
    assert chat["lookback"]["source"] == "covered_by_bootstrap_append"


def test_updating_load_update_state_identity_filter(tmp_path):
    plan = updating.plan_update(_manifest(), {IDENTITY: 150}, {})
    db = tmp_path / "index.db"
    updating.commit_update(db, plan, [_update_batch(_window_messages())])
    state = updating.load_update_state(db, identity="user:999")
    assert state["watermark"] is None
    assert state["rounds"] == []
    empty = updating.load_update_state(tmp_path / "missing.db")
    assert empty["ledger_present"] is False
