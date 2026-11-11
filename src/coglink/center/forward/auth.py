"""WS 注册鉴权：凭据与 role 的严格绑定，以及**状态先于密码**的判定顺序（`05` §3.1、§3.3）。

判定顺序（`05` §3.3 / S22，不可交换）：

1. `protocol` 必须是 1，否则 `E_PROTOCOL_VERSION`；
2. `register.role` 必须等于入口角色，否则 `E_AUTH_UNAUTHORIZED`（跨入口一律拒绝）；
3. 按 `(role, entity_id)` 取 `principal`；
4. `role=edge` 时先看状态：`reenroll_required_at` 非空 → `E_DEVICE_RESET`；
   `purged_at` 非空或 `enabled=0` → `E_DEVICE_EVICTED`。两者都**不进入**密码比对。
5. 最后才用 argon2id 恒定时间比对 secret。

第 4 步放到密码之后，设备只会收到「密码错误」，永远不会来重新申领——这正是 S22 要挡的。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from functools import lru_cache

from coglink.common.credentials import generate_secret, hash_secret, verify_secret
from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.time import utc_now_rfc3339
from coglink.protocol.errors import ErrorCode
from coglink.protocol.ws import PROTOCOL_VERSION, RegisterMessage, WsRole

#: 认证失败统一文案：不得区分「没这条记录」与「密码不对」（`05` §3.3）。
UNAUTHORIZED_MESSAGE = "凭据无效"
UNAUTHORIZED_HINT = (
    "确认凭据与入口匹配：控制端用 client_token，被控端用 <state_dir>/device.json 中的 device_secret"
)

#: `11` §6.5 给设备看的原文：出现 `E_DEVICE_RESET` 就必须有人（或脚本）去删 `device.json`。
DEVICE_RESET_MESSAGE = "身份已被中心端作废，请删除 device.json 后重新登记"
DEVICE_RESET_HINT = (
    "删除 <state_dir>/device.json（保留 install_id）后重新调用 POST /api/v1/edge/enroll"
)
DEVICE_EVICTED_MESSAGE = "设备已被移出活跃集"
DEVICE_EVICTED_HINT = (
    "本机不得自动重新申领（会与另一台互相踢）；请管理员在管理页面 restore 或放宽配额后重新登记"
)


@dataclass(frozen=True, slots=True)
class Principal:
    """注册成功后确认的身份。"""

    principal_id: str
    role: WsRole
    entity_id: str
    capabilities: tuple[str, ...]


@lru_cache(maxsize=1)
def _placeholder_hash() -> str:
    """查不到身份时用来比对的假哈希。

    目的只有一条：让「没这条身份」与「密码不对」的耗时接近，避免靠响应时间枚举设备。
    首次调用才生成，不拖慢进程启动。
    """
    return hash_secret(generate_secret())


class Authenticator:
    """把一帧 `register` 变成一个 `Principal`，失败则抛 `CogLinkError`。"""

    def __init__(self, writer: SingleWriter) -> None:
        self._writer = writer

    async def authenticate(self, register: RegisterMessage, *, endpoint_role: WsRole) -> Principal:
        if register.protocol != PROTOCOL_VERSION:
            raise CogLinkError(
                ErrorCode.E_PROTOCOL_VERSION,
                f"不支持的协议版本：{register.protocol}",
                hint=f"center 只接受 protocol={PROTOCOL_VERSION}，请升级客户端",
                details={"expected": PROTOCOL_VERSION, "received": register.protocol},
            )

        if register.role is not endpoint_role:
            raise CogLinkError(
                ErrorCode.E_AUTH_UNAUTHORIZED,
                UNAUTHORIZED_MESSAGE,
                hint=f"{register.role} 角色不能注册 /ws/v1/{endpoint_role}；{UNAUTHORIZED_HINT}",
            )

        row = await self._writer.fetch_one(
            "SELECT principal_id, secret_hash, enabled, purged_at, reenroll_required_at"
            " FROM principal WHERE role = ? AND entity_id = ?",
            (str(endpoint_role), register.entity_id),
        )
        candidate = register.secret.get_secret_value()

        if row is None:
            # 查不到身份：仍然比一次假哈希，让两条失败路径耗时接近（不泄露「有没有这台」）。
            verify_secret(_placeholder_hash(), candidate)
            raise CogLinkError(
                ErrorCode.E_AUTH_UNAUTHORIZED, UNAUTHORIZED_MESSAGE, hint=UNAUTHORIZED_HINT
            )

        self._check_state(row, endpoint_role)

        if not verify_secret(str(row["secret_hash"]), candidate):
            raise CogLinkError(
                ErrorCode.E_AUTH_UNAUTHORIZED, UNAUTHORIZED_MESSAGE, hint=UNAUTHORIZED_HINT
            )

        principal_id = str(row["principal_id"])
        await self._touch(principal_id, register)
        return Principal(
            principal_id=principal_id,
            role=endpoint_role,
            entity_id=register.entity_id,
            capabilities=tuple(register.capabilities),
        )

    @staticmethod
    def _check_state(row: sqlite3.Row, endpoint_role: WsRole) -> None:
        """状态判定：`reenroll_required_at` → `purged_at`/`enabled`，先于 secret（S22）。

        `role=client` 没有「作废」「淘汰」两种终态（`05` §3.1.2 只对被控端定义），
        被禁用的控制端凭据一律按认证失败处理，不泄露它曾存在过。
        """
        if endpoint_role is not WsRole.EDGE:
            if not int(row["enabled"]):
                raise CogLinkError(
                    ErrorCode.E_AUTH_UNAUTHORIZED, UNAUTHORIZED_MESSAGE, hint=UNAUTHORIZED_HINT
                )
            return

        if row["reenroll_required_at"] is not None:
            raise CogLinkError(
                ErrorCode.E_DEVICE_RESET,
                DEVICE_RESET_MESSAGE,
                hint=DEVICE_RESET_HINT,
                details={"reenroll": True, "next_action": "reenroll"},
            )
        if row["purged_at"] is not None or not int(row["enabled"]):
            raise CogLinkError(
                ErrorCode.E_DEVICE_EVICTED,
                DEVICE_EVICTED_MESSAGE,
                hint=DEVICE_EVICTED_HINT,
                details={"next_action": "contact_vendor"},
            )

    async def touch(self, principal_id: str) -> None:
        """只刷新 `last_seen_at`（心跳用）。

        `11` §3.2 的列注释是「每次 WS 注册**与心跳**刷新」，配额淘汰与清理都按这一列排序。
        漏了心跳，一条挂了两天的长连接在库里就停留在注册时刻，下一次 enroll 会把它当成
        「最久未连」的那台淘汰掉——S23 要挡的正是这种误伤。
        """
        await self._writer.execute(
            "UPDATE principal SET last_seen_at = ? WHERE principal_id = ?",
            (utc_now_rfc3339(), principal_id),
        )

    async def _touch(self, principal_id: str, register: RegisterMessage) -> None:
        """刷新 `last_seen_at` 与自报能力（`11` §3.2 的列注释）。"""
        await self._writer.execute(
            "UPDATE principal SET last_seen_at = ?, capabilities_json = ?,"
            " client_version = COALESCE(?, client_version) WHERE principal_id = ?",
            (
                utc_now_rfc3339(),
                json.dumps(list(register.capabilities), ensure_ascii=False),
                register.client_version,
                principal_id,
            ),
        )
