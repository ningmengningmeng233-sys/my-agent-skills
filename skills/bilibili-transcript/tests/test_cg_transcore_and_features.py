# -*- coding: utf-8 -*-
"""C-5 + G-1/G-2/G-4 回归测试：
- shared/transcore（quality.py / ocr.py / asr_engines.py）行为快照；
- B 站 v1 旧数据库迁移零丢行验证；
- G-1 中文 ASR 多引擎基准对比工具（CER + Markdown 报告）；
- G-2 单配置项切换 ASR 引擎（默认 faster-whisper，可选 sensevoice / qwen3-asr）；
- G-4 主文件可选时间戳跳转链接（单 P ?t=Ns、多 P ?p=N&t=Ns、默认关闭）。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import asr_engines  # noqa: E402
import benchmark_asr  # noqa: E402
import migrations  # noqa: E402
import ocr  # noqa: E402
import quality  # noqa: E402
from asr_types import AsrAttemptResult, AsrStrategy  # noqa: E402
from transcript_db import TranscriptDB, add_timestamp_links  # noqa: E402


# ------------------------------------------------------------ C-5 共享核快照
def test_transcore_quality_snapshot():
    strategy = AsrStrategy(model="small", device="cpu", compute_type="int8")
    attempt = AsrAttemptResult(
        attempt_no=1,
        audio_variant="original",
        strategy=strategy,
        transcript_text="今天我们来讲一下分布式缓存的一致性哈希原理。",
        segments=[{
            "start": 0.0, "end": 4.0,
            "text": "今天我们来讲一下分布式缓存的一致性哈希原理。",
            "avg_logprob": -0.25, "no_speech_prob": 0.05, "compression_ratio": 1.2,
        }],
        metrics={"language": "zh", "language_probability": 0.98},
    )
    report = quality.evaluate_quality(attempt, expected_language="zh")
    assert report.passed is True
    assert report.score >= 80.0


def test_transcore_ocr_classify_snapshot():
    kind = ocr.classify_text(
        "今天我们来聊一下语音识别的准确率",
        [[100, 900], [900, 900], [900, 960], [100, 960]],
        (1080, 1080),
        stable_frames=3,
        asr_similarity=0.9,
    )
    assert kind == "speech_subtitle"


# ------------------------------------------------------------ C-5 B站旧库迁移
def test_legacy_v1_bilibili_db_migrates_without_losing_rows(tmp_path):
    """构造真实的 B 站 v1 旧表（单 bvid 唯一约束、无 page 列、无版本表），验证无损升级。"""
    db_path = tmp_path / "legacy_bili.db"
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE transcripts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bvid TEXT UNIQUE NOT NULL,
            url TEXT,
            title TEXT,
            author TEXT,
            duration TEXT,
            upload_date TEXT,
            transcript_source TEXT,
            transcript_file TEXT,
            transcript_text TEXT,
            summary TEXT,
            status TEXT DEFAULT 'transcribed',
            created_at TEXT DEFAULT '2025-01-01 00:00:00',
            updated_at TEXT DEFAULT '2025-01-01 00:00:00'
        )
    """)
    conn.execute("""
        INSERT INTO transcripts (bvid, url, title, author, duration, upload_date,
            transcript_source, transcript_text, summary)
        VALUES ('BV1xx411c7mD', 'https://www.bilibili.com/video/BV1xx411c7mD',
                '旧库视频', '老作者', '05:00', '2025-01-01', 'cc',
                '[00:10] 老数据内容绝不能丢', '旧摘要')
    """)
    conn.commit()
    conn.close()

    with TranscriptDB(db_path=db_path) as db:
        rec = db.get_by_bvid("BV1xx411c7mD", page=1)
        assert rec is not None
        assert rec["title"] == "旧库视频"
        assert "老数据内容绝不能丢" in rec["transcript_text"]
        assert migrations.has_table(db.conn, "transcript_versions")
        raw_plan = migrations.plan_raw_versions(db.conn)
        assert len(raw_plan) == 1
        applied = migrations.apply_plan(db.conn, raw_plan, [])
        assert applied >= 1


