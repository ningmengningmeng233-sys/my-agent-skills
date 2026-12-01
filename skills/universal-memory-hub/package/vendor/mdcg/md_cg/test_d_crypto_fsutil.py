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


from unittest import mock


def _fm(state=None, **extra):
    fm = dict(extra)
    if state is not None:
        fm["verification_state"] = state
    return {"frontmatter": fm, "content": "", "path": "n.md"}


class _StubCG:
    def __init__(self, nodes):
        self._nodes = nodes
        self.root = None

    def get(self, nid):
        return self._nodes.get(nid)


class ColdVerifyProcessBranchesTest(unittest.TestCase):
    def test_unknown_action_is_rejected_by_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = coldverify.ColdVerifyQueue(root=tmp)
            res = q._process(_StubCG({}), {"node_id": "n1", "action": "nope"})
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"], "unknown_action")

    def test_reverify_skips_unverified_nodes_without_side_effects(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = coldverify.ColdVerifyQueue(root=tmp)
            from . import trust
            cg = _StubCG({"n1": _fm(None)})
            with mock.patch.object(trust, "set_state") as set_state:
                res = q._process(cg, {"node_id": "n1", "action": "reverify"})
            self.assertTrue(res["ok"])
            self.assertEqual(res["skipped"], "unverified_no_action")
            set_state.assert_not_called()
            self.assertEqual(q.status()["stats"]["skipped"], 1)

    def test_reverify_transitions_expired_and_reports_change(self):
        from . import trust
        with tempfile.TemporaryDirectory() as tmp:
            q = coldverify.ColdVerifyQueue(root=tmp)
            cg = _StubCG({"n1": _fm("verified")})
            seen = {}

            def fake_validity(fm, now=None):
                return "expired", 0, 1

            def fake_set_state(cg_, nid, dst, **kw):
                seen["dst"] = dst
                return {"ok": True, "changed": True}

            with mock.patch.object(trust, "validity", fake_validity), \
                    mock.patch.object(trust, "set_state", fake_set_state):
                res = q._process(cg, {"node_id": "n1", "action": "reverify"})
            self.assertTrue(res["ok"])
            self.assertEqual(res["new_state"], "expired")
            self.assertTrue(res["changed"])
            self.assertEqual(seen["dst"], "expired")

    def test_reverify_transition_rejected_is_reported_as_error(self):
        from . import trust
        with tempfile.TemporaryDirectory() as tmp:
            q = coldverify.ColdVerifyQueue(root=tmp)
            cg = _StubCG({"n1": _fm("doubted")})
            with mock.patch.object(trust, "validity",
                                   lambda fm, now=None: ("expired", 0, 1)), \
                    mock.patch.object(
                        trust, "set_state",
                        lambda *a, **k: {"ok": False, "error": "illegal_transition"}):
                res = q._process(cg, {"node_id": "n1", "action": "reverify"})
            self.assertFalse(res["ok"])
            self.assertIn("transition_rejected", res["error"])
            self.assertIn("非法迁移", res["detail"])
            self.assertEqual(q.status()["stats"]["errors"], 1)

    def test_propagate_depth_success_and_failure_states(self):
        from . import trust
        with tempfile.TemporaryDirectory() as tmp:
            q = coldverify.ColdVerifyQueue(root=tmp)
            with mock.patch.object(trust, "propagate",
                                   lambda *a, **k: {"ok": True, "updated": 2}):
                ok = q._process(_StubCG({}), {"node_id": "n1",
                                              "action": "propagate_depth"})
            self.assertTrue(ok["ok"])
            self.assertEqual(ok["propagation"]["updated"], 2)

            with mock.patch.object(trust, "propagate",
                                   lambda *a, **k: {"ok": False, "degraded": True}):
                bad = q._process(_StubCG({}), {"node_id": "n2",
                                               "action": "propagate_depth"})
            self.assertFalse(bad["ok"])
            self.assertEqual(q.status()["stats"]["errors"], 1)

    def test_patrol_check_success_and_failure_states(self):
        from . import trust
        with tempfile.TemporaryDirectory() as tmp:
            q = coldverify.ColdVerifyQueue(root=tmp)
            with mock.patch.object(trust, "patrol", lambda *a, **k: {"ok": True}):
                ok = q._process(_StubCG({}), {"node_id": "n1",
                                              "action": "patrol_check"})
            self.assertTrue(ok["ok"])

            with mock.patch.object(
                    trust, "patrol",
                    lambda *a, **k: {"ok": False,
                                     "dangling": [{"node_id": "n1", "missing": "m"}]}):
                bad = q._process(_StubCG({}), {"node_id": "n2",
                                               "action": "patrol_check"})
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["patrol"]["dangling"][0]["missing"], "m")

    def test_start_and_stop_worker_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = coldverify.ColdVerifyQueue(root=tmp)
            cg = _StubCG({"n1": _fm("unverified")})
            worker = q.start_worker(cg, poll_interval=0.05)
            self.assertTrue(worker.is_alive())
            self.assertIs(q.start_worker(cg, poll_interval=0.05), worker,
                          "已在运行的 worker 不得重复启动")
            self.assertTrue(q.status()["worker_alive"])
            q.stop_worker(timeout=2.0)
            self.assertFalse(q.status()["worker_alive"])
            q.stop_worker()


