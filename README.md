# 只读副本分页路由 —— 复制模拟器

用一个小型 WAL 复制模拟器，验证"同一次分页浏览可以换不同只读副本，
但始终绑定同一个历史视图"的路由策略，并重放三类失效：
副本压缩丢版本、主节点换代 LSN 回绕、令牌合法过期。

## 运行

```bash
python3 -I sim/scenarios.py                      # 四个场景重放（带断言）
python3 -I -m unittest discover -s tests -v      # 17 项单元自检
```

## 核心模型

| 概念 | 说明 |
| --- | --- |
| `generation` | 主节点每次 failover 加 1；新代次 LSN **从 1 重新计数** |
| 快照位点 | `(generation, lsn)` 二元组。LSN 只在同一 generation 内可比，跨代次没有算术关系 |
| `PageToken` | HMAC 签名的不透明令牌，钉住首次浏览的快照位点 + keyset 游标 + TTL |
| `horizon` | 副本压缩水位，低于水位的快照返回 `COMPACTED` |
| `retained_gens` | 副本仍保留多版本历史的代次集合；流式复制保留旧代，快照重建清空旧代 |

主库还记录每个代次的分叉点 `branches[gen] = (父 generation, 父 LSN)`，
明确新代次从哪个历史位置长出来——但这只是血缘信息，**不能**用来把旧 LSN
翻译成新 LSN。

## 副本的四种服务状态

- `AVAILABLE` — 持有快照所需全部版本，可直接服务；
- `BEHIND` — 同代次但还没追到目标位点，重放后可服务（可恢复）；
- `COMPACTED` — 位点低于压缩水位，旧版本已被 GC，任何重试都等不回来；
- `REBUILT` — 副本走过快照重建，目标 generation 不在 `retained_gens` 里，旧历史整体丢失。

## 路由判定

| 情形 | 判定 | 处理 |
| --- | --- | --- |
| 任一副本 AVAILABLE | `CONTINUE` | 换任意副本服务，令牌内 `(gen,lsn)` 不变，只推进 keyset 游标 |
| 至少一个 BEHIND，无 AVAILABLE | `RETRY_WAIT` | 同一令牌等待复制重放后重试 |
| 全是 COMPACTED/REBUILT 终态 | `REOPEN` | 提示用户重新打开，首页重新绑定当前快照 |
| 令牌 TTL 过期 | `REOPEN` | 租约结束（`ExpiredToken`，与签名错误区分开） |
| 令牌签名非法/被篡改 | `REOPEN` | 拒绝服务，要求重新走首页 |

判定优先级：先验令牌（非法/过期），再探副本；只要还存在 BEHIND 就不轻易
REOPEN，因为落后是唯一可恢复的状态。

## 场景清单（`sim/scenarios.py`）

1. **令牌签发 + 中途换副本 + 落后重试**：三页分别落到不同副本；落后副本先
   `RETRY_WAIT`，追平后用同一令牌继续，视图不漂移。
2. **压缩**：低于压缩水位的旧会话必须 `REOPEN`；水位处及之后的新会话不受影响。
3. **换代**：流式跨代的副本仍能服务旧代次会话；全部快照重建后旧会话
   `REOPEN`。同时用 `BuggyRouter`（只记裸 LSN）演示事故——同一页里混入
   新代次的行（`k4=gen1-v4` 与 `k5/k6=gen0-*` 拼在一起），再次换代后则陷入
   无限 `RETRY_WAIT`。
4. **合法过期与篡改**：TTL 到期与 HMAC 失效都走 REOPEN，但异常类型不同。

## 如何避免把不同代次拼成一次结果

1. 快照位点永远是 `(generation, lsn)`，禁止裸 LSN 跨代比较；
2. generation 进 HMAC 签名，翻页每请求先验代次，代次不符直接 REOPEN；
3. 副本返回 `REBUILT` 即视为对旧视图永久不可用，绝不靠 LSN 大小猜测；
4. 换代后旧会话只允许由 `retained_gens` 覆盖旧代次的副本继续；一旦没有任何
   副本保留该代次，就提示重新打开，由首页在新一代次重新绑定视图；
5. 分页游标只用 keyset（`after_key`），不用 offset——offset 在变化的历史视图上
   会静默跳行/重复行，keyset 配合固定快照则天然稳定。
