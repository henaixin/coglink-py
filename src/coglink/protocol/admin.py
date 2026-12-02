"""Admin 设备身份端点的线上模型（`04` §7.3/§7.5，`11` §6.5/§6.6）。

纯模型、无处理逻辑：入参校验在这里（`older_than_days >= 1`、`reason` 必填），
落库与判定在 `center.admin.identity`。

`state` 是**推导值，不是列**（`11` §6.6）：`purged_at` → `reenroll_required_at` → `enabled`
的先后顺序就是 `05` §3.3 的判定顺序，实现里不得新增第四个字段来表达它。
"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

__all__ = [
    "AdminLoginRequest",
    "AdminRole",
    "AdminTokenCreateRequest",
    "ClientCreateRequest",
    "ClientUpdateRequest",
    "DeviceResetRequest",
    "DeviceResetResponse",
    "DeviceRestoreResponse",
    "DeviceState",
    "DraftFileDeleteRequest",
    "DraftFilePutRequest",
    "PurgeAffected",
    "PurgeRequest",
    "PurgeResponse",
    "RESET_NOTE",
    "SubmissionReviewRequest",
]

#: 原因字段的长度上限：审计要留得住一句话，又不能让 detail 撑爆审计表。
MAX_REASON_LENGTH = 500


#: `04` §7.4 的三个角色；`11` §3.1 的 `admin_user.role` / `admin_token.role` 同值域。
class AdminRole(StrEnum):
    VIEWER = "viewer"
    OPERATOR = "operator"
    ADMIN = "admin"


#: `11` §6.5 的响应里那句 note 逐字照抄——现场靠它理解「下次注册会怎样」。
RESET_NOTE = "该设备下次注册将收到 E_DEVICE_RESET；重新申领后生成新设备码，本记录标记 superseded_by"

#: `05` §3.1.2(3)：restore 保留原 `device_secret`，所以设备不需要重装。
RESTORE_NOTE = (
    "已清空 enabled/purged_at/purge_reason/reenroll_required_at；原 device_secret 仍然有效"
)


class DeviceState(StrEnum):
    """`11` §6.6：`state` 的四个取值，按文档给出的推导顺序排列。"""

    ACTIVE = "active"
    RESET_REQUIRED = "reset_required"
    DISABLED = "disabled"
    PURGED = "purged"


class DeviceResetRequest(BaseModel):
    """`11` §6.5：`{"reason": "..."}`。空原因按 `E_INVALID_PARAMS` 拒绝（`04` §7.5 第 3 条）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reason: str = Field(min_length=1, max_length=MAX_REASON_LENGTH)


class DeviceResetResponse(BaseModel):
    """`11` §6.5 的回执，字段与顺序照抄。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    device_id: str
    device_code: str
    reenroll_required_at: str
    ws_disconnected: bool
    note: str = RESET_NOTE

    def to_wire(self) -> dict[str, object]:
        return self.model_dump(mode="json", exclude_none=True)


class DeviceRestoreResponse(BaseModel):
    """`restore` 的回执。

    `11` 只给了 `reset` 与 `purge` 的样例，没有 `restore` 的形状；这里取最小实现
    （`device_id` + `device_code` + 恢复后的 `state` + note），记在 `IMPLEMENTATION-NOTES.md`。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    device_id: str
    device_code: str
    state: DeviceState
    note: str = RESTORE_NOTE

    def to_wire(self) -> dict[str, object]:
        return self.model_dump(mode="json", exclude_none=True)


