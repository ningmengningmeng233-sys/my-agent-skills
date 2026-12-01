# -*- coding: utf-8 -*-
"""D 线补测：lieflat-less-ai-tone 的提交通道与编码/换行保真。

覆盖 SafeFileCommitEngine 的真实写盘行为：编码识别、BOM/CRLF 原样保留、按原始
字节判定的 No-Op、故障注入下的原子回滚、排他备份唯一性、_sha256 与非空/路径
边界。机械验证器本身由既有测试覆盖（其耗时长且与提交通道正交），这里统一按
`PASS_MECHANICAL` 桩住，只测落盘合同，不改任何源码。
"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import file_commit
from file_commit import NoClobberUnavailable, SafeFileCommitEngine


def _pass_validator(monkeypatch):
    monkeypatch.setattr(
        SafeFileCommitEngine, "_run_mechanical_validator",
        staticmethod(lambda *a: ("PASS_MECHANICAL", [], 0)))


def test_inspect_file_detects_bom_encoding_and_newline(tmp_path):
    plain = tmp_path / "plain.md"
    plain.write_bytes(b"a\nb\n")
    info = SafeFileCommitEngine.inspect_file(plain)
    assert info["has_bom"] is False
    assert info["encoding"] == "utf-8"
    assert info["newline"] == "\n"

    bom = tmp_path / "bom.md"
    bom.write_bytes(b"\xef\xbb\xbfa\r\nb\r\n")
    info = SafeFileCommitEngine.inspect_file(bom)
    assert info["has_bom"] is True
    assert info["encoding"] == "utf-8-sig"
    assert info["newline"] == "\r\n"


def test_commit_preserves_utf8_lf_target(tmp_path, monkeypatch):
    _pass_validator(monkeypatch)
    target = tmp_path / "doc.md"
    target.write_bytes(b"a\nb\n")
    result = SafeFileCommitEngine.commit_rewrite(target, "a\nb changed\n")
    assert result["status"] == "COMMITTED"
    assert result["written"] is True
    assert target.read_bytes() == b"a\nb changed\n"
    assert Path(result["backup_path"]).read_bytes() == b"a\nb\n"


def test_commit_preserves_single_bom(tmp_path, monkeypatch):
    _pass_validator(monkeypatch)
    target = tmp_path / "bom.md"
    target.write_bytes(b"\xef\xbb\xbfa\r\nb\r\n")
    result = SafeFileCommitEngine.commit_rewrite(target, "a\nb changed\n")
    assert result["status"] == "COMMITTED"
    raw = target.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    assert not raw.startswith(b"\xef\xbb\xbf\xef\xbb\xbf"), "不得叠成双 BOM"
    assert raw == b"\xef\xbb\xbfa\r\nb changed\r\n"


def test_commit_preserves_crlf_newlines(tmp_path, monkeypatch):
    _pass_validator(monkeypatch)
    target = tmp_path / "crlf.md"
    target.write_bytes(b"a\r\nb\r\n")
    result = SafeFileCommitEngine.commit_rewrite(target, "a\nb changed\n")
    assert result["status"] == "COMMITTED"
    assert target.read_bytes() == b"a\r\nb changed\r\n"


def test_commit_rejects_candidate_with_own_bom(tmp_path, monkeypatch):
    _pass_validator(monkeypatch)
    target = tmp_path / "doc.md"
    target.write_bytes(b"plain\n")
    result = SafeFileCommitEngine.commit_rewrite(target, "\ufeffx\n")
    assert result["status"] == "BLOCKED"
    assert result["written"] is False
    assert target.read_bytes() == b"plain\n"


def test_non_utf8_and_broken_binary_are_rejected_without_corruption(tmp_path, monkeypatch):
    _pass_validator(monkeypatch)
    gb = tmp_path / "gb.md"
    gb_bytes = "中文内容\n".encode("gb18030")
    gb.write_bytes(gb_bytes)
    result = SafeFileCommitEngine.commit_rewrite(gb, "中文内容改\n")
    assert result["status"] == "ERROR"
    assert gb.read_bytes() == gb_bytes
    assert list(tmp_path.glob("*.bak*")) == []

    binary = tmp_path / "binary.md"
    binary_bytes = b"\xff\xfe\x00\x01broken"
    binary.write_bytes(binary_bytes)
    result = SafeFileCommitEngine.commit_rewrite(binary, "text\n")
    assert result["status"] == "ERROR"
    assert binary.read_bytes() == binary_bytes


def test_noop_by_raw_bytes_does_not_touch_file(tmp_path, monkeypatch):
    _pass_validator(monkeypatch)

    def forbidden(*args, **kwargs):
        raise AssertionError("No-Op 不应进入任何写盘路径")

    monkeypatch.setattr(SafeFileCommitEngine, "overwrite_atomically",
                        staticmethod(forbidden))
    target = tmp_path / "same.md"
    target.write_bytes("甲\n乙\n".encode("utf-8"))
    result = SafeFileCommitEngine.commit_rewrite(target, "甲\n乙\n")
    assert result["status"] == "NOOP"
    assert result["written"] is False
    assert target.read_bytes() == "甲\n乙\n".encode("utf-8")
    assert list(tmp_path.glob("*.bak*")) == []


def test_noop_after_newline_normalization_on_crlf_target(tmp_path, monkeypatch):
    _pass_validator(monkeypatch)
    target = tmp_path / "crlf.md"
    target.write_bytes(b"a\r\nb\r\n")
    result = SafeFileCommitEngine.commit_rewrite(target, "a\nb\n")
    assert result["status"] == "NOOP"
    assert target.read_bytes() == b"a\r\nb\r\n"


def test_force_interrupt_rolls_back_without_half_written_file(tmp_path, monkeypatch):
    _pass_validator(monkeypatch)
    target = tmp_path / "doc.md"
    target.write_bytes(b"original\n")
    result = SafeFileCommitEngine.commit_rewrite(target, "new\n", force_interrupt=True)
    assert result["status"] == "ROLLED_BACK"
    assert target.read_bytes() == b"original\n"
    assert list(tmp_path.glob("*.tmp")) == []
    assert list(tmp_path.glob("*.bak*")) == [], "替换前中断不得留下孤儿备份"


def test_overwrite_atomically_aborts_on_simulated_interrupt(tmp_path):
    target = tmp_path / "doc.md"
    target.write_bytes(b"original\n")
    outcome = SafeFileCommitEngine.overwrite_atomically(
        target, b"new\n", fail_at="replace")
    assert outcome["status"] == "ABORTED"
    assert target.read_bytes() == b"original\n"
    assert list(tmp_path.glob("*.tmp")) == []


def test_corrupt_write_rolls_back_from_backup(tmp_path, monkeypatch):
    _pass_validator(monkeypatch)
    target = tmp_path / "doc.md"
    target.write_bytes(b"original\n")
    result = SafeFileCommitEngine.commit_rewrite(
        target, "new\n", simulate_corrupt_write=True)
    assert result["status"] == "ROLLED_BACK"
    assert target.read_bytes() == b"original\n"
    backup = Path(result["backup_path"])
    assert backup.is_file()
    assert backup.read_bytes() == b"original\n", "备份必须准确保留原始字节"


def test_expected_hash_mismatch_aborts_race(tmp_path, monkeypatch):
    _pass_validator(monkeypatch)
    target = tmp_path / "doc.md"
    target.write_bytes(b"original\n")
    result = SafeFileCommitEngine.commit_rewrite(
        target, "new\n", expected_hash="0" * 64)
    assert result["status"] == "ABORTED_RACE"
    assert target.read_bytes() == b"original\n"
    assert list(tmp_path.glob("*.bak*")) == []


def test_backup_name_is_unique_and_never_overwrites(tmp_path, monkeypatch):
    _pass_validator(monkeypatch)
    target = tmp_path / "doc.md"
    target.write_bytes(b"original\n")
    existing = tmp_path / "doc.md.bak"
    existing.write_bytes(b"first backup")
    result = SafeFileCommitEngine.commit_rewrite(target, "new\n")
    assert result["status"] == "COMMITTED"
    assert existing.read_bytes() == b"first backup", "既有备份绝不能被覆盖"
    assert (tmp_path / "doc.md.bak1").read_bytes() == b"original\n"


def test_sha256_known_vectors():
    assert file_commit._sha256(b"") == (
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")
    assert file_commit._sha256(b"abc") == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
    payload = "编码边界".encode("utf-8")
    assert file_commit._sha256(payload) == hashlib.sha256(payload).hexdigest()


def test_commit_to_empty_file_at_unicode_path(tmp_path, monkeypatch):
    _pass_validator(monkeypatch)
    directory = tmp_path / "目录 名"
    directory.mkdir()
    target = directory / "稿 件 v1.md"
    target.write_bytes(b"")
    result = SafeFileCommitEngine.commit_rewrite(target, "正文\n")
    assert result["status"] == "COMMITTED"
    assert target.read_bytes() == "正文\n".encode("utf-8")
    assert [p.name for p in directory.glob("*.tmp")] == []
    assert [p.name for p in directory.glob("*.partial")] == []


def test_create_exclusive_refuses_existing_name(tmp_path):
    target = tmp_path / "name.md"
    assert SafeFileCommitEngine.create_exclusive(target, b"first") is True
    assert target.read_bytes() == b"first"
    assert SafeFileCommitEngine.create_exclusive(target, b"second") is False
    assert target.read_bytes() == b"first", "已存在的名字绝不被截断或覆盖"


def test_commit_new_file_uses_no_clobber_semantics(tmp_path):
    target = tmp_path / "deliver.md"
    try:
        assert SafeFileCommitEngine.commit_new_file(target, b"payload") is True
    except NoClobberUnavailable:
        pytest.skip("本文件系统不支持硬链接独占挂名")
    assert target.read_bytes() == b"payload"
    assert SafeFileCommitEngine.commit_new_file(target, b"other") is False
    assert target.read_bytes() == b"payload"


def test_overwrite_atomically_rejects_unknown_injection_point(tmp_path):
    target = tmp_path / "doc.md"
    target.write_bytes(b"original\n")
    with pytest.raises(ValueError, match="故障注入点"):
        SafeFileCommitEngine.overwrite_atomically(
            target, b"new\n", fail_at="nowhere")
    assert target.read_bytes() == b"original\n"


# ------------------------------------------------------- 机械验证门（真实验证器）


def test_commit_passes_real_validator_then_commits(tmp_path):
    target = tmp_path / "doc.md"
    target.write_text("原文一句。\n", encoding="utf-8")
    result = SafeFileCommitEngine.commit_rewrite(target, "原文一句。\n追加一句。\n")
    assert result["status"] == "COMMITTED"
    assert result["verdict"] == "PASS_MECHANICAL"
    assert target.read_text(encoding="utf-8") == "原文一句。\n追加一句。\n"
    assert Path(result["backup_path"]).read_text(encoding="utf-8") == "原文一句。\n"


def test_commit_blocks_on_real_fail_verdict_without_touching_target(tmp_path):
    target = tmp_path / "doc.md"
    original = "他说：“今天很好。”她回答：“确实。”\n"
    target.write_text(original, encoding="utf-8")
    result = SafeFileCommitEngine.commit_rewrite(
        target, "他说：“今天很糟。”她回答：“确实。”\n")
    assert result["status"] == "BLOCKED"
    assert result["verdict"] == "FAIL"
    assert result["written"] is False
    assert any("citation_altered" in issue for issue in result["issues"])
    assert target.read_text(encoding="utf-8") == original


def test_commit_blocks_on_real_review_verdict(tmp_path):
    target = tmp_path / "doc.md"
    original = "第一段。\n"
    target.write_text(original, encoding="utf-8")
    result = SafeFileCommitEngine.commit_rewrite(
        target, "第一段。\n新增莫名其妙的一句话。\n")
    assert result["status"] == "BLOCKED"
    assert result["verdict"] == "REVIEW"
    assert target.read_text(encoding="utf-8") == original


# ------------------------------------------------- 提交隔离与唯一备份冲突重试


def test_unique_backup_resumes_next_index_when_name_taken(tmp_path):
    target = tmp_path / "doc.md"
    target.write_bytes(b"original\n")
    (tmp_path / "doc.md.bak").write_bytes(b"taken-0")
    (tmp_path / "doc.md.bak1").write_bytes(b"taken-1")
    backup = SafeFileCommitEngine._create_unique_backup(target, b"original\n")
    assert backup.name == "doc.md.bak2"
    assert backup.read_bytes() == b"original\n"
    assert (tmp_path / "doc.md.bak").read_bytes() == b"taken-0"
    assert (tmp_path / "doc.md.bak1").read_bytes() == b"taken-1"


def test_unique_backup_detects_readback_corruption(tmp_path, monkeypatch):
    target = tmp_path / "doc.md"
    target.write_bytes(b"original\n")
    real_read = Path.read_bytes

    def corrupting_read(self):
        data = real_read(self)
        return data + b"X" if self.name.startswith("doc.md.bak") else data

    monkeypatch.setattr(Path, "read_bytes", corrupting_read)
    with pytest.raises(OSError, match="备份回读"):
        SafeFileCommitEngine._create_unique_backup(target, b"original\n")


def test_unique_backup_exhaustion_raises(tmp_path, monkeypatch):
    target = tmp_path / "doc.md"
    target.write_bytes(b"original\n")
    monkeypatch.setattr(file_commit, "BACKUP_NAME_LIMIT", 2)
    monkeypatch.setattr(SafeFileCommitEngine, "create_exclusive",
                        staticmethod(lambda *a, **k: False))
    with pytest.raises(OSError, match="备份序号"):
        SafeFileCommitEngine._create_unique_backup(target, b"original\n")


def test_create_exclusive_rolls_back_name_on_write_failure(tmp_path, monkeypatch):
    target = tmp_path / "name.md"

    def boom(handle, data):
        raise OSError("磁盘满")

    monkeypatch.setattr(file_commit, "_write_and_fsync", boom)
    with pytest.raises(OSError):
        SafeFileCommitEngine.create_exclusive(target, b"payload")
    assert not target.exists()


# ------------------------------------------------------- overwrite_atomically 全支路


def test_overwrite_returns_noop_for_identical_bytes(tmp_path):
    target = tmp_path / "doc.md"
    target.write_bytes(b"same\n")
    outcome = SafeFileCommitEngine.overwrite_atomically(target, b"same\n")
    assert outcome["status"] == "NOOP"
    assert outcome["written"] is False
    assert target.read_bytes() == b"same\n"
    assert list(tmp_path.glob("*.bak*")) == []


def test_overwrite_aborts_when_expected_hash_mismatch(tmp_path):
    target = tmp_path / "doc.md"
    target.write_bytes(b"original\n")
    outcome = SafeFileCommitEngine.overwrite_atomically(
        target, b"new\n", expected_sha256="0" * 64)
    assert outcome["status"] == "ABORTED_RACE"
    assert target.read_bytes() == b"original\n"


def test_overwrite_backup_failure_reports_error_without_touching(tmp_path):
    target = tmp_path / "doc.md"
    target.write_bytes(b"original\n")
    outcome = SafeFileCommitEngine.overwrite_atomically(
        target, b"new\n", fail_at="backup")
    assert outcome["status"] == "ERROR"
    assert outcome["written"] is False
    assert target.read_bytes() == b"original\n"
    assert list(tmp_path.glob("*.bak*")) == []


def test_overwrite_temp_write_failure_leaves_no_orphan(tmp_path):
    target = tmp_path / "doc.md"
    target.write_bytes(b"original\n")
    outcome = SafeFileCommitEngine.overwrite_atomically(
        target, b"new\n", fail_at="temp-write")
    assert outcome["status"] == "ERROR"
    assert target.read_bytes() == b"original\n"
    assert list(tmp_path.glob("*.tmp")) == []
    assert list(tmp_path.glob("*.bak*")) == [], "替换前失败不得留下孤儿备份"


def test_overwrite_reraises_when_target_changes_between_hash_and_replace(tmp_path):
    target = tmp_path / "doc.md"
    target.write_bytes(b"original\n")

    def race():
        target.write_bytes(b"someone-else\n")

    outcome = SafeFileCommitEngine.overwrite_atomically(
        target, b"new\n", after_backup=race)
    assert outcome["status"] == "ABORTED_RACE"
    assert target.read_bytes() == b"someone-else\n", "不覆盖他人在窗口内的写入"


def test_overwrite_rolls_back_when_reread_mismatch(tmp_path):
    target = tmp_path / "doc.md"
    target.write_bytes(b"original\n")
    outcome = SafeFileCommitEngine.overwrite_atomically(
        target, b"new\n", fail_at="verify")
    assert outcome["status"] == "ROLLED_BACK"
    assert target.read_bytes() == b"original\n"
    assert outcome["backup_path"]


def test_overwrite_rollback_failure_reports_error_and_keeps_backup(tmp_path, monkeypatch):
    target = tmp_path / "doc.md"
    target.write_bytes(b"original\n")
    real_write = Path.write_bytes
    state = {"restoring": False}
    real_read = Path.read_bytes

    def tracking_read(self):
        if self.name.startswith("doc.md.bak"):
            state["restoring"] = True
        return real_read(self)

    def failing_write(self, data):
        if state["restoring"]:
            raise OSError("回滚也失败")
        return real_write(self, data)

    monkeypatch.setattr(Path, "read_bytes", tracking_read)
    monkeypatch.setattr(Path, "write_bytes", failing_write)
    outcome = SafeFileCommitEngine.overwrite_atomically(
        target, b"new\n", fail_at="verify")
    assert outcome["status"] == "ERROR"
    assert "回滚失败" in outcome["reason"]
    assert Path(outcome["backup_path"]).is_file()


# ----------------------------------------------------------- 平台探针 / CLI 入口


def test_probe_no_clobber_reports_capabilities(tmp_path):
    report = SafeFileCommitEngine.probe_no_clobber(tmp_path)
    assert report["atomic_exclusive_create"] is True
    assert report["file_fsync"] is True
    assert report["atomic_link"] is True
    assert not list(tmp_path.glob(".lieflat-noclobber-probe*")), "探针必须自我清理"


def test_probe_directory_fsync_false_for_missing_dir(tmp_path):
    assert SafeFileCommitEngine._probe_directory_fsync(
        tmp_path / "missing") is False


def test_rendezvous_returns_zero_without_env(monkeypatch, tmp_path):
    monkeypatch.delenv(file_commit.BACKUP_RENDEZVOUS_ENV, raising=False)
    assert file_commit.rendezvous_before_backup(tmp_path / "doc.md") == 0


def test_rendezvous_counts_markers_with_participants(tmp_path, monkeypatch):
    monkeypatch.setenv(file_commit.BACKUP_RENDEZVOUS_ENV, str(tmp_path))
    monkeypatch.setenv(file_commit.BACKUP_RENDEZVOUS_PARTICIPANTS_ENV, "abc")
    seen = file_commit.rendezvous_before_backup(tmp_path / "doc.md")
    assert seen >= 1
    assert list(tmp_path.glob("pid-*"))


def test_main_cli_commits_and_exits_zero(tmp_path, monkeypatch, capsys):
    target = tmp_path / "doc.md"
    target.write_text("原文一句。\n", encoding="utf-8")
    candidate = tmp_path / "candidate.md"
    candidate.write_text("原文一句。\n追加一句。\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["file_commit.py", str(target),
                                      "--candidate-file", str(candidate)])
    with pytest.raises(SystemExit) as caught:
        file_commit.main()
    assert caught.value.code == 0
    assert target.read_text(encoding="utf-8") == "原文一句。\n追加一句。\n"


def test_main_cli_blocks_and_exits_nonzero(tmp_path, monkeypatch):
    target = tmp_path / "doc.md"
    target.write_text("第一段。\n", encoding="utf-8")
    candidate = tmp_path / "candidate.md"
    candidate.write_text("第一段。\n新增莫名其妙的一句话。\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["file_commit.py", str(target),
                                      "--candidate-file", str(candidate)])
    with pytest.raises(SystemExit) as caught:
        file_commit.main()
    assert caught.value.code == 1
    assert target.read_text(encoding="utf-8") == "第一段。\n"


def test_main_cli_usage_exits_three(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["file_commit.py", "only-target"])
    with pytest.raises(SystemExit) as caught:
        file_commit.main()
    assert caught.value.code == 3
