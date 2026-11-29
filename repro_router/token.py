"""分页令牌（书签）。

令牌把一次浏览会话钉在首次响应时的历史快照上：
    generation + lsn   —— 历史视图（代次位点二元组，缺一不可）
    after_key          —— keyset 分页游标
    issued_at / ttl    —— 合法过期窗口
    hmac               —— 防篡改签名

令牌是不透明字符串，客户端只回传、不解析。任何字段被改动都会导致 HMAC
校验失败，路由器按"令牌非法 → 重新打开"处理。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass

from .model import TokenError


@dataclass(frozen=True)
class PageToken:
    generation: int
    lsn: int
    after_key: str | None
    issued_at: int
    ttl: int

    @property
    def expires_at(self) -> int:
        return self.issued_at + self.ttl

    def is_expired(self, now: int) -> bool:
        return now > self.expires_at


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _signing_payload(t: PageToken) -> bytes:
    body = {
        "g": t.generation,
        "l": t.lsn,
        "k": t.after_key,
        "i": t.issued_at,
        "t": t.ttl,
    }
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def issue_token(
    secret: bytes,
    generation: int,
    lsn: int,
    after_key: str | None,
    issued_at: int,
    ttl: int,
) -> str:
    t = PageToken(generation, lsn, after_key, issued_at, ttl)
    payload = _signing_payload(t)
    sig = hmac.new(secret, payload, hashlib.sha256).digest()
    return f"{_b64(payload)}.{_b64(sig)}"


def parse_token(secret: bytes, raw: str, now: int) -> PageToken:
    """验证签名并检查 TTL。

    签名/结构问题抛 TokenError（非法，永久不可恢复）；
    TTL 过期抛 ExpiredToken（合法过期，提示重新打开）。
    """
    from .model import ExpiredToken

    parts = raw.split(".")
    if len(parts) != 2:
        raise TokenError("令牌结构非法")
    try:
        payload = _unb64(parts[0])
        sig = _unb64(parts[1])
    except Exception as exc:  # noqa: BLE001 - base64 解码失败一律按非法令牌
        raise TokenError("令牌编码非法") from exc

    expected = hmac.new(secret, payload, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, sig):
        raise TokenError("令牌签名不匹配，可能被篡改")

    try:
        body = json.loads(payload)
        t = PageToken(
            generation=int(body["g"]),
            lsn=int(body["l"]),
            after_key=body["k"],
            issued_at=int(body["i"]),
            ttl=int(body["t"]),
        )
    except (KeyError, ValueError, TypeError) as exc:
        raise TokenError("令牌字段缺失或类型错误") from exc

    if t.is_expired(now):
        raise ExpiredToken(
            f"令牌已于 t={t.expires_at} 过期（当前 t={now}），历史视图租约结束"
        )
    return t
