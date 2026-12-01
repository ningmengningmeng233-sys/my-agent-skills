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
import sys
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
