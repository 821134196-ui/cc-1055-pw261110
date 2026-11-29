"""复制模拟器的数据模型与异常。"""

from __future__ import annotations

from dataclasses import dataclass

PUT = "PUT"
DELETE = "DELETE"


class SimError(Exception):
    """模拟器内部错误（例如给副本喂了代次不连续的日志）。"""


class TokenError(Exception):
    """令牌签名非法或字段缺失——不可恢复，必须让客户端重新打开。"""


class ExpiredToken(Exception):
    """令牌合法但 TTL 到期——路由器的合法过期路径。"""


@dataclass(frozen=True)
class LogRecord:
    """一条 WAL 记录。LSN 只在同一个 generation 内有意义。"""

    generation: int
    lsn: int
    key: str
    op: str          # PUT / DELETE
    value: str | None = None


@dataclass(frozen=True)
class Version:
    """某个 key 的一个多版本。"""

    generation: int
    lsn: int
    op: str
    value: str | None = None

    def visible_at(self, generation: int, lsn: int) -> bool:
        """该版本在快照 (generation, lsn) 下是否已提交可见。

        不同 generation 之间的 LSN 没有算术关系，只能先比 generation。
        """
        if self.generation != generation:
            return self.generation < generation
        return self.lsn <= lsn
