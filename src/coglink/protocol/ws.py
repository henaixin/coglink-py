"""WS 协议的消息类型与信封模型（`05` §一、§二、§3.1）。

本轮只有 `register` / `registered` / `ping` / `pong` / `error` 五类允许有处理逻辑（见
`specs/R1-P0P1.md` §3）；其余九类只在此处作为枚举值与模型骨架存在，处理逻辑属 R2。
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from coglink.protocol.errors import ErrorObject

#: `05` §3.3：center 只接受 `protocol=1`，其他值返回 E_PROTOCOL_VERSION 并关闭连接。
PROTOCOL_VERSION = 1

#: `05` §一.7：普通消息上限 1 MiB。
MAX_MESSAGE_BYTES = 1024 * 1024

#: `05` §一.7：`result` 中输出正文最多 64 KiB，超出部分落文件并回 `output_file`。
MAX_RESULT_OUTPUT_BYTES = 64 * 1024


class WsMessageType(StrEnum):
    """`05` §二 的 13 行；`ping` 与 `pong` 同行，故为 14 个取值。"""

    REGISTER = "register"
    REGISTERED = "registered"
    PEERS = "peers"
    PEERS_UPDATE = "peers_update"
    PING = "ping"
    PONG = "pong"
    CONNECT_REQUEST = "connect_request"
    CONNECT_RESPONSE = "connect_response"
    CONN_CLOSE = "conn_close"
    TASK = "task"
    PROGRESS = "progress"
    CONTROL = "control"
    RESULT = "result"
    ERROR = "error"


class WsRole(StrEnum):
    """`05` §3.1：注册角色。凭据与角色严格绑定，交叉使用一律 401。"""

    CLIENT = "client"
    EDGE = "edge"


class TaskOutcome(StrEnum):
    """`03` §1.3 与 `11` §3.2 的 `task.outcome` 取值。"""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    NOT_EXECUTED = "not_executed"
    UNKNOWN = "unknown"
    BUSY = "busy"
    CANCELLED = "cancelled"


class ControlOp(StrEnum):
    """`05` §二：`control` 目前只有取消。"""

    CANCEL = "cancel"


class WsMessage(BaseModel):
    """所有消息的公共信封：`type` + `request_id`（`05` §一.4）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: WsMessageType
    request_id: str


class RegisterMessage(WsMessage):
    """`05` §3.2 注册。`secret` 用 SecretStr，禁止进日志与 repr。"""

    type: WsMessageType = WsMessageType.REGISTER
    role: WsRole
    entity_id: str
    secret: SecretStr
    protocol: int = PROTOCOL_VERSION
    capabilities: list[str] = Field(default_factory=list)
    client_version: str | None = None
    ts: str | None = None


class RegisteredMessage(WsMessage):
    """注册结果。失败时为 `ok=false` + `error`。"""

    type: WsMessageType = WsMessageType.REGISTERED
    ok: bool
    protocol: int
    server_time: str
    heartbeat_interval_ms: int | None = None
    error: ErrorObject | None = None


class PingMessage(WsMessage):
    type: WsMessageType = WsMessageType.PING
    ts: str


class PongMessage(WsMessage):
    type: WsMessageType = WsMessageType.PONG
    ts: str


class ErrorMessage(WsMessage):
    """`type=error` 帧，`error` 字段放统一错误对象（`03` §1.2）。"""

    type: WsMessageType = WsMessageType.ERROR
    error: ErrorObject


class PeersMessage(WsMessage):
    """骨架（R2 实做）。"""

    type: WsMessageType = WsMessageType.PEERS
    devices: list[dict[str, object]]


class PeersUpdateMessage(WsMessage):
    """骨架（R2 实做）。"""

    type: WsMessageType = WsMessageType.PEERS_UPDATE
    devices: list[dict[str, object]]


class ConnectRequestMessage(WsMessage):
    """骨架（R2 实做）。会话密码用 SecretStr，center 不落库、不写日志、不回显。"""

    type: WsMessageType = WsMessageType.CONNECT_REQUEST
    conn_id: str
    device_id: str
    password: SecretStr
    purpose: str


class ConnectResponseMessage(WsMessage):
    """骨架（R2 实做）。"""

    type: WsMessageType = WsMessageType.CONNECT_RESPONSE
    conn_id: str
    ok: bool
    error: ErrorObject | None = None


class ConnCloseMessage(WsMessage):
    """骨架（R2 实做）。"""

    type: WsMessageType = WsMessageType.CONN_CLOSE
    conn_id: str
    reason: str


class TaskMessage(WsMessage):
    """骨架（R2 实做）。三个时间参数只有 heartbeat/deadline/stale_ttl（`03` §1.4）。"""

    type: WsMessageType = WsMessageType.TASK
    task_id: str
    conn_id: str
    action: str
    params: dict[str, object]
    heartbeat_interval_ms: int
    deadline_ms: int
    stale_ttl_ms: int


class ProgressMessage(WsMessage):
    """骨架（R2 实做）。"""

    type: WsMessageType = WsMessageType.PROGRESS
    task_id: str
    phase: str
    elapsed_ms: int
    output: str | None = None


class ControlMessage(WsMessage):
    """骨架（R2 实做）。"""

    type: WsMessageType = WsMessageType.CONTROL
    task_id: str
    op: ControlOp


class ResultMessage(WsMessage):
    """骨架（R2 实做）。`outcome` 决定是否允许系统自动重试。"""

    type: WsMessageType = WsMessageType.RESULT
    task_id: str
    outcome: TaskOutcome
    data: dict[str, object] | None = None
    error: ErrorObject | None = None