class PurgeRequest(BaseModel):
    """`11` §6.6 的清理请求。

    四个取值不是随便定的：
    - `older_than_days >= 1`：不接受「清全部」，没有时间条件就不给执行；
    - `state` 默认只清 `active`：想清 `disabled`/`reset_required` 必须显式传；
    - `dry_run` 默认 `true`：文档要求「先看清单再执行」，缺省值只能落在安全的一侧；
    - `cursor`：`11` §6.6 的响应给了 `next_cursor`，但没写它从哪里传回来。这里作为可选请求
      字段接收（口径记在 `IMPLEMENTATION-NOTES.md`），值就是上一页最后一台的 `device_id`。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    older_than_days: int = Field(ge=1)
    state: list[DeviceState] = Field(default_factory=lambda: [DeviceState.ACTIVE], min_length=1)
    reason: str = Field(min_length=1, max_length=MAX_REASON_LENGTH)
    dry_run: bool = True
    cursor: str | None = Field(default=None, max_length=64)


class PurgeAffected(BaseModel):
    """`11` §6.6 的 `affected` 项：页面直接显示 `days_since_seen`，不让人自己减日期。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    device_code: str
    last_seen_at: str | None
    days_since_seen: int


class PurgeResponse(BaseModel):
    """清理回执。`purged` 只在 `dry_run=false` 时出现，`matched` 无论是否 dry_run 都给。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    dry_run: bool
    matched: int
    affected: list[PurgeAffected] = Field(default_factory=list)
    skipped_online: int = 0
    purged: int | None = None
    truncated: bool = False
    next_cursor: str | None = None

    def to_wire(self) -> dict[str, object]:
        """`11` §6.6 的样例里 `last_seen_at` 与 `next_cursor` 都显式给 `null`，不能按 `exclude_none`
        抹掉；只有 `purged` 是「`dry_run=false` 才出现」的字段，未执行时整键不出现。"""
        payload = self.model_dump(mode="json")
        if self.purged is None:
            payload.pop("purged", None)
        return payload


class AdminLoginRequest(BaseModel):
    """`POST /api/v1/admin/session` 的请求体（`04` §7.1）。

    `max_length` 只防超大输入；真正的强度校验在 argon2 校验里，不在这里泄露规则。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=1024)


class AdminTokenCreateRequest(BaseModel):
    """`POST /api/v1/admin/tokens`；`role` 只能是 `11` §3.1 的三个角色。

    `ttl_days` 缺省时取 `security.admin_token_ttl_days`（注 5）。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=128)
    role: AdminRole = AdminRole.VIEWER
    ttl_days: int | None = Field(default=None, ge=1, le=3650)


class DraftFilePutRequest(BaseModel):
    """`PUT /admin/kb/draft/files/{path}` 的请求体。

    `content` 与 `content_base64` 必须二选一；`expected_revision` 防止覆盖别人
    已经写入的草稿版本。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    content: str | None = None
    content_base64: str | None = None
    expected_revision: int = Field(ge=1)

    @model_validator(mode="after")
    def _exactly_one_content(self) -> DraftFilePutRequest:
        if (self.content is None) == (self.content_base64 is None):
            raise ValueError("content 与 content_base64 必须且只能给一个")
        return self


class DraftFileDeleteRequest(BaseModel):
    """`DELETE /admin/kb/draft/files/{path}` 的 body（也可用同名 query 参数）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    expected_revision: int = Field(ge=1)


class ClientCreateRequest(BaseModel):
    """`POST /api/v1/admin/clients`：签发一次性客户端激活码。

    这里**不直接生成 token**：管理员只发 code，终端兑换后才拿到 `node_id` + `client_token`。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=128)
    ttl_hours: int = Field(default=24, ge=1, le=168)


class ClientUpdateRequest(BaseModel):
    """`PUT /api/v1/admin/clients/{node_id}`：改名或启停，至少给一个字段。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str | None = Field(default=None, min_length=1, max_length=128)
    enabled: bool | None = None

    @model_validator(mode="after")
    def _at_least_one(self) -> ClientUpdateRequest:
        if self.name is None and self.enabled is None:
            raise ValueError("name 与 enabled 至少给一个")
        return self


class SubmissionReviewRequest(BaseModel):
    """`POST /admin/kb/submissions/{id}/review` 的请求体。

    `stage=true` 且 `status=accepted` 时，审核通过后立即把内容并入当前待发布草稿；
    页面上的“接受并加入待发布”就走这个分支。默认 false 保持既有 API 语义。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["accepted", "rejected"]
    comment: str | None = Field(default=None, max_length=2000)
    stage: bool = False
