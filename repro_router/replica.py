"""主库与只读副本：WAL 复制、换代、压缩、历史快照读。"""

from __future__ import annotations

from enum import Enum

from .model import DELETE, PUT, LogRecord, SimError, Version


class ReplicaStatus(str, Enum):
    """副本对目标快照 (generation, lsn) 的服务能力。"""

    AVAILABLE = "AVAILABLE"   # 持有该快照所需版本，可直接服务
    BEHIND = "BEHIND"         # 还没追到目标位点；追上后可服务（可等待重试）
    COMPACTED = "COMPACTED"   # 位点仍在本代次，但旧版本已被压缩，永久不可服务
    REBUILT = "REBUILT"       # 副本已重建到更新的 generation，旧代次历史整体丢失


class Primary:
    """主库。维护跨代次的 WAL 与虚拟时钟。"""

    def __init__(self) -> None:
        self.clock = 0
        self.gen = 0
        self._next_lsn = 1
        self.log: list[LogRecord] = []
        # 每个代次从哪里分叉而来：generation -> (父 generation, 父 LSN)
        self.branches: dict[int, tuple[int, int]] = {0: (-1, 0)}

    @property
    def head(self) -> tuple[int, int]:
        return (self.gen, self._next_lsn - 1)

    def tick(self) -> int:
        self.clock += 1
        return self.clock

    def write(self, key: str, op: str, value: str | None = None) -> LogRecord:
        self.tick()
        rec = LogRecord(self.gen, self._next_lsn, key, op, value)
        self._next_lsn += 1
        self.log.append(rec)
        return rec

    def put(self, key: str, value: str) -> LogRecord:
        return self.write(key, PUT, value)

    def delete(self, key: str) -> LogRecord:
        return self.write(key, DELETE)

    def failover(self) -> tuple[int, int]:
        """主节点换代：新 generation 的 LSN 从 1 重新开始。"""
        parent_head = self.head
        self.tick()
        self.gen += 1
        self._next_lsn = 1
        self.branches[self.gen] = parent_head
        return parent_head

    def records_after(self, generation: int, lsn: int) -> list[LogRecord]:
        return [
            r for r in self.log
            if r.generation == generation and r.lsn > lsn
        ]

    def export_snapshot(self) -> dict:
        """供副本重建（快照恢复）使用：只导出现存 key 的基线版本。

        基线版本标记为 (新 generation, LSN=0) 的合成 PUT，
        重建后的副本不保留任何旧代次历史。
        """
        rows: dict[str, Version] = {}
        for rec in self.log:
            if rec.generation > self.gen:
                continue
            if rec.op == PUT:
                rows[rec.key] = Version(self.gen, 0, PUT, rec.value)
            else:
                rows.pop(rec.key, None)
        return {
            "generation": self.gen,
            "head_lsn": self._next_lsn - 1,
            "rows": rows,
        }


