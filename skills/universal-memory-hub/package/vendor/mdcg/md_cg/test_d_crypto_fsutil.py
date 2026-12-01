# -*- coding: utf-8 -*-
"""D 线补测：UMH Python 侧核心加密、原子落盘与冷验证队列故障恢复。

覆盖 crypto.py / fsutil.py / coldverify.py 真实实现，零网络、零外部服务、零 mock 凑数：
- AEAD ChaCha20-Poly1305 加解密、长度校验、密文/标签/AAD 篡改拒收；
- 主密钥加载（环境变量 hex/base64、非法值 fail-closed、空/半截文件失败）；
- DEK 信封签发/解封/轮换、身份指纹篡改拦截、损坏 _keys.json 拒绝覆写（N139）、
  陈旧快照写前并入不丢他身份信封（N184）；
- 节点正文 seal_node / open_node 往返与跨节点/跨身份 AAD 隔离；
- fsutil 原子写故障清理、过期临时文件清扫、FileLock strict 超时与 best-effort 放行、
  断电半截行 ends_mid_line 续写自愈、read_jsonl_tail 精确水位、ShardedLog 坏行/坏排序键/
  目录被删自愈与清理；
- ColdVerifyQueue 崩溃重启恢复、非法 action 白名单拦截与 drain 同步消费。
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
import unittest
from pathlib import Path
import tempfile

from . import coldverify, crypto, fsutil


def _scrub_master_env(case: unittest.TestCase):
    old = os.environ.pop(crypto.MASTER_ENV, None)

    def _restore():
        if old is not None:
            os.environ[crypto.MASTER_ENV] = old
        else:
            os.environ.pop(crypto.MASTER_ENV, None)

    case.addCleanup(_restore)


class CryptoAeadAndEnvelopeTest(unittest.TestCase):
    def test_aead_roundtrip_and_tamper_rejection(self):
        key = bytes(range(32))
        nonce = bytes(range(12))
        pt = "机密记忆：中文 UTF-8 正文\n第二行".encode("utf-8")
        aad = b"tenant-a|actor-1|node-9"
        ct, tag = crypto.aead_encrypt(key, nonce, pt, aad=aad)
        self.assertEqual(crypto.aead_decrypt(key, nonce, ct, tag, aad=aad), pt)

        # 密文翻 1 bit 必须拒收
        bad_ct = bytes([ct[0] ^ 0x01]) + ct[1:]
        with self.assertRaises(crypto.CryptoError):
            crypto.aead_decrypt(key, nonce, bad_ct, tag, aad=aad)

        # 标签篡改必须拒收
        bad_tag = bytes([tag[0] ^ 0x80]) + tag[1:]
        with self.assertRaises(crypto.CryptoError):
            crypto.aead_decrypt(key, nonce, ct, bad_tag, aad=aad)

        # AAD 不匹配必须拒收
        with self.assertRaises(crypto.CryptoError):
            crypto.aead_decrypt(key, nonce, ct, tag, aad=b"tenant-b|actor-1|node-9")

    def test_aead_rejects_bad_key_and_nonce_lengths(self):
        with self.assertRaises(crypto.CryptoError):
            crypto.aead_encrypt(b"short", b"0" * 12, b"hi")
        with self.assertRaises(crypto.CryptoError):
            crypto.aead_encrypt(b"0" * 32, b"short", b"hi")
        with self.assertRaises(crypto.CryptoError):
            crypto.aead_decrypt(b"short", b"0" * 12, b"", b"0" * 16)
        with self.assertRaises(crypto.CryptoError):
            crypto.aead_decrypt(b"0" * 32, b"short", b"", b"0" * 16)

    def test_load_master_key_env_hex_b64_and_invalid(self):
        _scrub_master_env(self)
        raw_key = bytes(range(32))
        os.environ[crypto.MASTER_ENV] = raw_key.hex()
        self.assertEqual(crypto.load_master_key(create=False), raw_key)

        os.environ[crypto.MASTER_ENV] = crypto._b64e(raw_key)
        self.assertEqual(crypto.load_master_key(create=False), raw_key)

        os.environ[crypto.MASTER_ENV] = "z" * 64  # 非法 hex
        with self.assertRaises(crypto.CryptoError):
            crypto.load_master_key(create=False)

    def test_load_master_key_no_create_and_empty_file_fails_closed(self):
        _scrub_master_env(self)
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "absent.key")
            self.assertIsNone(crypto.load_master_key(master_file=missing, create=False))

            empty = os.path.join(tmp, "empty.key")
            Path(empty).write_text("   \n", encoding="utf-8")
            old_tries = crypto._READ_KEY_TRIES
            old_wait = crypto._READ_KEY_WAIT
            crypto._READ_KEY_TRIES = 2
            crypto._READ_KEY_WAIT = 0.001
            try:
                with self.assertRaises(crypto.CryptoError):
                    crypto.load_master_key(master_file=empty, create=False)
            finally:
                crypto._READ_KEY_TRIES = old_tries
                crypto._READ_KEY_WAIT = old_wait

    def test_provision_unwrap_rotate_and_identity_isolation(self):
        kek = crypto.scrypt_kek("pass-phrase-1", b"salt-123456789012")
        wrong_kek = bytes([kek[0] ^ 1]) + kek[1:]
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(crypto.has_envelope(tmp, "t1", "alice"))
            dek1 = crypto.provision_dek(tmp, kek, "t1", "alice", clearance="secret")
            self.assertEqual(len(dek1), crypto.KEY_LEN)
            self.assertTrue(crypto.has_envelope(tmp, "t1", "alice"))

            # 同身份重复 provision 幂等返回同一把 DEK
            self.assertEqual(crypto.provision_dek(tmp, kek, "t1", "alice"), dek1)
            self.assertEqual(crypto.unwrap_dek(tmp, kek, "t1", "alice"), dek1)

            # 错主密钥 / 错身份 / 缺信封全部 LockedError
            with self.assertRaises(crypto.LockedError):
                crypto.unwrap_dek(tmp, wrong_kek, "t1", "alice")
            with self.assertRaises(crypto.LockedError):
                crypto.unwrap_dek(tmp, kek, "t1", "bob")
            with self.assertRaises(crypto.LockedError):
                crypto.provision_dek(tmp, b"", "t1", "alice")

            # 轮换生成新 DEK
            dek2 = crypto.rotate_dek(tmp, kek, "t1", "alice")
            self.assertNotEqual(dek2, dek1)
            self.assertEqual(crypto.unwrap_dek(tmp, kek, "t1", "alice"), dek2)

            # 审计清单不含密钥材料
            listing = crypto.envelopes(tmp)
            self.assertEqual(len(listing), 1)
            self.assertEqual(listing[0]["tenant"], "t1")
            self.assertNotIn("ct", listing[0])
            self.assertNotIn("nonce", listing[0])

    def test_corrupt_keys_json_refuses_overwrite_n139(self):
        kek = bytes(range(32))
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(crypto.keys_path(tmp))
            p.write_text("{corrupt json", encoding="utf-8")
            with self.assertRaises(crypto.LockedError):
                crypto.provision_dek(tmp, kek, "t1", "alice")
            self.assertEqual(p.read_text(encoding="utf-8"), "{corrupt json",
                             "损坏的 _keys.json 绝对不得被静默覆写")

    def test_save_keys_merges_concurrent_envelopes_n184(self):
        kek = bytes(range(32))
        with tempfile.TemporaryDirectory() as tmp:
            dek_a = crypto.provision_dek(tmp, kek, "t1", "alice")
            stale_snapshot = crypto._load_keys(tmp)
            dek_b = crypto.provision_dek(tmp, kek, "t1", "bob")
            # 用陈旧快照写回，必须保留盘面新增的 bob 信封
            crypto._save_keys(tmp, stale_snapshot)
            self.assertEqual(crypto.unwrap_dek(tmp, kek, "t1", "alice"), dek_a)
            self.assertEqual(crypto.unwrap_dek(tmp, kek, "t1", "bob"), dek_b)

    def test_seal_and_open_node_aad_binding(self):
        dek = bytes(range(32))
        plain = "原文不动"
        self.assertFalse(crypto.is_encrypted(plain))
        self.assertEqual(crypto.open_node(plain, dek, "n1", "t1", "a1"), plain)

        sealed = crypto.seal_node(plain, dek, "n1", "t1", "a1")
        self.assertTrue(crypto.is_encrypted(sealed))
        self.assertEqual(crypto.open_node(sealed, dek, "n1", "t1", "a1"), plain)

        # 换节点号或身份必须验签失败，防止密文嫁接
        with self.assertRaises(crypto.CryptoError):
            crypto.open_node(sealed, dek, "n2", "t1", "a1")
        with self.assertRaises(crypto.CryptoError):
            crypto.open_node(sealed, dek, "n1", "t2", "a1")

    def test_audit_writes_payload_free_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            crypto.audit(tmp, {"op": "unwrap", "tenant": "t1"})
            recs = crypto.audit_records(tmp)
            self.assertEqual(len(recs), 1)
            self.assertTrue(recs[0]["payload_free"])
            self.assertEqual(recs[0]["op"], "unwrap")
            self.assertIn("alg", crypto.catalog())


class FsutilResilienceTest(unittest.TestCase):
    def test_atomic_write_replaces_and_cleans_temp_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "sub", "data.txt")
            fsutil.atomic_write(target, "v1\n", durable=True)
            self.assertEqual(Path(target).read_text(encoding="utf-8"), "v1\n")

            real_publish = fsutil._publish

            def _boom(tmp_path, dst_path):
                raise OSError("模拟换名失败")

            fsutil._publish = _boom
            try:
                with self.assertRaises(OSError):
                    fsutil.atomic_write(target, "v2\n")
            finally:
                fsutil._publish = real_publish

            self.assertEqual(Path(target).read_text(encoding="utf-8"), "v1\n")
            leftovers = [n for n in os.listdir(os.path.dirname(target)) if ".tmp-" in n]
            self.assertEqual(leftovers, [], "原子写失败不得残留临时文件")

    def test_sweep_stale_temps_removes_only_expired_temp_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_tmp = Path(tmp) / ".foo.tmp-111"
            new_tmp = Path(tmp) / ".foo.tmp-222"
            normal = Path(tmp) / "keep.txt"
            for p in (old_tmp, new_tmp, normal):
                p.write_text("x", encoding="utf-8")
            old_mtime = time.time() - 7200
            os.utime(old_tmp, (old_mtime, old_mtime))

            fsutil.sweep_stale_temps(tmp, older_than=60)
            self.assertFalse(old_tmp.exists())
            self.assertTrue(new_tmp.exists())
            self.assertTrue(normal.exists())

    def test_file_lock_strict_timeout_and_best_effort_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "res")
            with fsutil.FileLock(target, timeout=1.0, strict=True) as holder:
                self.assertTrue(holder.acquired)
                with self.assertRaises(TimeoutError):
                    with fsutil.FileLock(target, timeout=0.05, poll=0.01, strict=True):
                        pass
                with fsutil.FileLock(target, timeout=0.05, poll=0.01, strict=False) as relaxed:
                    self.assertFalse(relaxed.acquired)

    def test_jsonl_half_line_healing_and_tail_watermark(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "events.jsonl")
            # 模拟断电残留半截 JSON 行（无尾部换行）
            Path(log_path).write_bytes(b'{"id":1}\n{"id":2,"trunc')
            self.assertTrue(fsutil.ends_mid_line(log_path))

            fsutil.append_jsonl(log_path, {"id": 3, "msg": "自愈"})
            self.assertFalse(fsutil.ends_mid_line(log_path))

            all_recs = list(fsutil.read_jsonl(log_path))
            self.assertEqual(all_recs, [{"id": 1}, {"id": 3, "msg": "自愈"}])

            recs1, off1 = fsutil.read_jsonl_tail(log_path, 0)
            self.assertEqual(recs1, all_recs)
            fsutil.append_jsonl(log_path, {"id": 4})
            recs2, off2 = fsutil.read_jsonl_tail(log_path, off1)
            self.assertEqual(recs2, [{"id": 4}])
            self.assertGreater(off2, off1)
            self.assertEqual(fsutil.read_jsonl_tail(os.path.join(tmp, "none.jsonl"), 0), ([], None))

    def test_sharded_log_orders_tolerates_corrupt_rows_and_heals_deleted_dir(self):
        fsutil.reset_nonobject_row_stats()
        fsutil.reset_shard_dir_stats()
        with tempfile.TemporaryDirectory() as tmp:
            sdir = os.path.join(tmp, "shards")
            slog = fsutil.ShardedLog(sdir)
            slog.append({"k": "first"})
            slog.close()

            # 注入非对象行 + 非法排序键行，验证容错且记账不崩溃
            corrupt_shard = Path(sdir) / "000-corrupt.log"
            corrupt_shard.write_text(
                'null\n[1,2]\n{"k":"badkey","_t":"nan","_s":null}\n{broken\n',
                encoding="utf-8",
            )
            recs = fsutil.ShardedLog.read_all(sdir)
            keys = [r["k"] for r in recs]
            self.assertIn("first", keys)
            self.assertIn("badkey", keys)
            self.assertGreaterEqual(fsutil.nonobject_row_stats()[0], 2)
            self.assertGreaterEqual(fsutil.bad_sortkey_row_stats()[0], 1)

            # 模拟目录被误删后重开自动重建
            shutil.rmtree(sdir)
            slog.append({"k": "after_rebuild"})
            slog.close()
            self.assertGreaterEqual(fsutil.shard_dir_stats()[0], 1)
            self.assertEqual([r["k"] for r in fsutil.ShardedLog.read_all(sdir)], ["after_rebuild"])

            # clear 保留指定分片或全清
            fsutil.ShardedLog.clear(sdir, keep=os.path.abspath(slog.path))
            self.assertEqual(len(fsutil.ShardedLog.read_all(sdir)), 1)
            fsutil.ShardedLog.clear(sdir)
            self.assertEqual(fsutil.ShardedLog.read_all(sdir), [])


class ColdVerifyRecoveryTest(unittest.TestCase):
    def test_enqueue_rejects_unknown_action_and_recovers_persisted_whitelist(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = coldverify.ColdVerifyQueue(root=tmp)
            with self.assertRaises(ValueError):
                q.enqueue("n1", action="drop_all_tables")
            q.enqueue("n1", action="reverify")
            self.assertEqual(q.status()["queue_size"], 1)

            # 在落盘队列里掺入非法 action 与已完成条目，重启加载须按白名单过滤
            qfile = Path(tmp) / coldverify.QUEUE_FILE
            with qfile.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"node_id": "n2", "action": "evil"}) + "\n")
                f.write(json.dumps({"node_id": "n3", "action": "reverify", "_done": True}) + "\n")

            reloaded = coldverify.ColdVerifyQueue(root=tmp)
            st = reloaded.status()
            self.assertEqual(st["queue_size"], 1)
            self.assertEqual(st["stats"]["skipped"], 1)

            reloaded.clear()
            self.assertEqual(reloaded.status()["queue_size"], 0)
            self.assertEqual(qfile.read_text(encoding="utf-8"), "")

    def test_load_persisted_survives_corrupt_queue_file_and_drain_skips_missing_node(self):
        with tempfile.TemporaryDirectory() as tmp:
            qfile = Path(tmp) / coldverify.QUEUE_FILE
            qfile.write_text("{truncated", encoding="utf-8")
            q = coldverify.ColdVerifyQueue(root=tmp)
            self.assertEqual(q.status()["queue_size"], 0)

            class _EmptyCG:
                def get(self, nid):
                    return None

            q.enqueue("ghost-node", action="reverify")
            res = q.drain(_EmptyCG(), limit=5)
            self.assertEqual(len(res), 1)
            self.assertTrue(res[0]["ok"])
            self.assertEqual(res[0]["skipped"], "node_not_found")
            self.assertEqual(q.status()["queue_size"], 0)


if __name__ == "__main__":
    unittest.main()
