"""读路由器。

SafeRouter 严格按 (generation, lsn) 重新绑定历史视图；
BuggyRouter 只比较裸 LSN，用于演示"把不同代次拼成一次结果"会怎样出错。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from .model import ExpiredToken, SimError, TokenError
from .replica import Replica, ReplicaStatus
from .token import PageToken, issue_token, parse_token


class Verdict(str, Enum):
    CONTINUE = "CONTINUE"          # 可继续翻页
    RETRY_WAIT = "RETRY_WAIT"      # 副本暂时落后，等待重放后重试同一令牌
    REOPEN = "REOPEN"              # 历史视图不可再绑定，必须让用户重新打开


@dataclass
class RouteResult:
    verdict: Verdict
    reason: str
    replica: str | None = None
    rows: list[tuple[str, str]] = field(default_factory=list)
    next_token: str | None = None


class SafeRouter:
    """代次感知路由器：同一会话的各页可以落到不同副本。"""

    def __init__(
        self,
        replicas: list[Replica],
        secret: bytes,
        ttl: int = 100,
        page_size: int = 3,
    ) -> None:
        if not replicas:
            raise ValueError("至少需要一个副本")
        self.replicas = replicas
        self.secret = secret
        self.ttl = ttl
        self.page_size = page_size
        self._rr = 0

    @property
    def now(self) -> int:
        return self.replicas[0].primary.clock

    def _pick(self) -> Replica:
        r = self.replicas[self._rr % len(self.replicas)]
        self._rr += 1
        return r

    def _new_token(self, t: PageToken, after_key: str | None) -> str:
        # 快照位点与签发时间保持不变，只推进 keyset 游标
        return issue_token(
            self.secret, t.generation, t.lsn, after_key,
            t.issued_at, t.ttl,
        )

    def open_session(self) -> RouteResult:
        """首页：把浏览会话钉在所选副本当前已追到的快照上。"""
        rep = self._pick()
        gen, lsn = rep.gen, rep.head_lsn
        rows = rep.read_page(gen, lsn, None, self.page_size)
        after = rows[-1][0] if rows else None
        token = issue_token(self.secret, gen, lsn, after, self.now, self.ttl)
        return RouteResult(
            Verdict.CONTINUE,
            f"会话绑定到历史视图 (gen{gen}, lsn{lsn})，首页由 {rep.name} 服务",
            rep.name, rows, token,
        )

    def next_page(self, raw_token: str) -> RouteResult:
        # 1) 先验令牌：非法 / 过期与复制状态无关，优先判定
        try:
            t = parse_token(self.secret, raw_token, self.now)
        except ExpiredToken as exc:
            return RouteResult(Verdict.REOPEN, str(exc))
        except TokenError as exc:
            return RouteResult(Verdict.REOPEN, f"令牌非法：{exc}")

        # 2) 轮询副本，收集各自对目标快照的服务能力
        seen: dict[str, ReplicaStatus] = {}
        for _ in range(len(self.replicas)):
            rep = self._pick()
            status = rep.can_serve(t.generation, t.lsn)
            seen[rep.name] = status
            if status is ReplicaStatus.AVAILABLE:
                rows = rep.read_page(t.generation, t.lsn, t.after_key, self.page_size)
                after = rows[-1][0] if rows else t.after_key
                return RouteResult(
                    Verdict.CONTINUE,
                    f"{rep.name} 持有快照 (gen{t.generation}, lsn{t.lsn}) 所需版本，"
                    f"游标 {t.after_key!r} 之后返回 {len(rows)} 行",
                    rep.name, rows, self._new_token(t, after),
                )

        # 3) 没有任何副本可立即服务，按状态集合决定统一口径。
        #    BEHIND 是唯一的"可恢复"状态：该副本同代次、只是没追完，
        #    重放后会保留旧版本并变为 AVAILABLE。
        statuses = set(seen.values())
        if ReplicaStatus.BEHIND in statuses:
            return RouteResult(
                Verdict.RETRY_WAIT,
                f"尚有副本能通过重放追上 (gen{t.generation}, lsn{t.lsn})，"
                f"状态={sorted(s.value for s in statuses)}；用同一令牌等待重试",
            )

        # 剩下的全是终态（COMPACTED / REBUILT），没有任何副本还能等到可用
        if ReplicaStatus.REBUILT in statuses:
            return RouteResult(
                Verdict.REOPEN,
                f"快照属于 generation {t.generation}，但保留该代次的副本均已"
                f"快照重建换代（状态={sorted(s.value for s in statuses)}）；"
                "新代次 LSN 从 1 重新计数，无法映射回旧视图",
            )
        return RouteResult(
            Verdict.REOPEN,
            f"快照 (gen{t.generation}, lsn{t.lsn}) 低于所有副本的压缩水位，"
            f"旧版本已被 GC（状态={sorted(s.value for s in statuses)}）",
        )


class BuggyRouter:
    """缺陷路由器：令牌里只记裸 LSN，跨代次直接比较。

    用于在重放中暴露两类事故：
    1. 换代后 LSN 回绕，旧令牌的 LSN 在新代次里"看起来很新"，
       于是把新代次的数据拼进旧浏览会话；
    2. 重建后的副本只剩新代次基线，仍被当成可服务旧快照的节点。
    """

    def __init__(self, replicas: list[Replica], secret: bytes, page_size: int = 3) -> None:
        self.replicas = replicas
        self.secret = secret
        self.page_size = page_size
        self._rr = 0

    @property
    def now(self) -> int:
        return self.replicas[0].primary.clock

    def _pick(self) -> Replica:
        r = self.replicas[self._rr % len(self.replicas)]
        self._rr += 1
        return r

    def open_session(self) -> RouteResult:
        rep = self._pick()
        # 缺陷：令牌只写 LSN，generation 被丢弃
        rows = rep.read_page(rep.gen, rep.head_lsn, None, self.page_size)
        after = rows[-1][0] if rows else None
        token = issue_token(
            self.secret, -1, rep.head_lsn, after, self.now, ttl=10**9,
        )
        return RouteResult(
            Verdict.CONTINUE,
            f"[BUGGY] 会话只记录裸 LSN={rep.head_lsn}，generation 丢失",
            rep.name, rows, token,
        )

    def next_page(self, raw_token: str) -> RouteResult:
        try:
            t = parse_token(self.secret, raw_token, self.now)
        except (ExpiredToken, TokenError) as exc:
            return RouteResult(Verdict.REOPEN, str(exc))

        lsn_only = t.lsn  # 缺陷：没有 generation 可校验
        for _ in range(len(self.replicas)):
            rep = self._pick()
            # 缺陷 A：只比 LSN 大小。换代后新代次 head_lsn 很小，
            # 会被误判为 BEHIND；等它"追上"后又会用新代次数据服务旧视图。
            if rep.head_lsn < lsn_only:
                continue
            # 缺陷 B：不检查代次，也不检查压缩水位，直接在副本当前视图上读
            rows = rep.read_page(rep.gen, rep.head_lsn, t.after_key, self.page_size)
            after = rows[-1][0] if rows else t.after_key
            token = issue_token(
                self.secret, -1, rep.head_lsn, after, self.now, ttl=10**9,
            )
            return RouteResult(
                Verdict.CONTINUE,
                f"[BUGGY] 无视 generation，用 {rep.name} 当前视图"
                f"(gen{rep.gen}, lsn{rep.head_lsn}) 服务 LSN={lsn_only} 的旧会话",
                rep.name, rows, token,
            )
        return RouteResult(
            Verdict.RETRY_WAIT,
            f"[BUGGY] 没有副本的裸 LSN 达到 {lsn_only}",
        )
