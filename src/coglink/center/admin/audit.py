"""管理操作审计与写接口幂等（`04` §7.4/§7.5、`06` §「所有写接口支持 `Idempotency-Key`」）。

两张表都在 `admin.db`（`11` §3.1）：`admin_audit` 留痕、`admin_idempotency` 缓存重放结果。
两件都只碰 admin 库，不跨库——`04` §八.1「admin 只能调用两面的应用服务，不直接读对方的表」
在我们这里的落法是：身份表的写由 forward 面负责，审计与幂等落在 admin 面。

审计要点（`04` §7.5 末段）：操作者、目标 `device_code`、原因、影响条数、来源 IP。
`detail_json` 只放这些字段与 `older_than_days`/`dry_run` 之类的判定输入，
**不放** `device_secret`、不放请求体原文（S20 只允许 `device_code` 出现在对外输出里）。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import timedelta

from coglink.center.admin.auth import AdminPrincipal
from coglink.common.credentials import fingerprint_secret
from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.ids import new_ulid
from coglink.common.log import get_logger
from coglink.common.redact import sanitize
from coglink.common.time import parse_rfc3339, to_rfc3339, utc_now, utc_now_rfc3339
from coglink.protocol.errors import ErrorCode

logger = get_logger(__name__)

__all__ = [
    "ACTION_AUDIT_QUERY",
    "ACTION_CLIENT_CREATE",
    "ACTION_CLIENT_DELETE",
    "ACTION_CLIENT_UPDATE",
    "ACTION_CONNECTION_CLOSE",
    "ACTION_ENROLL_TOKEN_CREATE",
    "ACTION_ENROLL_TOKEN_REVOKE",
    "ACTION_KB_APPLY",
    "ACTION_KB_DRAFT_DELETE",
    "ACTION_KB_DRAFT_PUT",
    "ACTION_KB_NODE_CREATE",
    "ACTION_KB_NODE_DISABLE",
    "ACTION_KB_RELEASE",
    "ACTION_KB_REVIEW",
    "ACTION_LOGIN_FAILED",
    "ACTION_LOGIN_SUCCEEDED",
    "ACTION_LOGOUT",
    "ACTION_PURGE",
    "ACTION_RESET",
    "ACTION_RESTORE",
    "ACTION_TASK_CANCEL",
    "ACTION_TOKEN_CREATE",
    "ACTION_TOKEN_REVOKE",
    "AdminAudit",
    "IdempotencyStore",
    "IDEMPOTENCY_HEADER",
    "REQUEST_HASH_LENGTH",
    "RESOURCE_ADMIN_AUDIT",
    "RESOURCE_ADMIN_CONNECTION",
    "RESOURCE_ADMIN_SESSION",
    "RESOURCE_ADMIN_TASK",
    "RESOURCE_ADMIN_TOKEN",
    "RESOURCE_CLIENT",
    "RESOURCE_EDGE_DEVICE",
    "RESOURCE_ENROLL_TOKEN",
    "RESOURCE_KB_DRAFT",
    "RESOURCE_KB_NODE",
    "RESOURCE_KB_RELEASE",
    "RESOURCE_KB_SUBMISSION",
]

#: 审计 `action` 的取值。`04` 只给了中文动作名，没有给编码；这里取 `<resource>.<verb>` 形式，
#: 与页面上的「设备重置 / 清理 / 恢复」一一对应（口径记在 `IMPLEMENTATION-NOTES.md`）。
ACTION_RESET = "edge.device.reset"
ACTION_RESTORE = "edge.device.restore"
ACTION_PURGE = "edge.device.purge"

#: P4-01 的认证审计动作。登录失败是必写场景（`specs/R4-P4.md` 注 10）。
ACTION_LOGIN_FAILED = "auth.login.failed"
ACTION_LOGIN_SUCCEEDED = "auth.login.succeeded"
ACTION_LOGOUT = "auth.logout"
ACTION_TOKEN_CREATE = "admin.token.create"
ACTION_TOKEN_REVOKE = "admin.token.revoke"
#: 审计查询自身也要留痕（注 10 的必写场景）。
ACTION_AUDIT_QUERY = "admin.audit.query"

#: P4-02 的任务取消与连接断开。两者都是 operator 可调、必须留痕的写操作。
ACTION_TASK_CANCEL = "admin.task.cancel"
ACTION_CONNECTION_CLOSE = "admin.connection.close"

#: P4-04 的知识库写操作（`04` §7.3 KB 段）。审核/apply-to-draft 是 operator 可调，
#: 草稿编辑/发布/节点管理仅 admin；动作名按 `<resource>.<verb>` 口径。
ACTION_KB_DRAFT_PUT = "admin.kb.draft.put"
ACTION_KB_DRAFT_DELETE = "admin.kb.draft.delete"
ACTION_KB_RELEASE = "admin.kb.release"
ACTION_KB_REVIEW = "admin.kb.submission.review"
ACTION_KB_APPLY = "admin.kb.submission.apply"
ACTION_KB_NODE_CREATE = "admin.kb.node.create"
ACTION_KB_NODE_DISABLE = "admin.kb.node.disable"

#: R22：客户端身份与节点管理。创建=签发一次性激活码；更新=改名/启停；删除=移除身份。
ACTION_CLIENT_CREATE = "admin.client.create"
ACTION_CLIENT_UPDATE = "admin.client.update"
ACTION_CLIENT_DELETE = "admin.client.delete"

#: R20：登记令牌批次的签发与吊销（`04` §7.3/§7.5）。两者都只允许 admin。
ACTION_ENROLL_TOKEN_CREATE = "edge.enroll_token.create"
ACTION_ENROLL_TOKEN_REVOKE = "edge.enroll_token.revoke"

RESOURCE_EDGE_DEVICE = "edge_device"
RESOURCE_ENROLL_TOKEN = "edge_enroll_token"
RESOURCE_ADMIN_SESSION = "admin_session"
RESOURCE_ADMIN_TOKEN = "admin_token"
RESOURCE_ADMIN_TASK = "admin_task"
RESOURCE_ADMIN_CONNECTION = "admin_connection"
RESOURCE_KB_DRAFT = "kb_draft"
RESOURCE_KB_RELEASE = "kb_release"
RESOURCE_KB_SUBMISSION = "kb_submission"
RESOURCE_KB_NODE = "kb_node"
RESOURCE_CLIENT = "client"
RESOURCE_ADMIN_AUDIT = "admin_audit"

#: `04` §7.5 写接口支持 `Idempotency-Key`（头名按 RFC 惯例，文档只给了名字没给大小写变体）。
IDEMPOTENCY_HEADER = "Idempotency-Key"

#: 幂等记录的存活时间。`04` 没给 TTL，取 24 小时：足够覆盖客户端的重试窗口，
#: 又不至于让键永久占着表（`admin_idempotency.expires_at` 就是为这件事而存在）。
IDEMPOTENCY_TTL_HOURS = 24

REQUEST_HASH_LENGTH = 64


def request_fingerprint(body: object) -> str:
    """请求体的指纹：同一个 `Idempotency-Key` 配不同请求体必须被识别出来（否则会返回错的缓存）。"""
    canonical = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _audit_detail(
    detail: dict[str, object], *, resource_id: str | None, ip: str | None, request_id: str
) -> dict[str, object]:
    """注 10：`detail_json` 至少含 `reason`、`target`、`source_ip`、`request_id`。

    调用方给的字段优先（例如真实 reason），缺省项补空值；最后整体过 `sanitize`，
    键名敏感与文本内联凭据两条都拦。
    """
    merged: dict[str, object] = {
        "reason": None,
        "target": resource_id,
        "source_ip": ip,
        "request_id": request_id,
    }
    merged.update(detail)
    return sanitize(merged)


class AdminAudit:
    """写 `admin_audit`。失败一律上抛——审计写不进去时，这个写操作不能当成功。"""

    def __init__(self, writer: SingleWriter) -> None:
        self._writer = writer

    def insert(
        self,
        conn: sqlite3.Connection,
        *,
        actor_type: str,
        actor_id: str,
        action: str,
        request_id: str,
        ip: str | None,
        result: str,
        resource_type: str,
        resource_id: str | None,
        detail: dict[str, object],
        error_code: str | None = None,
    ) -> None:
        """同步写法，供业务事务内联调用（S5：审计与业务写同一事务）。

        `detail` 先过 `sanitize`：按值脱敏，`Bearer …`、`token=`、`password=` 都会被抹掉。
        """
        conn.execute(
            "INSERT INTO admin_audit (audit_id, actor_type, actor_id, action, resource_type,"
            " resource_id, request_id, ip, result, error_code, detail_json, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                new_ulid(),
                actor_type,
                actor_id,
                action,
                resource_type,
                resource_id,
                request_id,
                ip,
                result,
                error_code,
                json.dumps(
                    _audit_detail(detail, resource_id=resource_id, ip=ip, request_id=request_id),
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                utc_now_rfc3339(),
            ),
        )
        # 审计表是给「事后追责」用的，日志是给「当场排障」用的：两处都要有。
        # 成功与失败共用这一个出口（失败路径同样调 `record`，只是 `result='error'`）。
        logger.info(
            "管理操作已留痕",
            request_id=request_id,
            code=error_code,
            action=action,
            result=result,
            resource_id=resource_id,
        )

    async def record(
        self,
        *,
        action: str,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
        result: str,
        resource_id: str | None,
        detail: dict[str, object],
        error_code: str | None = None,
        resource_type: str = RESOURCE_EDGE_DEVICE,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        """写一条审计。

        `conn` 传入时在该连接上同步写（调用方负责把它放在业务事务里，S5：同一事务）；
        不传时沿用独立的单写者事务，供跨库路径在业务事务提交前调用。
        """
        if conn is not None:
            self.insert(
                conn,
                actor_type=actor.actor_type,
                actor_id=actor.token_id,
                action=action,
                request_id=request_id,
                ip=ip,
                result=result,
                resource_type=resource_type,
                resource_id=resource_id,
                detail=detail,
                error_code=error_code,
            )
            return
        await self._writer.execute(
            "INSERT INTO admin_audit (audit_id, actor_type, actor_id, action, resource_type,"
            " resource_id, request_id, ip, result, error_code, detail_json, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                new_ulid(),
                actor.actor_type,
                actor.token_id,
                action,
                resource_type,
                resource_id,
                request_id,
                ip,
                result,
                error_code,
                json.dumps(
                    _audit_detail(detail, resource_id=resource_id, ip=ip, request_id=request_id),
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                utc_now_rfc3339(),
            ),
        )
        logger.info(
            "管理操作已留痕",
            request_id=request_id,
            code=error_code,
            action=action,
            result=result,
            resource_id=resource_id,
        )


@dataclass(frozen=True, slots=True)
class IdempotentResult:
    status_code: int
    body: dict[str, object]


class IdempotencyStore:
    """`admin_idempotency` 的读写。键只存指纹，明文键不进库（与令牌同口径）。"""

    def __init__(self, writer: SingleWriter, *, ttl_hours: int = IDEMPOTENCY_TTL_HOURS) -> None:
        self._writer = writer
        self._ttl_hours = ttl_hours

    async def lookup(self, key: str, *, scope: str, request_hash: str) -> IdempotentResult | None:
        """命中未过期记录则返回缓存结果；同键不同请求体抛 `E_IDEMPOTENCY_CONFLICT`。"""
        row = await self._writer.fetch_one(
            "SELECT scope, request_hash, status_code, response_json, expires_at"
            " FROM admin_idempotency WHERE key_hash = ?",
            (fingerprint_secret(key),),
        )
        if row is None:
            return None
        if parse_rfc3339(str(row["expires_at"])) <= utc_now():
            return None
        if str(row["scope"]) != scope or str(row["request_hash"]) != request_hash:
            raise CogLinkError(
                ErrorCode.E_IDEMPOTENCY_CONFLICT,
                "该 Idempotency-Key 已用于不同的请求",
                hint="重放必须使用与首次完全相同的请求体；要换参数请换一个键",
            )
        body = json.loads(str(row["response_json"]))
        if not isinstance(body, dict):  # pragma: no cover - 只可能由人为改库造成
            return None
        return IdempotentResult(status_code=int(row["status_code"]), body=body)

    async def save(
        self, key: str, *, scope: str, request_hash: str, status_code: int, body: dict[str, object]
    ) -> None:
        now = utc_now()
        await self._writer.execute(
            "INSERT OR REPLACE INTO admin_idempotency (key_hash, scope, request_hash,"
            " status_code, response_json, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                fingerprint_secret(key),
                scope,
                request_hash,
                status_code,
                json.dumps(body, ensure_ascii=False, sort_keys=True),
                to_rfc3339(now),
                to_rfc3339(now + timedelta(hours=self._ttl_hours)),
            ),
        )
