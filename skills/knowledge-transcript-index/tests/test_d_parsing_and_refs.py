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
