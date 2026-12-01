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
