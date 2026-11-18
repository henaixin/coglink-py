"""center 侧任务状态机与持久化（P2-02；`11` §3.2 / §4.1、`05` §四/§五）。

只在 R1 已建好的 `task` / `task_event` / `task_output` 三张表上跑状态机：不新增迁移、
不加列、不加索引。所有写都经 `SingleWriter`，因此 100 并发下也不会 `database is locked`。

四种帧的方向（`05` §二）：
- `task` / `control` 来自 `role=client`，center 落库后转发给 `role=edge`；
- `progress` / `result` 来自 `role=edge`，center 落库后转发给 `role=client`。

状态机严格按 `11` §4.1 的图迁移；终态只写一次，迟到结果只记 `late_result` 事件。
`E_TASK_UNKNOWN` → `timeout_unknown`，`RETRYABLE` 为 False，永不自动重试。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import timedelta
from typing import Final
from urllib.parse import urlsplit

from fastapi import WebSocket
from pydantic import BaseModel, ValidationError

from coglink.center.forward.auth import Principal
from coglink.center.forward.hub import send_frame
from coglink.center.forward.registry import SESSION_READY, ConnectionRegistry
from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.ids import new_ulid
from coglink.common.log import get_logger
from coglink.common.redact import sanitize
from coglink.common.time import to_rfc3339, utc_now, utc_now_rfc3339
from coglink.protocol.errors import ErrorCode
from coglink.protocol.ws import (
    ControlMessage,
    ProgressMessage,
    ResultMessage,
    TaskMessage,
    TaskOutcome,
    WsRole,
)

logger = get_logger(__name__)

#: §5 第 4 条 / §2 注 6：`E_TTL_EXCEED` 的上限 = `tasks.deadline_ms` 默认值
#: **1800000 ms（30 分钟）**，即「默认值同时是上限」。写成常量，不新增配置键。
MAX_DEADLINE_MS: Final = 1_800_000

#: 已实现的 action。它们都是 `ljb_call` 的 action，不是新工具；其余 action 仍在入口明确失败。
SUPPORTED_ACTIONS: Final = frozenset(
    {
        "tcp_probe",
        "exec",
        "ssh_exec",
        "http_request",
        "crip_call",
        "crip_scan",
        "serial_exec",
    }
)

#: `11` §2.2 的 `output_head_bytes` / `output_tail_bytes` 默认值（32768）。
#: center 只保存审计用的首尾与 MD5，不保存完整正文（`11` §8.1）。
OUTPUT_HEAD_BYTES: Final = 32 * 1024
OUTPUT_TAIL_BYTES: Final = 32 * 1024

#: `11` §4.1 八个 status 里的五个终态；终态不可再迁移。
TERMINAL_STATUSES: Final = frozenset(
    {"succeeded", "failed", "timeout_not_started", "timeout_unknown", "cancelled"}
)

#: `result.outcome` → (`task.status`, `task.outcome`)。`05` §4.4 / `11` §4.1。
_STATUS_BY_OUTCOME: Final[dict[TaskOutcome, tuple[str, str]]] = {
    TaskOutcome.SUCCEEDED: ("succeeded", "succeeded"),
    TaskOutcome.FAILED: ("failed", "failed"),
    TaskOutcome.NOT_EXECUTED: ("failed", "not_executed"),
    TaskOutcome.UNKNOWN: ("timeout_unknown", "unknown"),
    TaskOutcome.BUSY: ("failed", "busy"),
    TaskOutcome.CANCELLED: ("cancelled", "cancelled"),
}


def _canonical_json(value: object) -> str:
    """规范 JSON：key 排序、无多余空白，MD5 与落库共用同一份字节（`11` §一）。"""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _md5(data: bytes) -> str:
    """`11` §一：统一 MD5，32 字符小写 hex，用于完整性校验/去重，不用于签名。"""
    return hashlib.md5(data).hexdigest()


def _as_int(value: object) -> int | None:
    """从 `result.data` 里取整数列；`bool` 不是合法整数，非整数一律留空。"""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _field_of(exc: ValidationError) -> str:
    errors = exc.errors()
    if not errors:
        return "<frame>"
    return ".".join(str(part) for part in errors[0].get("loc", ())) or "<frame>"


def _validate_crip_auth(params: dict[str, object], action: str) -> None:
    """`crip_call` / `crip_scan` 共用的连接参数：base_url + 账号密码。"""
    base_url = params.get("base_url")
    if not isinstance(base_url, str) or not base_url.strip():
        raise _invalid("task", "params.base_url", f"{action} 缺少 base_url")
    parsed = urlsplit(base_url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise _invalid(
            "task", "params.base_url", f"{action} 的 base_url 只允许 http/https 且必须有主机名"
        )
    for name in ("username", "password"):
        value = params.get(name)
        if not isinstance(value, str) or not value.strip():
            raise _invalid("task", f"params.{name}", f"{action} 缺少 {name}")


def _invalid(message_type: str, field: str, text: str) -> CogLinkError:
    """帧形状/参数不合法：`details` 同时带 `type` 与 `field`（`05` §一.5 不静默忽略）。

    `type` 沿用 R1 的 `E_INVALID_PARAMS` 细节口径：`tests/contract/test_ws_register.py`
    对「已知但本轮不处理」的帧断言 `details.type == <帧类型>`，这里保留同一字段，
    不改动、不放宽那条 R1 断言。
    """
    return CogLinkError(
        ErrorCode.E_INVALID_PARAMS,
        text,
        details={"type": message_type, "field": field},
    )


class TaskManager:
    """任务状态机 + 持久化。进程内只依赖 `SingleWriter` 与 `ConnectionRegistry`。"""

    def __init__(self, writer: SingleWriter, registry: ConnectionRegistry) -> None:
        self._writer = writer
        self._registry = registry

    # ---------------------------------------------------------------- 下发

    async def on_task(
        self, principal: Principal, payload: dict[str, object], request_id: str
    ) -> None:
        """`task`（client → center → edge）：校验 → 落库 → 转发。"""
        try:
            message = TaskMessage.model_validate(payload)
        except ValidationError as exc:
            field = _field_of(exc)
            raise _invalid("task", field, f"字段不合法：{field}") from exc

        self._validate_task(message)

        session = self._registry.session_for(message.conn_id)
        if session is None or session.owner != principal.entity_id:
            # 下发前失败：可重试、绝不 unknown。写一行 `timeout_not_started` 监察记录，
            # `status` 是结局、`error_code` 是原因，二者允许不一致（§5 第 10 条）。
            code = ErrorCode.E_TASK_NOT_STARTED
            device_id = "" if session is None else session.device_id
            await self._insert_not_started(message, principal.entity_id, device_id, code)
            raise CogLinkError(code, "会话不存在或属于其他控制端，任务未下发")

        if session.state != SESSION_READY:
            code = ErrorCode.E_SESSION_EXPIRED
            await self._insert_not_started(message, principal.entity_id, session.device_id, code)
            raise CogLinkError(code, "会话已失效，任务未下发")

        if not self._registry.has_role_connection(session.device_id, role=WsRole.EDGE):
            # 会话本身还是 ready，但对端 edge 的连接没了（掉线）——这是 `E_DEVICE_OFFLINE`
            # 而不是会话失效；两者都 `retryable=true`，但原因不同，不能混成一个码。
            code = ErrorCode.E_DEVICE_OFFLINE
            await self._insert_not_started(message, principal.entity_id, session.device_id, code)
            raise CogLinkError(code, "设备当前不在线，任务未下发")

        # 「发送前写库」：先把 task 行与 dispatched 事件落库，再转发给 edge。
        # 结果即使比登记还快回来，也不会出现「结果早于任务行」（`05` §五 的同一口径）。
        await self.create_dispatched(
            message, client_id=principal.entity_id, device_id=session.device_id
        )
        await self._send(session.edge_ws, message)

    def _validate_task(self, message: TaskMessage) -> None:
        """TTL 上限、已实现的 action 与其参数校验；失败均在落库之前。"""
        if message.deadline_ms > MAX_DEADLINE_MS:
            raise CogLinkError(
                ErrorCode.E_TTL_EXCEED,
                f"deadline_ms 超过上限 {MAX_DEADLINE_MS}，任务不下发",
            )
        if message.deadline_ms <= 0:
            raise _invalid("task", "deadline_ms", "deadline_ms 必须为正整数")
        if message.action not in SUPPORTED_ACTIONS:
            raise _invalid("task", "action", f"本轮不支持的 action：{message.action}")
        if message.action == "tcp_probe":
            self._validate_probe_params(message.params)
        elif message.action == "exec":
            self._validate_exec_params(message.params)
        elif message.action == "ssh_exec":
            self._validate_ssh_params(message.params)
        elif message.action == "http_request":
            self._validate_http_params(message.params)
        elif message.action == "crip_call":
            self._validate_crip_call_params(message.params)
        elif message.action == "crip_scan":
            self._validate_crip_scan_params(message.params)
        elif message.action == "serial_exec":
            self._validate_serial_params(message.params)

    @staticmethod
    def _validate_exec_params(params: dict[str, object]) -> None:
        """R7：`exec` 的 `command` 必填非空；`timeout_ms` 越界由 edge 按上限截断。"""
        command = params.get("command")
        if not isinstance(command, str) or not command.strip():
            raise _invalid("task", "params.command", "exec 缺少 command")
        if "\x00" in command:
            raise _invalid("task", "params.command", "command 不能包含 NUL 字符")

    @staticmethod
    def _validate_ssh_params(params: dict[str, object]) -> None:
        """R7：`ssh_exec` 的必填项与鉴权二选一，在 center 入口先拦一轮。"""
        host = params.get("host")
        if not isinstance(host, str) or not host.strip():
            raise _invalid("task", "params.host", "ssh_exec 缺少 host")
        username = params.get("username")
        if not isinstance(username, str) or not username.strip():
            raise _invalid("task", "params.username", "ssh_exec 缺少 username")
        command = params.get("command")
        if not isinstance(command, str) or not command.strip():
            raise _invalid("task", "params.command", "ssh_exec 缺少 command")
        if "\x00" in command:
            raise _invalid("task", "params.command", "command 不能包含 NUL 字符")
        port = params.get("port")
        if port is not None and (
            not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535
        ):
            raise _invalid("task", "params.port", "ssh_exec 的 port 必须是 1..65535")
        timeout_ms = params.get("timeout_ms")
        if timeout_ms is not None and (
            not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or timeout_ms <= 0
        ):
            raise _invalid("task", "params.timeout_ms", "timeout_ms 必须为正整数")
        auth = params.get("auth")
        password = params.get("password")
        if password is not None:
            if not isinstance(password, str) or password == "":
                raise _invalid("task", "params.password", "password 必须是非空字符串")
            if "\x00" in password:
                raise _invalid("task", "params.password", "password 不能包含 NUL 字符")
            if auth is not None:
                raise _invalid("task", "params.password", "password 与 auth 不能同时提供")
        if auth is not None:
            if not isinstance(auth, dict):
                raise _invalid("task", "params.auth", "ssh_exec 的 auth 必须是对象")
            has_password = "password" in auth
            has_key = "private_key_path" in auth
            if has_password == has_key:
                raise _invalid(
                    "task",
                    "params.auth",
                    "auth 必须且只能提供 password 或 private_key_path 之一",
                )

    @staticmethod
    def _validate_http_params(params: dict[str, object]) -> None:
        """R7：`http_request` 只放行 http/https，且校验可选的形状。"""
        url = params.get("url")
        if not isinstance(url, str) or not url.strip():
            raise _invalid("task", "params.url", "http_request 缺少 url")
        parsed = urlsplit(url)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            raise _invalid("task", "params.url", "url 只允许 http/https 且必须有主机名")
        method = params.get("method")
        if method is not None and (not isinstance(method, str) or not method.strip()):
            raise _invalid("task", "params.method", "method 必须是非空字符串")
        headers = params.get("headers")
        if headers is not None and (
            not isinstance(headers, dict)
            or not all(
                isinstance(key, str) and isinstance(value, str) for key, value in headers.items()
            )
        ):
            raise _invalid("task", "params.headers", "headers 必须是字符串到字符串的对象")
        body = params.get("body")
        if body is not None and not isinstance(body, str):
            raise _invalid("task", "params.body", "body 必须是字符串")
        timeout_ms = params.get("timeout_ms")
        if timeout_ms is not None and (
            not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or timeout_ms <= 0
        ):
            raise _invalid("task", "params.timeout_ms", "timeout_ms 必须为正整数")
        tls_verify = params.get("tls_verify")
        if tls_verify is not None and not isinstance(tls_verify, bool):
            raise _invalid("task", "params.tls_verify", "tls_verify 必须是布尔值")

    @staticmethod
    def _validate_crip_call_params(params: dict[str, object]) -> None:
        """R13：`crip_call` 放行 login/call/upload/threshold/batch；写方法只做参数形状校验。"""
        _validate_crip_auth(params, "crip_call")
        op = params.get("op")
        if op not in ("login", "call", "upload", "threshold", "batch"):
            raise _invalid(
                "task",
                "params.op",
                "crip_call 的 op 必须是 login、call、upload、threshold 或 batch",
            )
        if op == "batch":
            items = params.get("items")
            if not isinstance(items, list):
                raise _invalid("task", "params.items", "batch 的 items 必须是数组")
            if not 1 <= len(items) <= 20:
                raise _invalid("task", "params.items", "batch 的 items 必须是 1..20 条")
            if params.get("confirmed") is not True:
                raise _invalid(
                    "task", "params.confirmed", "R1 需要确认：batch 必须带 confirmed=true"
                )
            for index, item in enumerate(items):
                number = index + 1
                if not isinstance(item, dict):
                    raise _invalid("task", "params.items", f"batch 第 {number} 条必须是对象")
                if "target" in item:
                    raise _invalid(
                        "task",
                        "params.items",
                        f"batch 第 {number} 条不允许 target（整批同端执行）",
                    )
                item_op = item.get("op")
                if item_op not in ("call", "threshold"):
                    raise _invalid(
                        "task",
                        "params.items",
                        f"batch 第 {number} 条的 op 只允许 call 或 threshold",
                    )
                if item_op == "threshold":
                    algorithm_id = item.get("algorithm_id")
                    if algorithm_id is None or isinstance(algorithm_id, bool):
                        raise _invalid(
                            "task",
                            "params.items",
                            f"batch 第 {number} 条的 threshold 必须带 algorithm_id",
                        )
                    patches = item.get("patches")
                    if not isinstance(patches, list) or not patches:
                        raise _invalid(
                            "task",
                            "params.items",
                            f"batch 第 {number} 条的 threshold 必须带非空 patches",
                        )
                    continue
                method = item.get("method", "GET")
                if not isinstance(method, str) or method.upper() not in {
                    "GET",
                    "POST",
                    "PUT",
                    "PATCH",
                    "DELETE",
                }:
                    raise _invalid(
                        "task",
                        "params.items",
                        f"batch 第 {number} 条的 method 必须是 GET/POST/PUT/PATCH/DELETE",
                    )
                path = item.get("path")
                if not isinstance(path, str) or not path.startswith("/"):
                    raise _invalid(
                        "task", "params.items", f"batch 第 {number} 条的 path 必须以 / 开头"
                    )
                if path.startswith("//") or ".." in path:
                    raise _invalid(
                        "task",
                        "params.items",
                        f"batch 第 {number} 条的 path 不能以 // 开头或包含 ..",
                    )
            return
        if op == "upload":
            local_path = params.get("local_path")
            source_url = params.get("source_url")
            if (local_path is None) == (source_url is None):
                raise _invalid(
                    "task",
                    "params.local_path",
                    "upload 的 local_path 与 source_url 必须二选一",
                )
            for key in ("local_path", "source_url"):
                value = params.get(key)
                if value is not None and (not isinstance(value, str) or not value.strip()):
                    raise _invalid("task", f"params.{key}", f"{key} 必须是非空字符串")
            if params.get("target") not in ("edge", "client"):
                raise _invalid(
                    "task", "params.target", "upload 必须显式指定 target：edge 或 client"
                )
            for key in ("upload_path", "merge_path"):
                value = params.get(key)
                if not isinstance(value, str) or not value.strip():
                    raise _invalid("task", f"params.{key}", f"upload 的 {key} 必填")
                if not value.startswith("/") or value.startswith("//") or ".." in value:
                    raise _invalid("task", f"params.{key}", f"{key} 必须是站内绝对路径")
            chunk_size_mb = params.get("chunk_size_mb")
            if chunk_size_mb is not None and (
                not isinstance(chunk_size_mb, int)
                or isinstance(chunk_size_mb, bool)
                or not 1 <= chunk_size_mb <= 32
            ):
                raise _invalid("task", "params.chunk_size_mb", "chunk_size_mb 必须在 1..32 之间")
            chunk_timeout_ms = params.get("chunk_timeout_ms")
            if chunk_timeout_ms is not None and (
                not isinstance(chunk_timeout_ms, int)
                or isinstance(chunk_timeout_ms, bool)
                or not 1 <= chunk_timeout_ms <= 120000
            ):
                raise _invalid(
                    "task",
                    "params.chunk_timeout_ms",
                    "chunk_timeout_ms 必须在 1..120000 之间",
                )
            return
        if op == "threshold":
            job_id = params.get("job_id")
            if not isinstance(job_id, str) or not job_id.strip():
                raise _invalid("task", "params.job_id", "threshold 缺少 job_id")
            algorithm_id = params.get("algorithm_id")
            if isinstance(algorithm_id, bool) or not isinstance(algorithm_id, (int, str)):
                raise _invalid("task", "params.algorithm_id", "threshold 的 algorithm_id 必填")
            if isinstance(algorithm_id, str) and not algorithm_id.strip():
                raise _invalid("task", "params.algorithm_id", "threshold 的 algorithm_id 不能为空")
            patches = params.get("patches")
            if not isinstance(patches, list) or not patches:
                raise _invalid("task", "params.patches", "threshold 的 patches 必须是非空数组")
            for item in patches:
                if not isinstance(item, dict):
                    raise _invalid("task", "params.patches", "patches 的每一项必须是对象")
                name = item.get("name")
                vals = item.get("vals")
                if not isinstance(name, str) or not name:
                    raise _invalid("task", "params.patches", "patches 的 name 必须是非空字符串")
                if not isinstance(vals, list):
                    raise _invalid("task", "params.patches", f"patches[{name}].vals 必须是数组")
            if params.get("target") not in ("edge", "client"):
                raise _invalid(
                    "task", "params.target", "threshold 必须显式指定 target：edge 或 client"
                )
            if params.get("confirmed") is not True:
                raise _invalid(
                    "task", "params.confirmed", "R1 需要确认：threshold 必须带 confirmed=true"
                )
            return
        method = params.get("method", "GET")
        if not isinstance(method, str) or method.upper() not in {
            "GET",
            "POST",
            "PUT",
            "PATCH",
            "DELETE",
        }:
            raise _invalid(
                "task", "params.method", "crip_call 的 method 必须是 GET/POST/PUT/PATCH/DELETE"
            )
        if method.upper() != "GET" and params.get("target") not in ("edge", "client"):
            raise _invalid("task", "params.target", "写方法必须显式指定 target：edge 或 client")
        if op == "call":
            path = params.get("path")
            if not isinstance(path, str) or not path.startswith("/"):
                raise _invalid("task", "params.path", "crip_call 的 path 必须以 / 开头")
            if path.startswith("//") or ".." in path:
                raise _invalid("task", "params.path", "crip_call 的 path 不能以 // 开头或包含 ..")

    @staticmethod
    def _validate_crip_scan_params(params: dict[str, object]) -> None:
        """P10-06：`crip_scan` 的连接参数同上；`max_files` 可选，范围 1..600。"""
        _validate_crip_auth(params, "crip_scan")
        max_files = params.get("max_files")
        if max_files is not None and (
            not isinstance(max_files, int)
            or isinstance(max_files, bool)
            or not 1 <= max_files <= 600
        ):
            raise _invalid(
                "task", "params.max_files", "crip_scan 的 max_files 必须是 1..600 的整数"
            )

    @staticmethod
    def _validate_serial_params(params: dict[str, object]) -> None:
        """R12：串口参数在 center 入口先拦一轮（白名单仍由目标机器判定）。"""
        op = params.get("op")
        if op not in ("list", "exec"):
            raise _invalid("task", "params.op", "serial_exec 的 op 必须是 list 或 exec")
        if params.get("target") not in ("edge", "client"):
            raise _invalid(
                "task", "params.target", "serial_exec 必须显式指定 target：edge 或 client"
            )
        port = params.get("port")
        if port is None:
            if op == "exec":
                raise _invalid("task", "params.port", "op=exec 时 port 必填")
        elif not isinstance(port, str) or not port.strip():
            raise _invalid("task", "params.port", "serial_exec 的 port 必须是非空字符串")
        elif ".." in port:
            raise _invalid("task", "params.port", "serial_exec 的 port 不能包含 '..'")
        write = params.get("write")
        if write is not None and not isinstance(write, str):
            raise _invalid("task", "params.write", "serial_exec 的 write 必须是字符串")
        if isinstance(write, str) and write and params.get("confirmed") is not True:
            raise _invalid(
                "task", "params.confirmed", "write 非空时需要确认：必须传 confirmed=true"
            )
        read_timeout_ms = params.get("read_timeout_ms")
        if read_timeout_ms is not None and (
            not isinstance(read_timeout_ms, int)
            or isinstance(read_timeout_ms, bool)
            or not 100 <= read_timeout_ms <= 30_000
        ):
            raise _invalid(
                "task", "params.read_timeout_ms", "read_timeout_ms 必须在 100..30000 之间"
            )
        baudrate = params.get("baudrate")
        if baudrate is not None and (
            not isinstance(baudrate, int)
            or isinstance(baudrate, bool)
            or not 1 <= baudrate <= 4_000_000
        ):
            raise _invalid("task", "params.baudrate", "baudrate 必须在 1..4000000 之间")

    @staticmethod
    def _validate_probe_params(params: dict[str, object]) -> None:
        """`11` §8.4：`host` 必填；`port` 为 1..65535；`timeout_ms` 可选且为正整数。"""
        host = params.get("host")
        if not isinstance(host, str) or not host:
            raise _invalid("task", "params.host", "tcp_probe 缺少 host")
        port = params.get("port")
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            raise _invalid("task", "params.port", "tcp_probe 的 port 必须是 1..65535")
        timeout_ms = params.get("timeout_ms")
        if timeout_ms is not None and (
            not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or timeout_ms <= 0
        ):
            raise _invalid("task", "params.timeout_ms", "timeout_ms 必须为正整数")

    # ---------------------------------------------------------------- 取消

    async def on_control(
        self, principal: Principal, payload: dict[str, object], request_id: str
    ) -> None:
        """`control(cancel)`：只记 `cancel_requested_at`，终态由 edge 结果/watchdog 决定。"""
        try:
            message = ControlMessage.model_validate(payload)
        except ValidationError as exc:
            field = _field_of(exc)
            raise _invalid("control", field, f"字段不合法：{field}") from exc
        conn_id = await self.mark_cancel_requested(message.task_id, principal.entity_id)
        if conn_id is None:
            raise CogLinkError(ErrorCode.E_NOT_FOUND, "任务不存在")
        session = self._registry.session_for(conn_id)
        if session is not None:
            await self._send(session.edge_ws, message)

    # ---------------------------------------------------------------- 进度

    async def on_progress(
        self, socket: WebSocket, payload: dict[str, object], request_id: str
    ) -> None:
        """`progress`（edge → center → client）：`dispatched → running`，刷新进度时刻。"""
        try:
            message = ProgressMessage.model_validate(payload)
        except ValidationError as exc:
            field = _field_of(exc)
            raise _invalid("progress", field, f"字段不合法：{field}") from exc
        conn_id = await self.apply_progress(message)
        if conn_id is None:
            raise CogLinkError(ErrorCode.E_NOT_FOUND, "任务不存在")
        await self._forward_to_client(socket, conn_id, message)

    # ---------------------------------------------------------------- 结果

    async def on_result(
        self, socket: WebSocket, payload: dict[str, object], request_id: str
    ) -> None:
        """`result`（edge → center → client）：终态只写一次，迟到结果仍转发但不回写。"""
        try:
            message = ResultMessage.model_validate(payload)
        except ValidationError as exc:
            field = _field_of(exc)
            raise _invalid("result", field, f"字段不合法：{field}") from exc
        conn_id = await self.finalize_result(message)
        if conn_id is None:
            raise CogLinkError(ErrorCode.E_NOT_FOUND, "任务不存在")
        await self._forward_to_client(socket, conn_id, message)

    # ---------------------------------------------------------------- 持久化核心

    async def create_dispatched(
        self, message: TaskMessage, *, client_id: str, device_id: str
    ) -> None:
        """下发成功：落 `task(dispatched)` + `task_event(dispatched)`。

        `on_task` 与并发测试共用这一条写入路径。
        """
        now = utc_now_rfc3339()
        redacted = _canonical_json(sanitize(message.params))
        digest = _md5(_canonical_json(message.params).encode("utf-8"))
        expires_at = to_rfc3339(utc_now() + timedelta(milliseconds=message.deadline_ms))
        task_id = message.task_id

        def work(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO task (task_id, request_id, client_id, device_id, conn_id, action,"
                " params_redacted_json, params_md5, status, created_at, dispatched_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'dispatched', ?, ?, ?)",
                (
                    task_id,
                    message.request_id,
                    client_id,
                    device_id,
                    message.conn_id,
                    message.action,
                    redacted,
                    digest,
                    now,
                    now,
                    expires_at,
                ),
            )
            self._event(conn, task_id, "dispatched", {"action": message.action}, now)

        await self._writer.transaction(work)

    async def _insert_not_started(
        self,
        message: TaskMessage,
        client_id: str,
        device_id: str,
        code: ErrorCode,
    ) -> None:
        """下发前失败：监察行保留（`status=timeout_not_started`），任务不被静默删除。"""
        now = utc_now_rfc3339()
        redacted = _canonical_json(sanitize(message.params))
        digest = _md5(_canonical_json(message.params).encode("utf-8"))
        expires_at = to_rfc3339(utc_now() + timedelta(milliseconds=message.deadline_ms))
        task_id = message.task_id

        def work(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO task (task_id, request_id, client_id, device_id, conn_id, action,"
                " params_redacted_json, params_md5, status, outcome, error_code, created_at,"
                " expires_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?,"
                " 'timeout_not_started', 'not_executed', ?, ?, ?, ?)",
                (
                    task_id,
                    message.request_id,
                    client_id,
                    device_id,
                    message.conn_id,
                    message.action,
                    redacted,
                    digest,
                    code.value,
                    now,
                    expires_at,
                    now,
                ),
            )
            self._event(conn, task_id, "not_started", {"code": code.value}, now)

        await self._writer.transaction(work)

    async def mark_cancel_requested(self, task_id: str, client_id: str) -> str | None:
        """取消请求：只置 `cancel_requested_at`，不动 status；返回 conn_id 供转发。"""
        now = utc_now_rfc3339()

        def work(conn: sqlite3.Connection) -> str | None:
            row = conn.execute(
                "SELECT status, conn_id, client_id FROM task WHERE task_id = ?", (task_id,)
            ).fetchone()
            if row is None or str(row["client_id"]) != client_id:
                return None
            if str(row["status"]) not in TERMINAL_STATUSES:
                conn.execute(
                    "UPDATE task SET cancel_requested_at = ? WHERE task_id = ?", (now, task_id)
                )
                self._event(conn, task_id, "cancel_requested", {}, now)
            return str(row["conn_id"])

        return await self._writer.transaction(work)

    async def apply_progress(self, message: ProgressMessage) -> str | None:
        """进度：`dispatched → running`（`running` 可选），刷新 `last_progress_at`。"""
        now = utc_now_rfc3339()
        task_id = message.task_id

        def work(conn: sqlite3.Connection) -> str | None:
            row = conn.execute(
                "SELECT status, conn_id FROM task WHERE task_id = ?", (task_id,)
            ).fetchone()
            if row is None:
                return None
            event_type = "late_progress" if str(row["status"]) in TERMINAL_STATUSES else "progress"
            self._event(
                conn,
                task_id,
                event_type,
                {"phase": message.phase, "elapsed_ms": message.elapsed_ms},
                now,
                phase=message.phase,
            )
            conn.execute(
                "UPDATE task SET status = 'running', started_at = COALESCE(started_at, ?),"
                " last_progress_at = ? WHERE task_id = ? AND status IN ('dispatched', 'running')",
                (now, now, task_id),
            )
            return str(row["conn_id"])

        return await self._writer.transaction(work)

    async def finalize_result(self, message: ResultMessage) -> str | None:
        """结果：终态只写一次；迟到结果只记 `late_result`；返回 conn_id 供转发。"""
        status, outcome = _STATUS_BY_OUTCOME[message.outcome]
        error = message.error
        error_code = error.code.value if error is not None else None
        error_json = _canonical_json(error.to_wire()) if error is not None else None
        data = message.data
        exit_code = _as_int(data.get("exit_code")) if data is not None else None
        duration_ms = _as_int(data.get("duration_ms")) if data is not None else None
        output = _canonical_json(data).encode("utf-8") if data is not None else None
        now = utc_now_rfc3339()
        task_id = message.task_id

        def work(conn: sqlite3.Connection) -> str | None:
            row = conn.execute(
                "SELECT status, conn_id FROM task WHERE task_id = ?", (task_id,)
            ).fetchone()
            if row is None:
                return None
            conn_id = str(row["conn_id"])
            if str(row["status"]) in TERMINAL_STATUSES:
                self._event(conn, task_id, "late_result", {"outcome": message.outcome.value}, now)
                return conn_id
            conn.execute(
                "UPDATE task SET status = ?, outcome = ?, error_code = ?, error_json = ?,"
                " exit_code = ?, duration_ms = ?, finished_at = ? WHERE task_id = ?",
                (status, outcome, error_code, error_json, exit_code, duration_ms, now, task_id),
            )
            self._event(conn, task_id, "result", {"outcome": message.outcome.value}, now)
            if output is not None:
                conn.execute(
                    "INSERT INTO task_output (task_id, head, tail, md5, size, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        task_id,
                        output[:OUTPUT_HEAD_BYTES],
                        output[-OUTPUT_TAIL_BYTES:],
                        _md5(output),
                        len(output),
                        now,
                    ),
                )
            return conn_id

        return await self._writer.transaction(work)

    # ---------------------------------------------------------------- 小工具

    @staticmethod
    def _event(
        conn: sqlite3.Connection,
        task_id: str,
        event_type: str,
        data: dict[str, object],
        now: str,
        *,
        phase: str | None = None,
    ) -> None:
        conn.execute(
            "INSERT INTO task_event (event_id, task_id, event_type, phase, data_json, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (new_ulid(), task_id, event_type, phase, _canonical_json(data), now),
        )

    async def _forward_to_client(self, socket: WebSocket, conn_id: str, message: BaseModel) -> None:
        """转发给 session 的 client；会话已不在时回给源连接（不能静默丢弃，`05` §一.5）。"""
        session = self._registry.session_for(conn_id)
        if session is None:
            await self._send(socket, message)
            return
        await self._send(session.client_ws, message)

    @staticmethod
    async def _send(socket: WebSocket, message: BaseModel) -> None:
        """帧已落库后才转发；单条连接断开不能把整条会话带崩（结果由 watchdog 兜底）。"""
        try:
            await send_frame(socket, message)
        except Exception:  # noqa: BLE001 - 连接可能已被对端关掉，帧已落库，不阻断调用方
            logger.exception("下发帧失败（连接可能已断开）")


__all__ = ["MAX_DEADLINE_MS", "SUPPORTED_ACTIONS", "TaskManager"]
