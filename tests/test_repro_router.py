"""模拟器自检：python3 -I -m unittest discover -s tests -v"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from repro_router import (  # noqa: E402
    BuggyRouter,
    ExpiredToken,
    Primary,
    Replica,
    ReplicaStatus,
    SafeRouter,
    TokenError,
    Verdict,
    issue_token,
    parse_token,
)

SECRET = b"test-secret"


class PrimaryReplicaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.p = Primary()
        self.r = Replica("r", self.p)

    def test_lsn_wraps_on_failover(self) -> None:
        for i in range(3):
            self.p.put(f"k{i}", "v")
        self.assertEqual(self.p.head, (0, 3))
        self.p.failover()
        self.assertEqual(self.p.head, (1, 0))
        rec = self.p.put("k0", "new")
        self.assertEqual((rec.generation, rec.lsn), (1, 1))
        self.assertEqual(self.p.branches[1], (0, 3))

    def test_streaming_replica_retains_old_generation_versions(self) -> None:
        self.p.put("k", "v0")
        self.r.sync()
        self.p.failover()
        self.p.put("k", "v1")
        self.r.sync()
        self.assertEqual(self.r.gen, 1)
        self.assertEqual(self.r.retained_gens, {0, 1})
        # 旧快照仍可读，且读出来的是旧代次的值
        self.assertEqual(self.r.read_row("k", 0, 1), ("k", "v0"))
        self.assertEqual(self.r.read_row("k", 1, 1), ("k", "v1"))

    def test_snapshot_rebuild_drops_old_generation(self) -> None:
        self.p.put("k", "v0")
        self.r.sync()
        self.p.failover()
        self.p.put("k", "v1")
        self.r.rebuild_from_snapshot()
        self.assertEqual(self.r.retained_gens, {1})
        self.assertEqual(self.r.can_serve(0, 1), ReplicaStatus.REBUILT)
        with self.assertRaises(Exception):
            self.r.read_row("k", 0, 1)

    def test_compaction_horizon_boundary(self) -> None:
        self.p.put("a", "a1")
        self.p.put("a", "a2")
        self.r.sync()
        self.r.compact(0, 2)
        # 水位处本身仍可服务；水位之下才被 GC
        self.assertEqual(self.r.can_serve(0, 2), ReplicaStatus.AVAILABLE)
        self.assertEqual(self.r.can_serve(0, 1), ReplicaStatus.COMPACTED)
        self.assertEqual(self.r.read_row("a", 0, 2), ("a", "a2"))

    def test_compaction_keeps_deleted_key_semantics(self) -> None:
        self.p.put("a", "a1")
        self.p.delete("a")
        self.r.sync()
        self.r.compact(0, 2)
        self.assertIsNone(self.r.read_row("a", 0, 2))
        # 墓碑必须保留：否则落后副本从压缩点重放时会看到已删的 key 复活
        self.assertEqual(
            self.r.stores["a"],
            [self.r.stores["a"][0]],
        )
        self.assertEqual(self.r.stores["a"][0].op, "DELETE")

    def test_discontinuous_lsn_rejected(self) -> None:
        from repro_router.model import LogRecord, SimError

        self.r.apply(LogRecord(0, 1, "k", "PUT", "v"))
        with self.assertRaises(SimError):
            self.r.apply(LogRecord(0, 3, "k", "PUT", "v"))


class TokenTests(unittest.TestCase):
    def test_roundtrip_and_immutability(self) -> None:
        raw = issue_token(SECRET, 2, 9, "k5", issued_at=10, ttl=100)
        t = parse_token(SECRET, raw, now=50)
        self.assertEqual((t.generation, t.lsn, t.after_key), (2, 9, "k5"))

    def test_expiry(self) -> None:
        raw = issue_token(SECRET, 0, 1, None, issued_at=10, ttl=5)
        with self.assertRaises(ExpiredToken):
            parse_token(SECRET, raw, now=16)

    def test_tamper_rejected(self) -> None:
        raw = issue_token(SECRET, 0, 1, None, issued_at=10, ttl=100)
        body, sig = raw.split(".")
        flipped = ("A" if body[0] != "A" else "B") + body[1:]
        with self.assertRaises(TokenError):
            parse_token(SECRET, f"{flipped}.{sig}", now=11)

    def test_wrong_secret_rejected(self) -> None:
        raw = issue_token(SECRET, 0, 1, None, issued_at=10, ttl=100)
        with self.assertRaises(TokenError):
            parse_token(b"other", raw, now=11)


class SafeRouterTests(unittest.TestCase):
    def _topology(self, n: int = 3) -> tuple[Primary, list[Replica]]:
        p = Primary()
        replicas = [Replica(f"r{i}", p) for i in range(n)]
        return p, replicas

    def test_pages_land_on_different_replicas_but_same_snapshot(self) -> None:
        p, replicas = self._topology(3)
        for i in range(9):
            p.put(f"k{i}", f"v{i}")
        for r in replicas:
            r.sync()
        router = SafeRouter(replicas, SECRET, ttl=10**6, page_size=3)

        served: list[str] = []
        res = router.open_session()
        served.append(res.replica)
        all_rows = list(res.rows)
        for _ in range(2):
            res = router.next_page(res.next_token)
            self.assertEqual(res.verdict, Verdict.CONTINUE)
            served.append(res.replica)
            all_rows.extend(res.rows)
        self.assertEqual(len(set(served)), 3, "轮询应让三页落到三个不同副本")
        self.assertEqual([k for k, _ in all_rows], [f"k{i}" for i in range(9)])

    def test_behind_then_catch_up_same_token(self) -> None:
        p, replicas = self._topology(2)
        p.put("a", "1")
        replicas[0].sync()
        # 只把落后的 r1 挂给路由器，制造"无副本可立即服务"
        router = SafeRouter([replicas[1]], SECRET, ttl=10**6)
        token = issue_token(SECRET, 0, 1, None, p.clock, 10**6)
        blocked = router.next_page(token)
        self.assertEqual(blocked.verdict, Verdict.RETRY_WAIT)
        replicas[1].sync()
        ok = router.next_page(token)
        self.assertEqual(ok.verdict, Verdict.CONTINUE)
        self.assertEqual(ok.replica, "r1")

    def test_rebuilt_behind_mix_is_retry_not_reopen(self) -> None:
        # r0 快照重建丢了旧代次（REBUILT），r1 同代次但落后（BEHIND）：
        # 只要还有 BEHIND，就应等待 r1 追上，而不是立刻 REOPEN。
        p, replicas = self._topology(2)
        for i in range(4):
            p.put(f"k{i}", "v")
        replicas[0].sync()
        replicas[1].sync(max_records=2)
        p.failover()
        p.put("z", "z")
        replicas[0].rebuild_from_snapshot()
        # r1 停在 gen0/lsn2；目标快照 gen0/lsn4 对它是 BEHIND
        token = issue_token(SECRET, 0, 4, None, p.clock, 10**6)
        router = SafeRouter(replicas, SECRET, ttl=10**6)

        mixed = router.next_page(token)
        self.assertEqual(mixed.verdict, Verdict.RETRY_WAIT)

        replicas[1].sync()  # r1 追完 gen0 剩余日志（仍保留 gen0）
        self.assertEqual(router.next_page(token).verdict, Verdict.CONTINUE)

    def test_all_compacted_forces_reopen(self) -> None:
        p, replicas = self._topology(2)
        p.put("a", "old")
        for r in replicas:
            r.sync()
        router = SafeRouter(replicas, SECRET, ttl=10**6)
        sess = router.open_session()
        p.put("a", "new")
        for r in replicas:
            r.sync()
            r.compact(0, 2)
        res = router.next_page(sess.next_token)
        self.assertEqual(res.verdict, Verdict.REOPEN)
        self.assertIn("压缩水位", res.reason)

    def test_all_rebuilt_forces_reopen(self) -> None:
        p, replicas = self._topology(2)
        p.put("a", "old")
        for r in replicas:
            r.sync()
        router = SafeRouter(replicas, SECRET, ttl=10**6)
        sess = router.open_session()
        p.failover()
        p.put("a", "new")
        for r in replicas:
            r.rebuild_from_snapshot()
        res = router.next_page(sess.next_token)
        self.assertEqual(res.verdict, Verdict.REOPEN)
        self.assertIn("generation", res.reason)

    def test_illegal_and_expired_tokens_reopen(self) -> None:
        p, replicas = self._topology(1)
        p.put("a", "1")
        replicas[0].sync()
        router = SafeRouter(replicas, SECRET, ttl=5)
        sess = router.open_session()
        for _ in range(6):
            p.put("n", "x")
        self.assertEqual(router.next_page(sess.next_token).verdict, Verdict.REOPEN)
        self.assertEqual(router.next_page("garbage.token").verdict, Verdict.REOPEN)


class BuggyRouterTests(unittest.TestCase):
    def test_naked_lsn_splices_generations(self) -> None:
        p = Primary()
        replicas = [Replica(f"r{i}", p) for i in range(2)]
        for i in range(6):
            p.put(f"k{i}", f"gen0-{i}")
        for r in replicas:
            r.sync()
        buggy = BuggyRouter(replicas, SECRET)
        sess = buggy.open_session()

        p.failover()
        for i in range(7):
            p.put(f"k{i}", f"gen1-{i}")
        for r in replicas:
            r.rebuild_from_snapshot()
            r.sync()

        res = buggy.next_page(sess.next_token)
        # 缺陷路由器返回 CONTINUE，但页内混入了 gen1 的行
        self.assertEqual(res.verdict, Verdict.CONTINUE)
        self.assertTrue(any("gen1" in v for _, v in res.rows))

        # 同样拓扑下，安全路由器必须拒绝
        safe = SafeRouter(replicas, SECRET, ttl=10**9)
        # 安全令牌需要手工签发到旧代次
        token = issue_token(SECRET, 0, 6, "k2", p.clock, 10**9)
        self.assertEqual(safe.next_page(token).verdict, Verdict.REOPEN)


if __name__ == "__main__":
    unittest.main(verbosity=2)
