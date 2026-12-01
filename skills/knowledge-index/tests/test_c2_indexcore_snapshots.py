# -*- coding: utf-8 -*-
"""C-2 行为快照测试：锁死 shared/indexcore 三模块在 knowledge-index 侧的确定性输出。"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import _logging  # noqa: E402
import chapter_patterns  # noqa: E402
import tags  # noqa: E402


def test_cn2ar_and_chapter_patterns_snapshot():
    assert chapter_patterns.cn2ar("十二") == 12
    assert chapter_patterns.cn2ar("一百零三") == 103
    assert chapter_patterns.cn2ar("42") == 42
    assert chapter_patterns.normalize_ch_name("第一章 起风了") == "第1章"
    assert chapter_patterns.normalize_ch_name("第十二节 边界条件") == "第12节"
    assert chapter_patterns.title_level("第一卷 序幕") == "volume"
    assert chapter_patterns.title_level("第一章 开始") == "chapter"

    sample_body = "第一卷 总纲\n引子\n第一章 开端\n正文一\n第二章 推进\n正文二\n"
    chapters = chapter_patterns.extract_chapters(sample_body)
    assert chapters == ["第一章 开端", "第二章 推进"]


def test_tags_vocab_parse_merge_format_snapshot():
    raw = "## 核心概念\n架构 | 缓存\n\n## 风险\n漂移 | 断链\n"
    parsed = tags.parse_builtin_vocab(raw)
    assert parsed == {"核心概念": ["架构", "缓存"], "风险": ["漂移", "断链"]}
    merged = tags.merge_vocab(parsed, {"核心概念": ["缓存", "索引"], "性能": ["延迟"]})
    assert merged["核心概念"] == ["缓存", "索引"]
    assert merged["风险"] == ["漂移", "断链"]
    assert merged["性能"] == ["延迟"]
    formatted = tags.format_vocab(merged)
    assert "缓存" in formatted and "延迟" in formatted


def test_logging_json_formatter_snapshot():
    fmt = _logging._JsonFormatter()
    rec = logging.LogRecord(
        name="indexcore.test", level=logging.INFO, pathname="x.py", lineno=1,
        msg="快照测试 %s", args=("ok",), exc_info=None,
    )
    payload = json.loads(fmt.format(rec))
    assert payload["level"] == "INFO"
    assert payload["logger"] == "indexcore.test"
    assert payload["message"] == "快照测试 ok"
