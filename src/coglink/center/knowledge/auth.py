"""`client_token` 的 HTTP 鉴权（`04` §一、`05` §六）。

与 WS 注册共用同一个值。HTTP 用 `client_token` + `X-CogLink-Node-Id` 定位
`principal(role='client')`，再做 argon2id 恒定时校验。没有该头的旧客户端保留
“只认字典序第一个启用 client”的兼容路径；新客户端必须带 node_id，否则多 client
时无法确定身份。失败请求默认仍最多一次 argon2（A3）；`knowledge.compat_client_scan=true`
的过渡窗口才会逐个比对（最多 64 个），升级完应关闭。

**只校验、不签发**。`edge_token`/admin token 打这些端点一律 401：入口绑定在
`04` §一 是硬约束，不是「查到了 principal 就放行」。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from coglink.common.credentials import verify_secret
from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.protocol.errors import ErrorCode

__all__ = ["ClientIdentity", "ClientTokenAuthenticator", "BEARER_SCHEME"]

BEARER_SCHEME = "bearer"

#: argon2id 单次约 64 MiB 内存；线程池默认并发太高，容器里可能被 OOM。
#: 这里只允许 2 个并发校验，其余请求在事件循环里排队（不阻塞其它协程）。
_VERIFY_SEMAPHORE = asyncio.Semaphore(2)

UNAUTHORIZED_MESSAGE = "控制端凭据无效"
UNAUTHORIZED_HINT = (
    "在 Authorization 头里带 `Bearer <client_token>`，并带 `X-CogLink-Node-Id: <node_id>`；"
    "该 token 同时用于 WS 注册与 /api/v1/kb/*"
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
    def __init__(
        self,
        writer: SingleWriter,
        *,
        knowledge: SingleWriter | None = None,
        compat_scan: bool = False,
    ) -> None:
        self._writer = writer
        #: 用于检查 `kb_node.enabled`；缺失时只校验 principal（兼容旧夹具/半残节点）。
        self._knowledge = knowledge
        #: 过渡兼容：旧客户端不带 node_id 时逐个比对所有启用 client。
        #: 默认关闭；打开只为让已发出的旧包在多 client 现场继续工作。
        self._compat_scan = compat_scan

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
            if not await _verify(str(row["secret_hash"]), token):
                raise _unauthorized()
            if not await self._node_enabled(str(row["entity_id"])):
                raise _unauthorized()
            return ClientIdentity(node_id=str(row["entity_id"]))

        # 旧客户端没有 `X-CogLink-Node-Id`。默认保留原来的“只按 entity_id 取第一个
        # 启用 client”的兼容路径；它本来也只能让一个客户端通过。
        if not self._compat_scan:
            row = await self._writer.fetch_one(
                "SELECT entity_id, secret_hash FROM principal"
                " WHERE role = 'client' AND enabled = 1 ORDER BY entity_id LIMIT 1"
            )
            if row is None or not await _verify(str(row["secret_hash"]), token):
                raise _unauthorized()
            if not await self._node_enabled(str(row["entity_id"])):
                raise _unauthorized()
            return ClientIdentity(node_id=str(row["entity_id"]))

        # 过渡开关：多 client 现场在升级客户端之前，逐个比对（最多 64 个）。
        # 这是**已知的** argon2 放大，只在 `knowledge.compat_client_scan=true` 时发生；
        # 默认关闭，升级完必须关掉。
        rows = await self._writer.fetch_all(
            "SELECT entity_id, secret_hash FROM principal"
            " WHERE role = 'client' AND enabled = 1 ORDER BY entity_id LIMIT 64"
        )
        for row in rows:
            if await _verify(str(row["secret_hash"]), token):
                if not await self._node_enabled(str(row["entity_id"])):
                    raise _unauthorized()
                return ClientIdentity(node_id=str(row["entity_id"]))
        raise _unauthorized()

    async def _node_enabled(self, node_id: str) -> bool:
        """`kb_node` 存在且被停用时拒绝；节点行缺失保持旧行为（允许）。"""
        if self._knowledge is None:
            return True
        row = await self._knowledge.fetch_one(
            "SELECT enabled FROM kb_node WHERE node_id = ?", (node_id,)
        )
        return row is None or int(row["enabled"]) == 1


async def _verify(stored_hash: str, candidate: str) -> bool:
    """argon2id 放到线程里跑，并用信号量限并发，避免 compat 窗口 OOM。"""
    async with _VERIFY_SEMAPHORE:
        return await asyncio.to_thread(verify_secret, stored_hash, candidate)


def _unauthorized() -> CogLinkError:
    return CogLinkError(
        ErrorCode.E_AUTH_UNAUTHORIZED,
        UNAUTHORIZED_MESSAGE,
        hint=UNAUTHORIZED_HINT,
    )