class ColdVerifyModuleEntryTest(unittest.TestCase):
    def test_default_queue_is_singleton(self):
        with tempfile.TemporaryDirectory() as tmp:
            saved = coldverify._DEFAULT
            coldverify._DEFAULT = None
            try:
                first = coldverify.default_queue(root=tmp)
                self.assertIs(coldverify.default_queue(root=tmp), first)
            finally:
                coldverify._DEFAULT = saved

    def test_attach_get_and_enqueue_shortcuts(self):
        with tempfile.TemporaryDirectory() as tmp:
            class _CG:
                root = tmp

            cg = _CG()
            self.assertIsNone(coldverify.get(cg))
            q = coldverify.attach(cg)
            self.assertIs(coldverify.get(cg), q)
            self.assertIs(coldverify.attach(cg), q, "attach 必须幂等")

            task = coldverify.enqueue(cg, "n1", action="reverify")
            self.assertEqual(task["node_id"], "n1")
            self.assertEqual(q.status()["queue_size"], 1)


class FsutilDeepBranchesTest(unittest.TestCase):
    def test_publish_retries_transient_permission_error_then_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "a.tmp")
            dst = os.path.join(tmp, "a.txt")
            Path(src).write_text("payload", encoding="utf-8")
            real_replace = os.replace
            calls = {"n": 0}

            def flaky(s, d):
                calls["n"] += 1
                if calls["n"] < 3:
                    raise PermissionError("目标被短暂持锁")
                return real_replace(s, d)

            with mock.patch.object(fsutil, "_RENAME_TRIES", 5), \
                    mock.patch.object(os, "replace", flaky):
                fsutil.publish(src, dst)
            self.assertEqual(calls["n"], 3, "前两次失败后必须重试到成功")
            self.assertEqual(Path(dst).read_text(encoding="utf-8"), "payload")
            self.assertFalse(Path(src).exists())

    def test_publish_reraises_after_retries_exhausted(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "a.tmp")
            dst = os.path.join(tmp, "a.txt")
            Path(src).write_text("x", encoding="utf-8")

            def always(s, d):
                raise PermissionError("永久持锁")

            with mock.patch.object(fsutil, "_RENAME_TRIES", 3), \
                    mock.patch.object(os, "replace", always):
                with self.assertRaises(PermissionError):
                    fsutil._publish(src, dst)
            self.assertTrue(Path(src).exists(), "失败后临时文件本身不被本函数删")

    def test_count_jsonl_cache_hit_and_incremental_growth(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "events.jsonl")
            Path(p).write_bytes(b"a\nb\n")
            self.assertEqual(fsutil.count_jsonl(p), 2)
            self.assertEqual(fsutil.count_jsonl(p), 2, "未变更：命中缓存零 IO")
            st = os.stat(p)
            with open(p, "ab") as f:
                f.write(b"c\n")
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
            self.assertEqual(fsutil.count_jsonl(p), 3, "只增长：扫增量得新行数")

    def test_count_jsonl_full_rescan_when_mtime_stable(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "events.jsonl")
            Path(p).write_bytes(b"a\n")
            self.assertEqual(fsutil.count_jsonl(p), 1)
            st = os.stat(p)
            with open(p, "ab") as f:
                f.write(b"b\n")
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
            self.assertEqual(fsutil.count_jsonl(p), 2, "size 变而 mtime 未变须全量重扫")

    def test_count_jsonl_missing_and_directory_shapes(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(fsutil.count_jsonl(os.path.join(tmp, "none.jsonl")), 0)
            self.assertEqual(fsutil.count_jsonl(tmp), 0, "目录 open 失败返回 0 不抛")

    def test_atomic_write_durable_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "durable.txt")
            fsutil.atomic_write(target, "v\n", durable=True)
            self.assertEqual(Path(target).read_text(encoding="utf-8"), "v\n")

    def test_sweep_stale_temps_missing_dir_and_ends_mid_line_edges(self):
        with tempfile.TemporaryDirectory() as tmp:
            fsutil.sweep_stale_temps(os.path.join(tmp, "nope"), older_than=0)
            empty = os.path.join(tmp, "empty.jsonl")
            Path(empty).write_bytes(b"")
            self.assertFalse(fsutil.ends_mid_line(empty))
            self.assertFalse(fsutil.ends_mid_line(os.path.join(tmp, "missing")))
            self.assertEqual(list(fsutil.read_jsonl(os.path.join(tmp, "missing"))), [])
            mixed = os.path.join(tmp, "mixed.jsonl")
            Path(mixed).write_text('{"a":1}\n{broken\n\n', encoding="utf-8")
            self.assertEqual(list(fsutil.read_jsonl(mixed)), [{"a": 1}])
            self.assertEqual(
                fsutil.read_jsonl_tail(os.path.join(tmp, "missing"), 0), ([], None))

    def test_bad_payload_rows_are_counted_and_sampled(self):
        fsutil.reset_nonobject_row_stats()
        fsutil.note_bad_payload_rows([])
        self.assertEqual(fsutil.bad_payload_row_stats(), (0, ()))
        fsutil.note_bad_payload_rows([("src-a", 7, [1, 2]), ("src-b", 8, "x")])
        count, samples = fsutil.bad_payload_row_stats()
        self.assertEqual(count, 2)
        self.assertEqual(samples[0], ("src-a", "7", "list"))
        self.assertEqual(fsutil.nonobject_row_stats()[0], 2, "载荷坏型并入同一记账面")

    def test_nonobject_sample_cap_is_bounded(self):
        fsutil.reset_nonobject_row_stats()
        with mock.patch.object(fsutil, "_NONOBJECT_SAMPLE_CAP", 1):
            fsutil.note_nonobject_rows([("s", 1, None), ("s", 2, [])])
        self.assertEqual(len(fsutil.nonobject_row_stats()[1]), 1)

    def test_classify_read_failure_is_fail_closed(self):
        self.assertEqual(fsutil.classify_read_failure(FileNotFoundError()),
                         fsutil.READ_FAIL_ABSENT)
        self.assertEqual(fsutil.classify_read_failure(PermissionError()),
                         fsutil.READ_FAIL_TRANSIENT)
        self.assertEqual(fsutil.classify_read_failure(ValueError()),
                         fsutil.READ_FAIL_TRANSIENT)

    def test_transient_read_failure_bookkeeping_and_reset(self):
        fsutil.reset_transient_read_stats()
        self.assertTrue(fsutil.note_transient_read_failure("/x/node.md",
                                                           PermissionError()))
        self.assertTrue(fsutil.note_transient_read_failure("/x/node.md", OSError()))
        count, samples = fsutil.transient_read_stats()
        self.assertEqual(count, 2)
        self.assertEqual(samples[0][1], "PermissionError")
        fsutil.reset_transient_read_stats()
        self.assertEqual(fsutil.transient_read_stats(), (0, ()))

        with mock.patch.object(fsutil, "_TRANSIENT_READ_WARN_CAP", 0):
            self.assertFalse(fsutil.note_transient_read_failure("/y", OSError()))
        with mock.patch.object(fsutil, "_TRANSIENT_READ_SAMPLE_CAP", 1):
            fsutil.reset_transient_read_stats()
            fsutil.note_transient_read_failure("/a", OSError())
            fsutil.note_transient_read_failure("/b", OSError())
        self.assertEqual(len(fsutil.transient_read_stats()[1]), 1)

    def test_shard_dir_error_carries_machine_readable_fields(self):
        err = fsutil.ShardDirError("boom", code="E_X", hint="hint", path="/p")
        self.assertEqual(str(err), "boom")
        self.assertEqual(err.code, "E_X")
        self.assertEqual(err.hint, "hint")
        self.assertEqual(err.path, "/p")

    def test_ensure_shard_dir_creates_reports_and_fails_structured(self):
        with tempfile.TemporaryDirectory() as tmp:
            fsutil.reset_shard_dir_stats()
            fresh = os.path.join(tmp, "fresh")
            self.assertTrue(fsutil.ensure_shard_dir(fresh, "init"))
            self.assertEqual(fsutil.shard_dir_stats()[0], 0,
                             "首建是正常路径，不记账")
            self.assertFalse(fsutil.ensure_shard_dir(fresh, "append"))

            shutil.rmtree(fresh)
            self.assertTrue(fsutil.ensure_shard_dir(fresh, "append"))
            rebuilds, samples, fails, _ = fsutil.shard_dir_stats()
            self.assertEqual(rebuilds, 1)
            self.assertEqual(samples[0][1], "append")

            fsutil.note_shard_dir_heal_failure(fresh, "append", None)
            self.assertGreaterEqual(fsutil.shard_dir_stats()[2], 1)
            self.assertEqual(fsutil.shard_dir_stats()[3][0][2], "NoneType")

            blocker = os.path.join(tmp, "blocked")
            Path(blocker).write_text("not a dir", encoding="utf-8")
            with self.assertRaises(fsutil.ShardDirError) as caught:
                fsutil.ensure_shard_dir(blocker, "append")
            err = caught.exception
            self.assertEqual(err.code, fsutil.SHARD_DIR_ERR_CODE)
            self.assertIn("分片目录", err.hint)
            self.assertEqual(err.path, blocker)
            self.assertIsInstance(err.__cause__, OSError)
            self.assertGreaterEqual(fsutil.shard_dir_stats()[2], 2)

            fsutil.reset_shard_dir_stats()
            self.assertEqual(fsutil.shard_dir_stats(), (0, (), 0, ()))

    def test_sharded_log_read_all_edge_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty = os.path.join(tmp, "empty")
            os.makedirs(empty)
            self.assertEqual(fsutil.ShardedLog.read_all(empty), [])
            self.assertEqual(fsutil.ShardedLog.read_all(os.path.join(tmp, "absent")), [])

            shard_dir = os.path.join(tmp, "shards")
            logger = fsutil.ShardedLog(shard_dir)
            logger.append({"k": "kept"})
            logger.close()
            (Path(shard_dir) / "notes.txt").write_text("x", encoding="utf-8")
            (Path(shard_dir) / "manual.log").write_text(
                '{"k":"manual","_t":1,"_s":1}\n', encoding="utf-8")
            keys = [r["k"] for r in fsutil.ShardedLog.read_all(shard_dir)]
            self.assertEqual(sorted(keys), ["kept", "manual"])

            fsutil.ShardedLog.clear(os.path.join(tmp, "absent"))
            fsutil.ShardedLog.clear(shard_dir, keep=os.path.abspath(logger.path))
            remaining = [p.name for p in Path(shard_dir).glob("*.log")]
            self.assertEqual(remaining, [os.path.basename(logger.path)])


