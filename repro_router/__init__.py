"""只读副本分页路由模拟器。

核心概念：
- 主库每次换代 (failover) 产生一个新的 *generation*，新代次的 LSN 从 1 重新计数。
- 因此 LSN 只在同一个 generation 内单调、可比；任何历史视图都必须用
  (generation, lsn) 二元组定位，不能拿裸 LSN 跨代次比较。
- 分页令牌 (PageToken) 把首次浏览时的 (generation, lsn) 快照钉住，之后翻页
  可以换任意副本，只要该副本还能服务这个历史快照。
"""

from .model import LogRecord, Version, PUT, DELETE, SimError, TokenError, ExpiredToken
from .replica import Primary, Replica, ReplicaStatus
from .token import PageToken, issue_token, parse_token
from .router import SafeRouter, BuggyRouter, RouteResult, Verdict

__all__ = [
    "LogRecord",
    "Version",
    "PUT",
    "DELETE",
    "SimError",
    "TokenError",
    "ExpiredToken",
    "Primary",
    "Replica",
    "ReplicaStatus",
    "PageToken",
    "issue_token",
    "parse_token",
    "SafeRouter",
    "BuggyRouter",
    "RouteResult",
    "Verdict",
]
