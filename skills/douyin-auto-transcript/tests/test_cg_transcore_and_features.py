# -*- coding: utf-8 -*-
"""C-5 + G-2/G-3 回归测试：
- shared/transcore（quality.py / ocr.py / asr_engines.py）在抖音侧行为快照；
- 抖音 v1 旧数据库迁移至 v2 零丢行验证；
- G-2 单配置项切换 ASR 引擎（ASR_ENGINE=sensevoice / qwen3-asr，默认 faster-whisper）；
- G-3 抖音采集层可插拔：签名失效时自动给出切 f2 提示，并在 f2 可用时无缝切换成功。
"""
from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

from scripts import asr, asr_engines, ingest_runner, migrations, ocr, quality
from scripts.asr import AsrAttemptResult, AsrStrategy


def test_transcore_quality_and_ocr_snapshots_match_bilibili():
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

    kind = ocr.classify_text(
        "今天我们来聊一下语音识别的准确率",
        [[100, 900], [900, 900], [900, 960], [100, 960]],
        (1080, 1080),
        stable_frames=3,
        asr_similarity=0.9,
    )
    assert kind == "speech_subtitle"


def test_legacy_v1_douyin_db_migrates_to_v2_without_data_loss(tmp_path):
    """构造真实抖音 v1 旧表 SQLite 副本，验证 migrate_to_v2 完整迁移且不丢记录。"""
    db_path = tmp_path / "legacy_dy.db"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE transcripts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            aweme_id TEXT UNIQUE NOT NULL,
            original_input TEXT DEFAULT '',
            canonical_url TEXT DEFAULT '',
            title TEXT DEFAULT '',
            author TEXT DEFAULT '',
            duration_seconds REAL DEFAULT 0,
            publish_date TEXT DEFAULT '',
            transcript_text TEXT DEFAULT '',
            summary TEXT DEFAULT '',
            summary_status TEXT DEFAULT 'summarized',
            whisper_model TEXT DEFAULT 'small',
            language TEXT DEFAULT 'zh',
            transcript_source TEXT DEFAULT 'whisper',
            segments_json TEXT DEFAULT '[]',
            transcript_file TEXT DEFAULT '',
            status TEXT DEFAULT 'summarized',
            error_code TEXT DEFAULT '',
            error_message TEXT DEFAULT '',
            created_at TEXT DEFAULT '2025-02-01 10:00:00',
            updated_at TEXT DEFAULT '2025-02-01 10:05:00'
        )
    """)
    conn.execute("""
        INSERT INTO transcripts (aweme_id, original_input, canonical_url, title, author,
            duration_seconds, publish_date, transcript_text, summary, status)
        VALUES ('7300000000000000001', 'https://v.douyin.com/abc/',
                'https://www.douyin.com/video/7300000000000000001',
                '旧库抖音作品', '老博主', 45.0, '2025-02-01',
                '[00:02] 旧版抖音逐字稿不可丢失', '旧版三段摘要', 'summarized')
    """)
    conn.commit()

    rep = migrations.migrate_to_v2(conn)
    assert rep.migrated == 1
    assert rep.skipped == 0
    row = conn.execute("SELECT title, author FROM videos WHERE aweme_id='7300000000000000001'").fetchone()
    assert row is not None and row["title"] == "旧库抖音作品"
    ver = conn.execute("SELECT raw_text, summary FROM transcript_versions WHERE aweme_id='7300000000000000001'").fetchone()
    assert ver is not None and "旧版抖音逐字稿不可丢失" in ver["raw_text"]
    conn.close()


def test_douyin_asr_switches_optional_engine_via_single_config(tmp_path, monkeypatch):
    audio = tmp_path / "clip.wav"
    audio.write_bytes(b"RIFF\x24\x00\x00\x00WAVE")
    monkeypatch.setenv("ASR_ENGINE", "sensevoice")

    text, segs, profile, lang = asr.transcribe(
        audio, 10.0, "中文口播测试",
        backend_runner=lambda p, **kw: {
            "segments": [{"start": 0.0, "end": 3.0, "text": "SenseVoice 引擎切换成功"}],
            "language": "zh",
        },
    )
    assert "SenseVoice 引擎切换成功" in text
    assert profile.model == "sensevoice"
    assert len(segs) == 1
    assert lang == "zh"


def test_douyin_ingest_signature_failure_prompts_and_switches_to_f2(tmp_path, monkeypatch):
    """G-3：模拟 douyin-ingest 签名失效 → (1) 缺 f2 时明确提示切 f2；(2) 有 f2 时自动切到 f2 成功。"""
    monkeypatch.setattr(ingest_runner, "pinned_version", lambda: "0.3.0")
    monkeypatch.setattr(ingest_runner, "installed_ingest_version", lambda: "0.3.0")
    monkeypatch.setattr(
        ingest_runner, "run_ingest",
        lambda *a, **k: ingest_runner.IngestRunResult(
            "ingest_contract_changed", None, "上游签名被拒绝（SignatureRejectedError）", attempts=1,
        ),
    )

    # 场景 1：仅 ingest 通道（或 f2/yt-dlp 均未装）→ 明确给出切 f2 的中文提示
    monkeypatch.setattr(ingest_runner, "f2_path", lambda: None)
    monkeypatch.setattr(ingest_runner, "yt_dlp_path", lambda: None)
    res_hint = ingest_runner.ingest_with_fallback(
        "https://www.douyin.com/video/7399999999999999999",
        tmp_path / "job1", headless=True, channel="ingest",
    )
    assert res_hint.kind == "ingest_contract_changed"
    assert "--channel f2" in res_hint.message
    assert "DOUYIN_INGEST_CHANNEL=f2" in res_hint.message

    # 场景 2：auto 通道且 f2 就绪 → 签名失效后自动切到备用 f2 成功返回标准 payload
    monkeypatch.setattr(ingest_runner, "f2_path", lambda: "/usr/bin/f2")

    def fake_f2_run(argv, **kw):
        p_idx = argv.index("-p") + 1
        media_dir = Path(argv[p_idx])
        media_dir.mkdir(parents=True, exist_ok=True)
        (media_dir / "7399999999999999999.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
        return subprocess.CompletedProcess(argv, 0, stdout="ok 7399999999999999999", stderr="")

    monkeypatch.setattr(ingest_runner.subprocess, "run", fake_f2_run)
    res_ok = ingest_runner.ingest_with_fallback(
        "https://www.douyin.com/video/7399999999999999999",
        tmp_path / "job2", headless=True, channel="auto",
    )
    assert res_ok.kind == "ok"
    assert res_ok.payload["channel"] == "f2"
    assert res_ok.payload["videos"][0]["aweme_id"] == "7399999999999999999"
    assert "f2" in res_ok.message