# ------------------------------------------------------------ G-1 & G-2 多引擎与基准
def test_asr_engine_selection_default_and_switch(monkeypatch):
    monkeypatch.delenv("ASR_ENGINE", raising=False)
    assert asr_engines.normalize_engine_name() == "faster-whisper"

    monkeypatch.setenv("ASR_ENGINE", "sensevoice")
    assert asr_engines.normalize_engine_name() == "sensevoice"

    monkeypatch.setenv("ASR_ENGINE", "qwen3-asr")
    assert asr_engines.normalize_engine_name() == "qwen3-asr"

    assert len(asr_engines.list_asr_engines()) == 3
    with pytest.raises(ValueError, match="不支持的 ASR 引擎"):
        asr_engines.normalize_engine_name("unknown-engine")


def test_asr_backend_runner_injection_and_benchmark_cer(tmp_path):
    dummy_audio = tmp_path / "sample1.wav"
    dummy_audio.write_bytes(b"RIFF\x24\x00\x00\x00WAVE")

    outputs = {
        "faster-whisper": [{"start": 0.0, "end": 2.0, "text": "今天测试 Python 和中文混排效果"}],
        "sensevoice": [{"start": 0.0, "end": 2.0, "text": "今天测试 Python 和中文混排效过"}],
        "qwen3-asr": [{"start": 0.0, "end": 2.0, "text": "今天测试 Python 和中文混排效果"}],
    }

    def factory(name: str):
        return asr_engines.get_asr_backend(
            name, runner=lambda p, **kw: {"segments": outputs[name], "language": "zh"}
        )

    samples = [{
        "id": "sample1.wav",
        "audio_path": dummy_audio,
        "reference": "今天测试 Python 和中文混排效果",
        "duration_seconds": 2.0,
        "tag": "中英混杂",
    }]
    report = benchmark_asr.run_benchmark(
        samples, ["faster-whisper", "sensevoice", "qwen3-asr"], backend_factory=factory
    )
    by_eng = {e["engine"]: e for e in report["engines"]}
    assert by_eng["faster-whisper"]["avg_cer"] == 0.0
    assert by_eng["qwen3-asr"]["avg_cer"] == 0.0
    assert by_eng["sensevoice"]["avg_cer"] > 0.0

    md = benchmark_asr.render_markdown(report)
    assert "faster-whisper" in md and "sensevoice" in md and "qwen3-asr" in md


# ------------------------------------------------------------ G-4 时间戳跳转链接
def test_bilibili_timestamp_links_single_multi_page_and_idempotent(tmp_path):
    raw = "[00:05] 开场介绍\n[01:25] 核心观点\n[01:02:03] 尾声总结\n"
    linked_p1 = add_timestamp_links(raw, "BV1ab411c7mD", page=1)
    assert "[00:05](https://www.bilibili.com/video/BV1ab411c7mD?t=5)" in linked_p1
    assert "[01:25](https://www.bilibili.com/video/BV1ab411c7mD?t=85)" in linked_p1
    assert "[01:02:03](https://www.bilibili.com/video/BV1ab411c7mD?t=3723)" in linked_p1
    # 幂等：重复调用不嵌套包裹
    assert add_timestamp_links(linked_p1, "BV1ab411c7mD", page=1) == linked_p1

    linked_p2 = add_timestamp_links("[02:10] 第二P内容", "BV1ab411c7mD", page=2)
    assert "[02:10](https://www.bilibili.com/video/BV1ab411c7mD?p=2&t=130)" in linked_p2

    db_path = tmp_path / "bili.db"
    out_dir = tmp_path / "out"
    with TranscriptDB(db_path=db_path) as db:
        db.insert(
            bvid="BV1ab411c7mD", page=2,
            url="https://www.bilibili.com/video/BV1ab411c7mD?p=2",
            title="分P测试", author="测试号", duration="03:00",
            upload_date="2026-12-01", transcript_source="cc",
            transcript_text="[00:42] 关键演示",
        )
        # 默认关闭：保持原样
        p_off = Path(db.render_txt("BV1ab411c7mD", page=2, output_dir=out_dir))
        assert "[00:42] 关键演示" in p_off.read_text(encoding="utf-8")
        assert "?p=2&t=42" not in p_off.read_text(encoding="utf-8")

        # 显式开启：生成秒级跳转链接
        p_on = Path(db.render_txt("BV1ab411c7mD", page=2, output_dir=out_dir, timestamp_links=True))
        assert "[00:42](https://www.bilibili.com/video/BV1ab411c7mD?p=2&t=42)" in p_on.read_text(encoding="utf-8")