class CryptoDeepBranchesTest(unittest.TestCase):
    def test_load_master_key_creates_exclusive_file_and_reads_back(self):
        _scrub_master_env(self)
        with tempfile.TemporaryDirectory() as tmp:
            master = os.path.join(tmp, "nested", "master.key")
            key = crypto.load_master_key(master_file=master, create=True)
            self.assertEqual(len(key), crypto.KEY_LEN)
            self.assertTrue(os.path.exists(master))
            self.assertEqual(
                crypto.load_master_key(master_file=master, create=False), key,
                "回读路径必须解出同一把主密钥")

    def test_read_master_key_oserror_is_fail_closed(self):
        _scrub_master_env(self)
        with tempfile.TemporaryDirectory() as tmp:
            as_dir = os.path.join(tmp, "master.key")
            os.makedirs(as_dir)
            old_tries, old_wait = crypto._READ_KEY_TRIES, crypto._READ_KEY_WAIT
            crypto._READ_KEY_TRIES, crypto._READ_KEY_WAIT = 2, 0.001
            try:
                with self.assertRaises(crypto.CryptoError):
                    crypto.load_master_key(master_file=as_dir, create=False)
            finally:
                crypto._READ_KEY_TRIES, crypto._READ_KEY_WAIT = old_tries, old_wait

    def test_kek_fingerprint_is_deterministic_and_short(self):
        fp = crypto.kek_fingerprint(b"k" * 32)
        self.assertEqual(fp, crypto.kek_fingerprint(b"k" * 32))
        self.assertEqual(len(fp), 16)
        self.assertNotEqual(fp, crypto.kek_fingerprint(b"k" * 31))

    def test_load_keys_flags_version_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(crypto.keys_path(tmp)).write_text('{"x": 1}', encoding="utf-8")
            info = crypto._load_keys(tmp)
            self.assertTrue(info["load_error"])
            self.assertIn("版本漂移", info["load_error"])
            self.assertEqual(info["envelopes"], {})

    def test_save_keys_rejects_unparseable_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(crypto.keys_path(tmp)).write_text("{corrupt", encoding="utf-8")
            with self.assertRaises(crypto.LockedError):
                crypto._save_keys(tmp, {"envelopes": {}})

    def test_provision_lock_timeout_is_fail_closed(self):
        class _TimeoutLock:
            def __init__(self, *a, **k):
                pass

            def __enter__(self):
                raise TimeoutError("锁竞争超时")

            def __exit__(self, *exc):
                return False

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(crypto, "FileLock", _TimeoutLock):
            with self.assertRaises(crypto.LockedError):
                crypto.provision_dek(tmp, bytes(range(32)), "t1", "alice")

    def test_unwrap_rejects_missing_kek_and_identity_mismatch(self):
        kek = bytes(range(32))
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(crypto.LockedError):
                crypto.unwrap_dek(tmp, b"", "t1", "alice")

            crypto.provision_dek(tmp, kek, "t1", "alice")
            path = Path(crypto.keys_path(tmp))
            data = json.loads(path.read_text(encoding="utf-8"))
            data["envelopes"]["t1|alice"]["id_fp"] = "deadbeefdeadbeef"
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(crypto.LockedError):
                crypto.unwrap_dek(tmp, kek, "t1", "alice")

    def test_audit_swallows_oserror_from_append(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(fsutil, "append_jsonl",
                                  side_effect=OSError("磁盘满")):
            crypto.audit(tmp, {"op": "unwrap"})
        self.assertEqual(crypto.audit_records(tmp), [])


if __name__ == "__main__":
    unittest.main()
