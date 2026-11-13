"""`client_token` 的 HTTP 鉴权（`04` §一、`05` §六）。

与 WS 注册共用同一个值，但 HTTP 没有 `entity_id` 帧字段：带节点范围的端点
（submissions/applied）用请求里的 `node_id` 定位 `principal(role='client')` 后再做
argon2id 恒定时校验；不带范围的轻查询（current/manifest/bundle）遍历活跃 client
身份逐个校验。

**只校验、不签发**。`edge_token`/admin token 打这些端点一律 401：入口绑定在
`04` §一 是硬约束，不是「查到了 principal 就放行」。
"""

from __future__ import annotations

from dataclasses import dataclass

from coglink.common.credentials import verify_secret
from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.protocol.errors import ErrorCode

__all__ = ["ClientIdentity", "ClientTokenAuthenticator", "BEARER_SCHEME"]

BEARER_SCHEME = "bearer"

UNAUTHORIZED_MESSAGE = "控制端凭据无效"
UNAUTHORIZED_HINT = (
    "在 Authorization 头里带 `Bearer <client_token>`；该值同时用于 WS 注册与 /api/v1/kb/*"
)


@dataclass(frozen=True, slots=True)
class ClientIdentity:
    """一次成功鉴权的控制端身份；`node_id` 与 `principal.entity_id` 同值。"""

    node_id: str


def bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, value = authorization.partition(" ")
    if scheme.strip().lower() != BEARER_SCHEME:
        return None
    token = value.strip()
    return token or None


class ClientTokenAuthenticator:
    def __init__(self, writer: SingleWriter) -> None:
        self._writer = writer

    async def authenticate(
        self, authorization: str | None, *, node_id: str | None = None
    ) -> ClientIdentity:
        token = bearer_token(authorization)
        if token is None:
            raise _unauthorized()

        if node_id is not None:
            row = await self._writer.fetch_one(
                "SELECT entity_id, secret_hash, enabled FROM principal"
                " WHERE role = 'client' AND entity_id = ?",
                (node_id,),
            )
            if row is None or not int(row["enabled"]):
                raise _unauthorized()
            if not verify_secret(str(row["secret_hash"]), token):
                raise _unauthorized()
            return ClientIdentity(node_id=str(row["entity_id"]))

        rows = await self._writer.fetch_all(
            "SELECT entity_id, secret_hash FROM principal"
            " WHERE role = 'client' AND enabled = 1 ORDER BY entity_id"
        )
        matches = [
            str(row["entity_id"]) for row in rows if verify_secret(str(row["secret_hash"]), token)
        ]
        if not matches:
            raise _unauthorized()
        # 同一个 token 理论上只对应一个控制端；夹具里 second_client 与默认控制端共用口令，
        # 此时取字典序最小的一个。带节点范围的端点不会走到这里，因此不会把别人的数据交出去。
        return ClientIdentity(node_id=matches[0])


def _unauthorized() -> CogLinkError:
    return CogLinkError(
        ErrorCode.E_AUTH_UNAUTHORIZED,
        UNAUTHORIZED_MESSAGE,
        hint=UNAUTHORIZED_HINT,
    )
