# -*- coding: utf-8 -*-
"""D 线补测：knowledge-transcript-index 的解析、锚点定位与行号引用判定。

真实调用 common / 切条目 / _检查行号引用 的实现：BV 提取、SRC_DIR 未配置时
Fail-Closed、术语过滤、台账原子读写与摘要稳定性；无 demjson3 时的尾逗号/脏
引号容错、行号区间校验、锚点与 n-gram 回溯定位；校对版段落与源文件行数判定。
全部使用 tmp_path；opencc 为可选依赖，缺失时只把转换器替换成恒等函数，归一化
逻辑仍走真实代码。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import common
import 切条目 as segmenter

_spec = importlib.util.spec_from_file_location(
    "check_line_refs", SCRIPTS / "_检查行号引用.py")
check_refs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_refs)

_GLOBAL_NAMES = ("SRC_DIR", "IDX_DIR", "PROOF_DIR", "VEC_DIR", "MANIFEST",
                 "VEC_META", "STATE_DIR", "TERM_TABLE", "TAG_TABLE")


@pytest.fixture
def isolated_src(tmp_path):
    saved = {name: getattr(common, name) for name in _GLOBAL_NAMES}
    common.redirect_src(tmp_path)
    try:
        yield tmp_path
    finally:
        for name, value in saved.items():
            setattr(common, name, value)


@pytest.fixture
def identity_opencc(monkeypatch):
    monkeypatch.setattr(segmenter, "opencc_convert", lambda text: text)
    monkeypatch.setattr(segmenter, "_term_pairs", [])
    return monkeypatch


# ------------------------------------------------------------------ common.py

def test_bv_from_name_handles_formats():
    assert common.bv_from_name("教程_作者_BV1ab411c7mD.txt") == "BV1ab411c7mD"
    assert common.bv_from_name("BV1aaaaaaaa_BV1bbbbbbbb.txt") == "BV1aaaaaaaa"
    assert common.bv_from_name("BV1234.txt") is None
    assert common.bv_from_name("普通文档.txt") is None


def test_require_src_dir_fails_closed_when_unconfigured():
    saved = common.SRC_DIR
    common.SRC_DIR = common._UnconfiguredPath("转录索引未配置 SRC_DIR")
    try:
        with pytest.raises(RuntimeError, match="未配置 SRC_DIR"):
            common.require_src_dir()
    finally:
        common.SRC_DIR = saved


def test_require_src_dir_rejects_missing_directory(tmp_path):
    saved = common.SRC_DIR
    common.SRC_DIR = tmp_path / "不存在的源目录"
    try:
        with pytest.raises(RuntimeError, match="源目录不存在"):
            common.require_src_dir()
    finally:
        common.SRC_DIR = saved


def test_is_acceptable_term_boundaries():
    assert common.is_acceptable_term("Laura", "LoRA")[0] is True
    assert common.is_acceptable_term("洛拉", "LoRA")[0] is True
    assert common.is_acceptable_term("1万部", "1万步")[0] is True
    assert common.is_acceptable_term("cloud", "Cloud")[0] is False
    assert common.is_acceptable_term("乱码", "正确")[0] is False
    assert common.is_acceptable_term("abc", "ABC")[0] is False
    assert common.is_acceptable_term("bad", "good")[0] is False


def test_load_save_manifest_roundtrip_is_atomic(isolated_src):
    assert common.load_manifest() == {"version": 1, "files": {}, "bv_map": {}}
    manifest = {"version": 1, "files": {"h1": {"rel": "a.txt"}},
                "bv_map": {"BV1ab411c7mD": ["h1"]}}
    common.save_manifest(manifest)
    assert common.load_manifest() == manifest
    assert common.MANIFEST == isolated_src / "索引库" / "manifest.json"
    assert list((isolated_src / "索引库").glob("*.tmp")) == []


def test_atomic_write_text_replaces_existing(tmp_path):
    path = tmp_path / "out" / "x.txt"
    path.parent.mkdir()
    path.write_text("旧内容", encoding="utf-8")
    common._atomic_write_text(path, "新内容")
    assert path.read_text(encoding="utf-8") == "新内容"
    assert list(path.parent.glob("*.tmp")) == []


def test_file_hash_is_stable_and_content_sensitive(tmp_path):
    first = tmp_path / "a.txt"
    second = tmp_path / "b.txt"
    third = tmp_path / "c.txt"
    first.write_text("同一份内容", encoding="utf-8")
    second.write_text("同一份内容", encoding="utf-8")
    third.write_text("另一份内容", encoding="utf-8")
    assert common.file_hash(first) == common.file_hash(second)
    assert common.file_hash(first) != common.file_hash(third)
    assert common.file_hash(first) == hashlib.sha256(
        first.read_bytes()).hexdigest()


# ------------------------------------------------------------------ 切条目.py

def test_strip_trailing_commas_keeps_string_literals():
    raw = '{"a": "x,]y", "b": [1,2,],}'
    fixed = segmenter._strip_trailing_commas(raw)
    parsed = json.loads(fixed)
    assert parsed == {"a": "x,]y", "b": [1, 2]}


def test_extract_json_handles_fenced_and_dirty_output():
    fenced = '```json\n{"items": [1,2,], "term_fixes": []}\n```'
    assert segmenter.extract_json(fenced) == {"items": [1, 2], "term_fixes": []}
    prose = '前置说明\n{"items": [], "term_fixes": []}\n尾注'
    assert segmenter.extract_json(prose) == {"items": [], "term_fixes": []}


def test_extract_json_without_demjson3_reports_missing_dependency(monkeypatch):
    monkeypatch.setitem(sys.modules, "demjson3", None)
    with pytest.raises(ValueError, match="demjson3"):
        segmenter.extract_json('{"items": [1 2]}')


def test_extract_json_requires_object():
    with pytest.raises(ValueError, match="无 JSON 对象"):
        segmenter.extract_json("这里没有花括号")


def test_check_lines_filters_invalid_ranges():
    assert segmenter.check_lines(
        [[1, 3], [0, 5], [2, 9], [5, 4], ["a", 4], [3, 3]], 7) == [[1, 3], [3, 3]]


def test_to_ranges_merges_nearby_and_splits_distant():
    assert segmenter.to_ranges([1, 200], 0, 500) == [[1, 4], [197, 203]]
    assert segmenter.to_ranges([1, 2], 0, 500) == [[1, 5]]
    assert segmenter.to_ranges([], 0, 10) == []


def test_to_ranges_clamps_to_body_start_and_total():
    assert segmenter.to_ranges([11], 10, 12) == [[11, 12]]


def test_norm_anchor_strips_whitespace_and_applies_terms(identity_opencc):
    identity_opencc.setattr(segmenter, "_term_pairs", [("劳拉", "LoRA")])
    assert segmenter.norm_anchor("  劳拉 模型 ") == "LoRA模型"
    assert segmenter.norm_anchor(None) == ""


def test_locate_anchors_finds_first_matching_line(identity_opencc):
    lines = ["安装 ComfyUI 流程说明", "第二行内容", "第三行内容",
             "第四行内容", "第五行内容", "第六行内容"]
    normed = segmenter.build_normed_lines(lines)
    ranges = segmenter.locate_anchors(
        ["安装 ComfyUI", "内容", "不存在的短语"], normed, 0, len(lines))
    assert ranges == [[1, 4]]


def test_locate_by_ngram_requires_three_hit_lines(identity_opencc):
    excerpt = "甲乙丙丁戊己庚辛壬癸子丑"
    lines = ["甲乙丙丁开头", "戊己庚辛中段", "壬癸子丑结尾", "无关一行", "无关二行"]
    normed = segmenter.build_normed_lines(lines)
    assert segmenter.locate_by_ngram(excerpt, normed, 0, len(lines)) == [[1, 5]]
    only_two = ["甲乙丙丁开头", "戊己庚辛中段", "无关一行"]
    normed_two = segmenter.build_normed_lines(only_two)
    assert segmenter.locate_by_ngram(excerpt, normed_two, 0, len(only_two)) == []


def test_locate_by_ngram_skips_short_excerpt(identity_opencc):
    normed = segmenter.build_normed_lines(["一些正文内容"])
    assert segmenter.locate_by_ngram("太短", normed, 0, 5) == []


# -------------------------------------------------------- _检查行号引用.py

def test_proof_ranges_parses_paragraph_headers(tmp_path):
    proof = tmp_path / "p_校对版.txt"
    proof.write_text(
        "> 第1段 [原 第10-20行]\n正文\n> 第2段 [原 第30-40行]\n正文\n",
        encoding="utf-8")
    assert check_refs.proof_ranges(proof) == [(10, 20), (30, 40)]
    assert check_refs.proof_ranges(tmp_path / "missing.txt") == []


def test_total_lines_of_normalizes_and_handles_empty(tmp_path):
    (tmp_path / "a.txt").write_bytes(b"line1\r\nline2\rline3")
    assert check_refs.total_lines_of("a.txt", tmp_path) == 3
    (tmp_path / "empty.txt").write_bytes(b"")
    assert check_refs.total_lines_of("empty.txt", tmp_path) == 0
    assert check_refs.total_lines_of("missing.txt", tmp_path) is None


# ------------------------------------------------------- common 台账/术语/扫描


def test_assign_artifact_keys_prefers_manifest_then_stem_then_hash():
    scans = [
        {"rel": "a/一.txt", "hash": "h1"},
        {"rel": "a/二.txt", "hash": "h2"},
        {"rel": "a/三.txt", "hash": "h3"},
    ]
    manifest = {"files": {
        "h1": {"artifact_key": "旧键"},
        "h2": {"rel": "a/旧二.txt"},
    }}
    out = common.assign_artifact_keys(scans, manifest)
    assert out[0]["artifact_key"] == "旧键"
    assert out[1]["artifact_key"] == "旧二"
    assert out[2]["artifact_key"].startswith("三--")


def test_is_acceptable_term_rejection_reasons():
    assert common.is_acceptable_term("cloud", "Cloud") == (False, "通用词黑名单")
    assert common.is_acceptable_term("洛拉", "LoRA") == (True, "")
    assert common.is_acceptable_term("乱码汉字", "正确汉字") == (False, "含中文且非白名单")
    assert common.is_acceptable_term("laur", "laur") == (False, "纯英文大小写变体")
    assert common.is_acceptable_term("ted", "TensorRT")[0] is False
    assert common.is_acceptable_term("Laura", "LoRA") == (True, "")


def test_require_src_dir_returns_configured_directory(isolated_src):
    assert common.require_src_dir() == isolated_src.resolve()


def test_redirect_src_respects_env_overrides(monkeypatch, isolated_src, tmp_path):
    term_marker = tmp_path / "自定义术语表.md"
    tag_marker = tmp_path / "自定义标签表.md"
    monkeypatch.setenv("TERM_TABLE", str(term_marker))
    monkeypatch.setenv("TAG_TABLE", str(tag_marker))
    common.TERM_TABLE = term_marker
    common.TAG_TABLE = tag_marker
    common.redirect_src(tmp_path)
    assert common.TERM_TABLE == term_marker, "环境变量指定时不得被重定向覆盖"
    assert common.TAG_TABLE == tag_marker

    monkeypatch.delenv("TERM_TABLE")
    monkeypatch.delenv("TAG_TABLE")
    common.redirect_src(tmp_path)
    assert common.TERM_TABLE == tmp_path / "索引配置" / "术语表.md"
    assert common.TAG_TABLE == tmp_path / "索引配置" / "标签词表.md"


def test_atomic_write_text_creates_parents(tmp_path):
    target = tmp_path / "deep" / "nested" / "x.txt"
    common._atomic_write_text(target, "内容")
    assert target.read_text(encoding="utf-8") == "内容"


def test_refresh_moved_updates_idx_and_vector_entries(isolated_src):
    common.ensure_dirs()
    key = "视频--abc123def456"
    idx = common.IDX_DIR / f"{key}-idx.md"
    idx.write_text("旧内容\n", encoding="utf-8")
    vec = common.VEC_DIR / "entries.json"
    vec.write_text(json.dumps([{"artifact_key": key, "file": "旧.txt"}]), encoding="utf-8")

    manifest = {"files": {}}
    moved = [{"hash": "h1", "rel": "新/视频.txt", "name": "视频.txt",
              "bv": "BV1xx411c7mD", "artifact_key": key}]
    assert common.refresh_moved(moved, manifest) == 1
    text = idx.read_text(encoding="utf-8")
    assert "源文件: 新/视频.txt" in text and f"产物键: {key}" in text
    entries = json.loads(vec.read_text(encoding="utf-8"))
    assert entries[0]["file"] == "新/视频.txt"
    assert manifest["files"]["h1"]["artifact_key"] == key


def test_refresh_moved_skips_missing_index(isolated_src):
    common.ensure_dirs()
    manifest = {"files": {}}
    moved = [{"hash": "h2", "rel": "无索引.txt", "name": "无索引.txt",
              "artifact_key": "不存在--xxxx"}]
    assert common.refresh_moved(moved, manifest) == 0


def test_remove_artifacts_is_idempotent(isolated_src):
    common.ensure_dirs()
    key = "要删除--zzz999"
    idx, proof = common.artifact_paths(key)
    idx.write_text("x", encoding="utf-8")
    proof.write_text("y", encoding="utf-8")
    common.remove_artifacts(key)
    assert not idx.exists() and not proof.exists()
    common.remove_artifacts("")
    common.remove_artifacts(key)


def test_scan_skips_disabled_when_not_strict(isolated_src, monkeypatch):
    monkeypatch.setattr(common, "STRICT_BILIBILI", False)
    assert common.scan_skips() == []


def test_retire_replaced_versions_removes_superseded(isolated_src):
    common.ensure_dirs()
    old_key = "旧版--oldhash00000"
    common.artifact_paths(old_key)[0].write_text("old", encoding="utf-8")
    manifest = {
        "files": {
            "oldhash": {"rel": "视频.txt", "artifact_key": old_key, "ok": True},
            "newhash": {"rel": "视频.txt", "ok": True},
        },
        "bv_map": {"BV1xx411c7mD": ["oldhash", "newhash"]},
    }
    scans = [{"rel": "视频.txt", "hash": "newhash"}]
    retired = common.retire_replaced_versions(manifest, scans)
    assert [d for d, _ in retired] == ["oldhash"]
    assert "oldhash" not in manifest["files"]
    assert manifest["bv_map"]["BV1xx411c7mD"] == ["newhash"]
    assert not common.artifact_paths(old_key)[0].exists()


def test_classify_new_categories(isolated_src):
    manifest = {"files": {
        "same": {"rel": "已索引.txt", "ok": True},
        "moved": {"rel": "旧路径.txt"},
        "failed": {"rel": "失败.txt", "ok": False},
        "dup": {"rel": "重复.txt", "ok": True},
    }}
    scans = [
        {"rel": "已索引.txt", "hash": "same", "name": "已索引.txt", "bv": "BV1aaaaaaaa"},
        {"rel": "新路径.txt", "hash": "moved", "name": "新路径.txt", "bv": "BV1bbbbbbbb"},
        {"rel": "失败.txt", "hash": "failed", "name": "失败.txt", "bv": "BV1cccccccc"},
        {"rel": "全新.txt", "hash": "fresh", "name": "全新.txt", "bv": "BV1dddddddd"},
        {"rel": "重复.txt", "hash": "dup", "name": "重复.txt", "bv": "BV1eeeeeeee"},
    ]
    cls, _ = common.classify_new(manifest, scans)
    assert [s["rel"] for s in cls["skip"]] == ["已索引.txt", "重复.txt"]
    assert [s["rel"] for s in cls["moved"]] == ["新路径.txt"]
    assert [s["rel"] for s in cls["changed"]] == ["失败.txt"]
    assert [s["rel"] for s in cls["new"]] == ["全新.txt"]


def test_classify_new_detects_duplicate_hash_and_bv(isolated_src):
    manifest = {"files": {}}
    scans = [
        {"rel": "a.txt", "hash": "dup", "name": "a.txt", "bv": "BV1aaaaaaaa"},
        {"rel": "b.txt", "hash": "dup", "name": "b.txt", "bv": "BV1aaaaaaaa"},
        {"rel": "c1.txt", "hash": "c1", "name": "c1.txt", "bv": "BV1bbbbbbbb"},
        {"rel": "c2.txt", "hash": "c2", "name": "c2.txt", "bv": "BV1bbbbbbbb"},
    ]
    cls, _ = common.classify_new(manifest, scans)
    assert [s["rel"] for s in cls["dup_hash"]] == ["b.txt"]
    assert cls["dup_bv"] == [("BV1bbbbbbbb", ["c1.txt", "c2.txt"])]


# --------------------------------------------------------- 切条目 表/分块/校验


def test_load_table_filters_comments(tmp_path):
    table = tmp_path / "词表.md"
    table.write_text("# 注释\n> 引用\n## 小标题\n条目一\n\n条目二\n", encoding="utf-8")
    assert segmenter.load_table(table) == "条目一\n条目二"
    assert segmenter.load_table(tmp_path / "missing.md", "默认") == "默认"
    empty = tmp_path / "empty.md"
    empty.write_text("# 只有注释\n", encoding="utf-8")
    assert segmenter.load_table(empty, "默认") == "默认"


def test_split_body_chunks_by_size():
    body = "\n".join(["1234567890"] * 10)
    chunks = segmenter.split_body(body, max_chars=25)
    assert [idx for idx, _ in chunks] == list(range(1, len(chunks) + 1))
    assert "\n".join(text for _, text in chunks) == body


def test_fix_json_quotes_escapes_inner_quotes():
    raw = '{"name": "标题"副标题"结束"}'
    fixed = segmenter.fix_json_quotes(raw)
    assert json.loads(fixed) == {"name": '标题"副标题"结束'}


def test_check_excerpt_reports_drift_and_blank():
    ok, _ = segmenter.check_excerpt("", [[1, 2]], [(1, 3, "文本")])
    assert ok is False
    ok, why = segmenter.check_excerpt("hello", [[9, 10]], [(1, 3, "文本")])
    assert ok is False and "未覆盖" in why
    ok, _ = segmenter.check_excerpt("ComfyUI", [[1, 3]], [(1, 3, "安装 ComfyUI 流程")])
    assert ok is True


def test_check_excerpt_falls_back_to_chinese_fragments():
    ok, _ = segmenter.check_excerpt("组件齐全安装流程", [[1, 3]],
                                    [(1, 3, "组件齐全且安装流程无异常")])
    assert ok is True


def test_parse_meta_extracts_header_fields():
    lines = ["视频标题：安装教程", "作者：某某", "发布时间：2026-01-02",
             "BV1ab411c7mD", "第二部分"]
    meta = segmenter.parse_meta(lines)
    assert meta["标题"] == "安装教程"
    assert meta["作者"] == "某某"
    assert meta["发布时间"] == "2026-01-02"
    assert meta["BV号"] == "BV1ab411c7mD"


def test_fix_summary_placeholder_requires_source_write(tmp_path, monkeypatch):
    src = tmp_path / "转录.txt"
    src.write_text("第二部分\nAI待处理\n", encoding="utf-8")
    monkeypatch.setattr(segmenter, "ALLOW_SOURCE_WRITE", False)
    monkeypatch.setattr(segmenter, "chat", lambda *a, **k: "补全后的摘要")
    with pytest.raises(RuntimeError, match="ALLOW_SOURCE_WRITE"):
        segmenter.fix_summary_placeholder(src, src.read_text(encoding="utf-8").splitlines())


def test_fix_summary_placeholder_writes_back_when_allowed(tmp_path, monkeypatch):
    src = tmp_path / "转录.txt"
    src.write_text("第二部分\nAI待处理\n正常行\n", encoding="utf-8")
    monkeypatch.setattr(segmenter, "ALLOW_SOURCE_WRITE", True)
    monkeypatch.setattr(segmenter, "chat", lambda *a, **k: "结构化摘要\n多行")
    lines = src.read_text(encoding="utf-8").splitlines()
    assert segmenter.fix_summary_placeholder(src, lines) == 1
    written = src.read_text(encoding="utf-8").splitlines()
    assert written[1] == "结构化摘要 多行"
    assert written[0] == "第二部分" and written[2] == "正常行"


# ----------------------------------------------------- _检查行号引用 main 全流程


def _build_index_world(root):
    src = root / "vault"
    (src / "索引库").mkdir(parents=True)
    (src / "校对版").mkdir()
    (src / "源.txt").write_text("第一行\n第二行\n第三行\n第四行\n第五行\n第六行\n",
                              encoding="utf-8")
    key = "源--abcdef123456"
    (src / "索引库" / f"{key}-idx.md").write_text(
        "---\n源文件: 源.txt\n产物键: " + key + "\n---\n"
        "## 条目 1\n- 行号 原 第1-3行\n## 条目 2\n- 行号 原 第99-120行\n",
        encoding="utf-8")
    (src / "校对版" / f"{key}_校对版.txt").write_text(
        "> 第1段 [原 第1-3行]\n正文一\n> 第2段 [原 第4-6行]\n正文二\n",
        encoding="utf-8")
    (src / "索引库" / "坏文件-idx.md").write_text("没有源文件字段\n", encoding="utf-8")
    return src


def test_check_refs_main_reports_bounds_and_uncovered(tmp_path, monkeypatch, capsys):
    src = _build_index_world(tmp_path)
    monkeypatch.setattr(check_refs, "resolve_src",
                        lambda args: (src / "索引库", src / "校对版", src, False))
    monkeypatch.setattr(common, "scan_sources", lambda: [])
    monkeypatch.setattr(common, "load_manifest",
                        lambda: {"files": {}, "bv_map": {}})
    monkeypatch.setattr(sys, "argv", ["_检查行号引用.py"])
    check_refs.main()
    out = capsys.readouterr().out
    assert "严格越界（必然错误）: 1 处" in out
    assert "区间未覆盖校对版段落（疑似）" in out
    assert "异常文件清单" in out
    assert "坏文件-idx.md" in out


def test_check_refs_main_snapshot_mode(tmp_path, monkeypatch, capsys):
    src = _build_index_world(tmp_path)
    (src / "源.txt").unlink()
    monkeypatch.setattr(common, "redirect_src", lambda p: None)
    monkeypatch.setattr(check_refs, "resolve_src",
                        lambda args: (src / "索引库", src / "校对版", src, True))
    monkeypatch.setattr(common, "load_manifest",
                        lambda: {"files": {"h": {"name": "源.txt"}}, "bv_map": {}})
    monkeypatch.setattr(sys, "argv", ["_检查行号引用.py"])
    check_refs.main()
    out = capsys.readouterr().out
    assert "快照模式" in out
    assert "行号体检跳过" in out


def test_check_refs_json_mode_reports_metrics(tmp_path, monkeypatch, capsys):
    src = _build_index_world(tmp_path)
    monkeypatch.setattr(check_refs, "resolve_src",
                        lambda args: (src / "索引库", src / "校对版", src, False))
    monkeypatch.setattr(common, "scan_sources", lambda: [])
    monkeypatch.setattr(common, "load_manifest",
                        lambda: {"files": {}, "bv_map": {"BV1aaaaaaaa": ["a", "a"]}})
    monkeypatch.setattr(sys, "argv", ["_检查行号引用.py", "--json"])
    check_refs.main()
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["snapshot"] is False
    assert payload["total_refs"] == 2
    assert payload["out_of_bounds"] == 1
    assert payload["bv_map_duplicate_count"] == 1
    assert payload["bad_files"]


_SOURCE_TEXT = (
    "视频标题：安装教程\n作者：某某\n第二部分\n"
    "安装 ComfyUI 的过程很简单\n第二步 继续配置节点\n第三步 完成\n")
_ANCHOR_REPLY = json.dumps({
    "items": [{"name": "怎么安装 ComfyUI", "summary": "说明安装流程",
               "excerpt": "安装 ComfyUI 的过程很简单", "tag": "安装",
               "anchors": ["安装 ComfyUI"]}],
    "term_fixes": ["Laura → LoRA", "cloud → Cloud"],
})


def _seed_source(root, rel="视频_作者_BV1ab411c7mD.txt"):
    common.ensure_dirs()
    src = root / rel
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text(_SOURCE_TEXT, encoding="utf-8")
    digest = common.file_hash(src)
    key = common.artifact_key(rel, digest)
    (common.PROOF_DIR / f"{key}_校对版.txt").write_text(
        "> 第1段 [原 第3-5行]\n安装 ComfyUI 的过程很简单\n", encoding="utf-8")
    scan = {"rel": rel, "abs": src, "hash": digest, "bv": "BV1ab411c7mD",
            "artifact_key": key}
    return scan, key


def test_process_one_writes_index_and_filters_terms(isolated_src, identity_opencc,
                                                   monkeypatch):
    scan, key = _seed_source(isolated_src)
    monkeypatch.setattr(segmenter, "chat", lambda *a, **k: _ANCHOR_REPLY)

    item_count, warning_count, new_terms = segmenter.process_one(
        scan, "标签词表", "纠错表")
    assert item_count == 1
    assert warning_count == 0
    assert new_terms == ["Laura → LoRA"], "通用英文词必须被 is_acceptable_term 挡掉"

    idx_path, _ = common.artifact_paths(key)
    text = idx_path.read_text(encoding="utf-8")
    assert "源文件: 视频_作者_BV1ab411c7mD.txt" in text
    assert f"产物键: {key}" in text
    assert "## 条目 1：怎么安装 ComfyUI" in text
    assert "原 第4-6行" in text


def test_process_one_zero_items_falls_back_to_checklist(isolated_src, identity_opencc,
                                                      monkeypatch):
    scan, key = _seed_source(isolated_src)
    monkeypatch.setattr(segmenter, "chat", lambda *a, **k: '{"items": [], "term_fixes": []}')

    item_count, warning_count, new_terms = segmenter.process_one(
        scan, "标签词表", "纠错表")
    assert item_count == 1 and new_terms == []
    assert warning_count >= 1, "兜底必须记一条告警"
    idx_path, _ = common.artifact_paths(key)
    text = idx_path.read_text(encoding="utf-8")
    assert "速查清单" in text
    assert "原 第4-6行" in text


def test_main_dry_run_previews_without_llm(isolated_src, monkeypatch, capsys):
    _seed_source(isolated_src)
    monkeypatch.setattr(sys, "argv", ["切条目.py", "--dry-run"])
    segmenter.main()
    out = capsys.readouterr().out
    assert "预览：新增 1" in out
    assert "new: 视频_作者_BV1ab411c7mD.txt" in out


def test_main_registers_manifest_and_writes_index(isolated_src, identity_opencc,
                                                 monkeypatch):
    scan, key = _seed_source(isolated_src)
    monkeypatch.setattr(segmenter, "chat", lambda *a, **k: _ANCHOR_REPLY)
    monkeypatch.setattr(sys, "argv", ["切条目.py"])

    segmenter.main()

    manifest = json.loads(common.MANIFEST.read_text(encoding="utf-8"))
    rec = manifest["files"][scan["hash"]]
    assert rec["rel"] == scan["rel"]
    assert rec["artifact_key"] == key
    assert rec["items"] == 1 and rec["ok"] is True
    assert manifest["bv_map"]["BV1ab411c7mD"] == [scan["hash"]]
    assert (common.IDX_DIR / f"{key}-idx.md").exists()


def test_main_force_mode_reprocesses_existing(isolated_src, identity_opencc,
                                            monkeypatch, capsys):
    _seed_source(isolated_src)
    monkeypatch.setattr(segmenter, "chat", lambda *a, **k: _ANCHOR_REPLY)
    monkeypatch.setattr(sys, "argv", ["切条目.py", "--force"])
    segmenter.main()
    out = capsys.readouterr().out
    assert "强制重跑 1 个文件" in out
    assert "切条目完成：成功 1" in out


def test_main_records_failure_and_exits_two(isolated_src, monkeypatch):
    scan, _ = _seed_source(isolated_src)

    def boom(*a, **k):
        raise RuntimeError("模拟 LLM 故障")

    monkeypatch.setattr(segmenter, "chat", boom)
    monkeypatch.setattr(sys, "argv", ["切条目.py"])
    with pytest.raises(SystemExit) as caught:
        segmenter.main()
    assert caught.value.code == 2


def test_resolve_src_and_has_source_txt(tmp_path, isolated_src):
    src = _build_index_world(tmp_path)
    assert check_refs._has_source_txt(src) is True
    idx, proof, base, snapshot = check_refs.resolve_src(["--src", str(src)])
    assert snapshot is False
    assert base == src.resolve()
    assert idx == src.resolve() / "索引库"
    assert proof == src.resolve() / "校对版"
    empty = tmp_path / "empty"
    (empty / "索引库").mkdir(parents=True)
    _, _, _, snapshot = check_refs.resolve_src(["--src", str(empty)])
    assert snapshot is True
    no_arg = check_refs.resolve_src(["--src"])
    assert no_arg[3] is False
    assert no_arg[0] == check_refs.IDX_DIR, "无目录参数时回落模块级产物目录"