class Replica:
    """只读副本。多版本存储 + 复制位点 + 压缩水位。"""

    def __init__(self, name: str, primary: Primary) -> None:
        self.name = name
        self.primary = primary
        self.gen = 0
        self.head_lsn = 0
        # key -> 版本链（按写入顺序，天然按 (generation, lsn) 升序）
        self.stores: dict[str, list[Version]] = {}
        # 可服务快照的最低水位 (generation, lsn)；None 表示从未压缩
        self.horizon: tuple[int, int] | None = None
        # 副本仍持有历史数据的 generation 集合：
        # 流式跨代会保留旧代次；快照重建会把它清空到只剩新代次。
        self.retained_gens: set[int] = {0}
        self.status_note = "fresh"

    # ------------------------------------------------------------------ 复制
    def apply(self, rec: LogRecord) -> None:
        if rec.generation != self.gen:
            raise SimError(
                f"{self.name}: 日志代次 {rec.generation} 与副本代次 {self.gen} 不符"
            )
        if rec.lsn != self.head_lsn + 1:
            raise SimError(
                f"{self.name}: LSN 不连续，期望 {self.head_lsn + 1}，收到 {rec.lsn}"
            )
        self.stores.setdefault(rec.key, []).append(
            Version(rec.generation, rec.lsn, rec.op, rec.value)
        )
        self.head_lsn = rec.lsn

    def sync(self, max_records: int = 10**9) -> int:
        """从主库拉取日志，自动跨过换代边界。返回应用的记录数。"""
        applied = 0
        while applied < max_records:
            recs = self.primary.records_after(self.gen, self.head_lsn)
            if recs:
                self.apply(recs[0])
                applied += 1
            elif self.primary.gen > self.gen:
                # 本代次日志已追完，主库已换代——流式跨入新代次，
                # 旧代次的多版本仍留在 stores 中，可以继续服务旧快照
                self.gen += 1
                self.head_lsn = 0
                self.retained_gens.add(self.gen)
            else:
                break
        return applied

    def rebuild_from_snapshot(self) -> None:
        """模拟副本落后过多 / 日志被回收后走快照重建：旧代次历史全部丢失。"""
        snap = self.primary.export_snapshot()
        old_gen = self.gen
        self.gen = snap["generation"]
        self.head_lsn = snap["head_lsn"]
        self.stores = {k: [v] for k, v in snap["rows"].items()}
        self.horizon = None
        # 快照重建只携带新代次基线，旧代次历史彻底丢失
        self.retained_gens = {self.gen}
        self.status_note = f"rebuilt: gen{old_gen} -> gen{self.gen}"

    # ------------------------------------------------------------------ 压缩
    def compact(self, horizon_g: int, horizon_l: int) -> None:
        """按水位 (horizon_g, horizon_l) 回收旧版本。

        对每个 key，保留“在水位处可见的最新版本”及其之后的所有版本；
        更老且对任何 >= 水位的快照都不再需要的版本丢弃。
        """
        if horizon_g != self.gen:
            raise SimError(f"{self.name}: 压缩水位代次 {horizon_g} 与副本代次不符")
        hpos = (horizon_g, horizon_l)
        for key, chain in list(self.stores.items()):
            visible_at_horizon = [
                v for v in chain if v.visible_at(horizon_g, horizon_l)
            ]
            if not visible_at_horizon:
                # 该 key 在水位之前已删除且无更新版本，整条链都可回收
                self.stores.pop(key, None)
                continue
            anchor = visible_at_horizon[-1]
            anchor_pos = (anchor.generation, anchor.lsn)
            self.stores[key] = [
                v for v in chain if (v.generation, v.lsn) >= anchor_pos
            ]
        if self.horizon is None or hpos > self.horizon:
            self.horizon = hpos

    # ------------------------------------------------------------- 快照能力
    def can_serve(self, generation: int, lsn: int) -> ReplicaStatus:
        if generation < self.gen:
            # 副本已经跨入更新的代次：流式复制保留了旧代历史（可用），
            # 快照重建则清空了旧代次（REBUILT，永久不可用）
            if generation not in self.retained_gens:
                return ReplicaStatus.REBUILT
        elif generation > self.gen or lsn > self.head_lsn:
            return ReplicaStatus.BEHIND
        if self.horizon is not None and (generation, lsn) < self.horizon:
            return ReplicaStatus.COMPACTED
        return ReplicaStatus.AVAILABLE

    def _visible_version(self, key: str, generation: int, lsn: int) -> Version | None:
        visible = [
            v for v in self.stores.get(key, [])
            if v.visible_at(generation, lsn)
        ]
        return visible[-1] if visible else None

    # ---------------------------------------------------------------- 快照读
    def read_page(
        self, generation: int, lsn: int, after_key: str | None, limit: int
    ) -> list[tuple[str, str]]:
        status = self.can_serve(generation, lsn)
        if status is not ReplicaStatus.AVAILABLE:
            raise SimError(f"{self.name}: 状态 {status.value}，不能服务该快照")
        rows: list[tuple[str, str]] = []
        for key in sorted(self.stores):
            v = self._visible_version(key, generation, lsn)
            if v is not None and v.op == PUT and (after_key is None or key > after_key):
                rows.append((key, v.value))
        return rows[:limit]

    def read_row(self, key: str, generation: int, lsn: int) -> tuple[str, str] | None:
        status = self.can_serve(generation, lsn)
        if status is not ReplicaStatus.AVAILABLE:
            raise SimError(f"{self.name}: 状态 {status.value}，不能服务该快照")
        v = self._visible_version(key, generation, lsn)
        if v is None or v.op == DELETE:
            return None
        return (key, v.value)

    def describe(self) -> str:
        horizon = f"horizon={self.horizon}" if self.horizon else "horizon=-"
        gens = ",".join(str(g) for g in sorted(self.retained_gens))
        return (
            f"{self.name}(gen{self.gen}/lsn{self.head_lsn}, {horizon}, "
            f"retained=[{gens}], {self.status_note})"
        )
