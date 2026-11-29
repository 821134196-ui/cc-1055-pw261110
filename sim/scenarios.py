#!/usr/bin/env python3
"""复制模拟器场景重放。

用 -I 运行（隔离模式）：
    python3 -I sim/scenarios.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from repro_router import (  # noqa: E402
    BuggyRouter,
    ExpiredToken,
    Primary,
    Replica,
    ReplicaStatus,
    SafeRouter,
    Verdict,
    issue_token,
    parse_token,
)

SECRET = b"router-demo-secret"
PAGE = 3


def banner(title: str) -> None:
    print("\n" + "=" * 74)
    print(title)
    print("=" * 74)


def show_router_state(replicas: list[Replica]) -> None:
    print("  副本状态：")
    for r in replicas:
        print(f"    - {r.describe()}")


def show_result(step: str, res) -> None:
    print(f"  [{step}] {res.verdict.value}: {res.reason}")
    if res.rows:
        print(f"      行: {res.rows}")
    if res.replica:
        print(f"      服务副本: {res.replica}")


# --------------------------------------------------------------- 场景 1
def scenario_switch_and_lag() -> None:
    """同一次分页被发到不同副本；落后副本场景下先 RETRY_WAIT 后 CONTINUE。"""
    banner("场景 1：令牌签发 + 分页中途换副本 + 副本落后重试")
    p = Primary()
    r1, r2 = Replica("r1", p), Replica("r2", p)

    for i in range(1, 7):
        p.put(f"k{i}", f"v{i}")
    r1.sync()                       # r1 追平 6 条
    r2.sync(max_records=2)          # r2 只追到 lsn2

    router = SafeRouter([r1, r2], SECRET, ttl=1000, page_size=PAGE)
    show_router_state([r1, r2])

    first = router.open_session()
    show_result("首页(绑定快照)", first)
    assert first.verdict is Verdict.CONTINUE
    snap_lsn = 6
    print(f"  令牌钉住的历史视图: (gen0, lsn{snap_lsn})，TTL 内所有页都不许漂移")

    # r2 落后，路由器轮询时先撞上它（BEHIND），再由 r1 服务
    page2 = router.next_page(first.next_token)
    show_result("第2页(轮询命中落后r2→换r1)", page2)
    assert page2.verdict is Verdict.CONTINUE and page2.replica == "r1"
    assert page2.rows == [("k4", "v4"), ("k5", "v5"), ("k6", "v6")]

    # 让 r1 暂时不可用（这里用"只剩 r2"模拟），r2 仍落后 -> RETRY_WAIT
    lag_router = SafeRouter([r2], SECRET, ttl=1000, page_size=PAGE)
    blocked = lag_router.next_page(page2.next_token)
    show_result("第3页(仅剩落后副本)", blocked)
    assert blocked.verdict is Verdict.RETRY_WAIT

    # 复制追上后，用同一个令牌重试即可继续，视图不变
    r2.sync()
    print("  → r2 重放追上主库 …")
    resumed = lag_router.next_page(page2.next_token)
    show_result("第3页(同令牌重试)", resumed)
    assert resumed.verdict is Verdict.CONTINUE and resumed.replica == "r2"
    assert resumed.rows == [], "第7条之后没有更多行，返回空页但会话仍一致"


# --------------------------------------------------------------- 场景 2
def scenario_compaction() -> None:
    """副本压缩丢掉旧版本：仍在窗口内可服务，低于压缩水位必须重新打开。"""
    banner("场景 2：副本压缩（GC 旧版本）")
    p = Primary()
    r1, r2 = Replica("r1", p), Replica("r2", p)

    p.put("a", "a1"); p.put("b", "b1"); p.put("c", "c1")   # lsn1..3
    r1.sync(); r2.sync()
    old_router = SafeRouter([r1, r2], SECRET, ttl=10**9, page_size=PAGE)
    old_session = old_router.open_session()
    show_result("早期会话(lsn3 视图)", old_session)
    assert old_session.verdict is Verdict.CONTINUE

    # 主库继续写：a/b/c 全部产生新版本
    p.put("a", "a2"); p.put("b", "b2"); p.put("c", "c2")   # lsn4..6
    p.put("d", "d1")                                        # lsn7
    r1.sync(); r2.sync()

    # r1 把 lsn4 之前的旧版本全部 GC，压缩水位 = (gen0, lsn4)
    r1.compact(0, 4)
    r2.compact(0, 4)
    show_router_state([r1, r2])

    print("  对 lsn3 的旧令牌：两个副本都已压缩到水位 lsn4")
    dead = old_router.next_page(old_session.next_token)
    show_result("旧会话翻页", dead)
    assert dead.verdict is Verdict.REOPEN
    assert "压缩水位" in dead.reason

    # 新会话绑定 lsn7，压缩不影响当前视图
    new_router = SafeRouter([r1, r2], SECRET, ttl=10**9, page_size=PAGE)
    fresh = new_router.open_session()
    show_result("新会话(lsn7 视图)", fresh)
    assert fresh.verdict is Verdict.CONTINUE
    assert fresh.rows == [("a", "a2"), ("b", "b2"), ("c", "c2")]
    assert r1.can_serve(0, 3) is ReplicaStatus.COMPACTED
    assert r1.can_serve(0, 4) is ReplicaStatus.AVAILABLE


# --------------------------------------------------------------- 场景 3
def scenario_failover() -> None:
    """主节点换代：LSN 回绕；安全路由器拒绝跨代拼接，缺陷路由器演示事故。"""
    banner("场景 3：主节点换代，新代次 LSN 从 1 重新计数")
    p = Primary()
    r1, r2 = Replica("r1", p), Replica("r2", p)

    # gen0：6 个 key
    for i in range(1, 7):
        p.put(f"k{i}", f"gen0-v{i}")
    r1.sync(); r2.sync()
    safe = SafeRouter([r1, r2], SECRET, ttl=10**9, page_size=PAGE)
    buggy = BuggyRouter([r1, r2], SECRET, page_size=PAGE)

    session = safe.open_session()
    show_result("安全路由器：gen0 首页", session)
    bug_session = buggy.open_session()
    show_result("缺陷路由器：gen0 首页", bug_session)

    # 换代
    parent = p.failover()
    print(f"  → 主库 failover：gen1 从父位点 {parent} 分叉，LSN 重置为 1")
    p.put("k1", "gen1-v1")     # gen1 lsn1
    p.put("k7", "gen1-v7")     # gen1 lsn2
    p.put("k2", "gen1-v2")     # gen1 lsn3

    # r1 正常跨代复制；r2 走快照重建（旧 gen0 历史整体丢弃）
    r1.sync()
    r2.rebuild_from_snapshot()
    r2.sync()

    # gen1 继续写入，直到新代次裸 LSN 超过旧令牌里的 6——
    # 这正是真实系统中 LSN 回绕后最危险的窗口
    p.put("k3", "gen1-v3")     # lsn4
    p.put("k8", "gen1-v8")     # lsn5
    p.put("k9", "gen1-v9")     # lsn6
    p.put("k4", "gen1-v4")     # lsn7
    r1.sync()
    r2.sync()
    show_router_state([r1, r2])

    print("\n  -- 安全路由器：代次校验 -------------------------------")
    ok = safe.next_page(session.next_token)
    show_result("gen0 令牌翻页（r1 仍保留 gen0）", ok)
    assert ok.verdict is Verdict.CONTINUE
    assert all(v.startswith("gen0-") for _, v in ok.rows), "必须仍是 gen0 视图"

    # 让保留 gen0 的 r1 退出，只剩重建过的 r2
    only_rebuilt = SafeRouter([r2], SECRET, ttl=10**9, page_size=PAGE)
    lost = only_rebuilt.next_page(session.next_token)
    show_result("gen0 令牌翻页（仅剩重建副本 r2）", lost)
    assert lost.verdict is Verdict.REOPEN and "generation" in lost.reason

    new_session = only_rebuilt.open_session()
    show_result("重新打开：绑定 gen1 新视图", new_session)
    assert new_session.verdict is Verdict.CONTINUE
    assert ("k1", "gen1-v1") in new_session.rows

    print("\n  -- 缺陷路由器：裸 LSN 跨代拼接事故 --------------------")
    print(f"  旧令牌里的裸 LSN=6；r1/r2 在 gen1 的 head_lsn 分别是 "
          f"{r1.head_lsn}/{r2.head_lsn}")
    # r2 重建后 gen1 head_lsn=3 < 6：被误判为"落后"
    weird = buggy.next_page(bug_session.next_token)
    show_result("旧会话翻页（r2 被误判落后，r1 被用来服务）", weird)
    assert weird.verdict is Verdict.CONTINUE  # 缺陷：本应 REOPEN
    leaked = [row for row in weird.rows if "gen1" in row[1]]
    print(f"      ⇒ 混入了新代次的行: {leaked}")
    assert leaked, "缺陷路由器应当把 gen1 的行拼进 gen0 的浏览结果"

    # 再换一代并让两个副本都重建：新代次 head_lsn 很低，裸 LSN 永远追不上
    p.failover()
    p.put("k1", "gen2-v1")
    r1.rebuild_from_snapshot()
    r2.rebuild_from_snapshot()
    r1.sync(); r2.sync()
    show_router_state([r1, r2])
    stuck = buggy.next_page(weird.next_token)
    show_result("gen2 换代且全部重建后", stuck)
    assert stuck.verdict is Verdict.RETRY_WAIT
    print("      ⇒ 缺陷路由器只会让客户端无限重试，无法识别代次已彻底丢失")


# --------------------------------------------------------------- 场景 4
def scenario_expiry_and_tamper() -> None:
    """合法过期与令牌篡改：都不能续用，但原因不同。"""
    banner("场景 4：合法 TTL 过期 与 令牌篡改")
    p = Primary()
    r1 = Replica("r1", p)
    p.put("x", "1"); p.put("y", "2")
    r1.sync()
    router = SafeRouter([r1], SECRET, ttl=5, page_size=PAGE)

    sess = router.open_session()
    show_result("签发 TTL=5 的令牌", sess)

    # 时间推进超过 TTL（主库每次写都推进虚拟时钟）
    for _ in range(6):
        p.put("noise", "z")
    r1.sync()
    print(f"  虚拟时钟推进到 t={router.now}，令牌应已过期")

    expired = router.next_page(sess.next_token)
    show_result("过期令牌翻页", expired)
    assert expired.verdict is Verdict.REOPEN and "过期" in expired.reason

    # 直接用 token 模块确认异常类型
    try:
        parse_token(SECRET, sess.next_token, router.now)
        raise AssertionError("应当抛 ExpiredToken")
    except ExpiredToken:
        print("  token 层确认：抛 ExpiredToken（合法过期，不是签名错误）")

    # 篡改 LSN 字段：签名失效
    body, sig = sess.next_token.split(".")
    tampered = body[:-2] + ("AA" if body[-2:] != "AA" else "AB") + "." + sig
    bad = router.next_page(tampered)
    show_result("篡改令牌翻页", bad)
    assert bad.verdict is Verdict.REOPEN and "签名" in bad.reason

    # 重新打开后一切正常
    reopen = router.open_session()
    show_result("重新打开新会话", reopen)
    assert reopen.verdict is Verdict.CONTINUE


# --------------------------------------------------------------- 汇总
def summary() -> None:
    banner("判定汇总：哪些请求可继续，哪些必须重新打开")
    rows = [
        ("副本 AVAILABLE（持有快照所需版本）", "CONTINUE", "换任意副本即可，令牌内 (gen,lsn) 不变"),
        ("副本 BEHIND（没追到令牌位点）", "RETRY_WAIT", "同令牌等待重放后重试；视图不会漂移"),
        ("副本 COMPACTED（GC 掉旧版本）", "REOPEN", "历史版本物理消失，任何副本都无法重建该视图"),
        ("副本 REBUILT（快照重建到新代次）", "REOPEN", "旧 generation 丢失，新代次 LSN 回绕不可映射"),
        ("令牌 TTL 过期", "REOPEN", "租约结束，重新签发并绑定当前快照"),
        ("令牌签名非法/被篡改", "REOPEN", "拒绝服务，要求重新走首页"),
        ("换代后仍有副本保留旧 generation", "CONTINUE", "只在保留旧代次的副本上服务，禁止跨代"),
    ]
    print(f"  {'情形':<38}{'判定':<12}处理")
    print("  " + "-" * 70)
    for cond, verdict, action in rows:
        print(f"  {cond:<38}{verdict:<12}{action}")

    print("\n  如何避免把不同代次拼成一次结果：")
    print("  1. 快照位点永远是 (generation, lsn) 二元组，LSN 只在同代次内比较；")
    print("  2. 令牌签名覆盖 generation，翻页每次先验代次，代次不符直接 REOPEN；")
    print("  3. 副本返回 REBUILT 即视为该节点对旧视图永久不可用，绝不按 LSN 猜；")
    print("  4. 换代后旧会话只允许由保留旧 generation 的副本继续，")
    print("     一旦没有任何副本保留，就提示用户重新打开，由首页重新绑定视图。")


def main() -> int:
    scenario_switch_and_lag()
    scenario_compaction()
    scenario_failover()
    scenario_expiry_and_tamper()
    summary()
    print("\n全部场景断言通过 ✔")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
