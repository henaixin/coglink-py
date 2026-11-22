"""local MCP 工具面：5 个 `ljb_*`（P2-07）+ 7 个 `kb_*`（P3-11）+ 5 个 `sync_*`（P3-12）。

工具面数量必须反映真实能力（5 + 7 + 5 = 17）。三组共用同一个 MCP server，但连接
边界不同：`kb_*` 一个字节都不经过 WS/HTTP（除 `kb_extract` 的 URL 型），
`sync_*` 走 center 的 `/api/v1/kb/*`，`ljb_*` 走 WS。**不得把 `kb_*` 复用到
`sync_*` 的连接上**——两条通道的失败语义不同（`specs/R3-P3.md` §3）。

四条贯穿全文件的规则：

1. **失败按 `MCP-003` 返回：`isError=true`，text 是统一错误对象**（`03` §1.2）。
   `specs/R2-P2.md` §2 的判据原文就是「`isError=true`，text JSON 为统一错误对象」，
   因此错误分支一律 `CallToolResult(is_error=True, content=[TextContent(text=…JSON…)])`。
   成功分支 `is_error=False`（`MCP-004`）。
   `03` §二 只要求失败返回统一错误对象，没有规定 `isError` 必须为 false——
   此前「错误当普通文本、`isError` 恒 false」的写法与判据冲突，已修正。
2. **绝不返回凭据。** 会话对象只带 `credential.source` 与 `persistent`；密码在
   `ljb_connect` 用完即弃，不进 `repr`、不进日志、不进返回。
3. **`ljb_session` 是复数，禁止静默切换**（`03` §2.3）。活跃指针悬在 `lost` 会话上
   是正确终态，只带 warning，不改指到别的设备。
4. **`env` 本轮不返回**（`specs/R2-P2.md` 注 9 第 1 条）：`05` §二 的 14 个消息类型
   没有承载 `env` 的帧，新增帧等于新增 WS 消息类型，§3 禁止。工具**不做半真半假的
   环境推断**（例如用 `capabilities` 里的 `os` 猜 `shell`）——那会让 Agent 在
   Windows 设备上写 bash 语法，比不返回更糟。`env` 分句登记在 §4.1。

`ljb_devices` 的数据来自 `peers` 快照，`fetched_at` 用**收到快照的本地时刻**
（注 9 第 3 条），5 分钟从收到起算。
"""

from __future__ import annotations

import locale
import os
import platform
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final

from mcp.server import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, InputRequiredResult, TextContent
from pydantic import ValidationError

from coglink.client.kb_tools import KbTools
from coglink.client.local_exec import is_local, run_local
from coglink.client.sessions import (
    SNAPSHOT_STALE_AFTER,
    Credential,
    CredentialSource,
    Session,
    SessionError,
    SessionState,
    SessionTable,
)
from coglink.client.sync_tools import SyncTools
from coglink.client.tool_results import (
    dump_error,
    failure_result,
    success_result,
    to_result,
    tool_error,
)
from coglink.common.ids import new_conn_id
from coglink.common.log import get_logger
from coglink.common.time import utc_now
from coglink.edge.runner import ActionHandler, ActionRegistry
from coglink.protocol.errors import ErrorCode, ErrorSource
from coglink.protocol.tools import ToolName

logger = get_logger(__name__)
#: `03` §二 `ljb_call` 的 `action` 枚举。六项均已实现（R7 / P7-02 / P10-06）；
#: 未知值仍明确回 `E_INVALID_PARAMS`，不下发。
CALL_ACTIONS: Final[tuple[str, ...]] = (
    "tcp_probe",
    "http_request",
    "exec",
    "ssh_exec",
    "crip_call",
    "crip_scan",
    "serial_exec",
)

#: `ljb_devices` 分页：默认 20，上限 100（`03` §2.3）。
DEFAULT_DEVICE_LIMIT: Final = 20
MAX_DEVICE_LIMIT: Final = 100

#: `ljb_devices` 的 `query` 长度上限（`11` §7.1）。
MAX_QUERY_LENGTH: Final = 100

#: R18-B2：`deadline_ms` 上限与 center 同契约（默认值即上限，`specs/R2-P2.md` 注 6）。
MAX_DEADLINE_MS: Final = 1_800_000


# --------------------------------------------------------------------- 错误对象


def _invalid(message: str, hint: str | None = None) -> dict[str, object]:
    return tool_error(ErrorCode.E_INVALID_PARAMS, message, hint=hint)


def _dispatch_param_error(
    action: str, params: dict[str, object], deadline_ms: int | None
) -> dict[str, object] | None:
    """R18-B2：会话门禁之前先挡通用超时参数与 `serial_exec` 结构错误。

    只做结构校验，不查串口白名单：白名单必须在目标机器判，否则「参数合法但
    没有会话」会被误报成参数错。`deadline_ms` 超过上限沿用 center 的
    `E_TTL_EXCEED`（`specs/R2-P2.md` 注 6），不改成 `E_INVALID_PARAMS`。
    """
    if deadline_ms is not None:
        if isinstance(deadline_ms, bool) or not isinstance(deadline_ms, int):
            return _invalid("deadline_ms 必须是整数")
        if deadline_ms <= 0:
            return _invalid(
                f"deadline_ms 必须在 1..{MAX_DEADLINE_MS} 之间，收到 {deadline_ms}"
            )
        if deadline_ms > MAX_DEADLINE_MS:
            return tool_error(
                ErrorCode.E_TTL_EXCEED,
                f"deadline_ms 超过上限 {MAX_DEADLINE_MS}，任务不下发",
            )
    if action == "serial_exec":
        # 延迟导入：保持 client 导入期不拖进 actions 包。
        from coglink.actions.serial_exec import SerialParamError, parse_serial_params

        try:
            parse_serial_params(params)
        except SerialParamError as exc:
            return _invalid(f"serial_exec 参数非法：{exc}")
    return None


_ENROLL_HINT = "设备已被中心移除，请重新 enroll"


def _advise_enroll(payload: dict[str, object]) -> dict[str, object]:
    """center purge 后边缘仍自述已注册：只给可执行提示，不删本地 device.json。"""
    error = payload.get("error")
    if not isinstance(error, dict):
        return payload
    if str(error.get("code")) != ErrorCode.E_DEVICE_NOT_FOUND.value:
        return payload
    return {**payload, "error": {**error, "next_action": "run_enroll", "hint": _ENROLL_HINT}}


def _session_error(exc: SessionError | None) -> dict[str, object]:
    """把 `SessionError` 的码名映射回 `ErrorCode`。码名对不上就是内部 bug，直接暴露。

    `exc is None` 表示本轮根本没有可用会话（"没连"本身就算会话过期类错误）。
    """
    if exc is None:
        exc = SessionError("E_SESSION_EXPIRED", "当前没有可用会话，请先 ljb_connect")
    return tool_error(ErrorCode(exc.code_name), exc.message)


def _private_host_hint(params: dict[str, object]) -> str | None:
    """内网 `base_url` 只能在本机访问：返回一句给 Agent 的人话解释。"""
    base_url = params.get("base_url")
    if not isinstance(base_url, str):
        return None
    from ipaddress import ip_address
    from urllib.parse import urlparse

    try:
        host = urlparse(base_url).hostname
        if host is None or not ip_address(host).is_private:
            return None
    except ValueError:
        return None
    return (
        "base_url 指向内网地址，已在本机执行（executed_on=client）；"
        "若要连到该设备，请先 ljb_connect(device_id=<设备码>)"
    )


# ------------------------------------------------------------------ MCP 结果


# --------------------------------------------------------------------- 设备快照


@dataclass
class DeviceSnapshot:
    """`peers` 快照的本地视图。`fetched_at` 是**收到那一刻**的本地时间。"""

    devices: list[dict[str, object]] = field(default_factory=list)
    fetched_at: datetime | None = None

    def replace(self, devices: list[dict[str, object]], *, now: datetime | None = None) -> None:
        self.devices = list(devices)
        self.fetched_at = now or utc_now()

    def is_stale(self, *, now: datetime | None = None) -> bool:
        """没有快照、快照为空、或超过 5 分钟都算 stale。

        **空快照不算新鲜**：R7 的现场是 `{"devices":[],"stale":false}`，调用方无法
        区分「真的没有设备」和「还没拉到」。宁可把空列表标成 stale，也不给一个
        无法解释的「新鲜的空」。
        """
        if self.fetched_at is None or not self.devices:
            return True
        return (now or utc_now()) - self.fetched_at > SNAPSHOT_STALE_AFTER

    def find(self, device_id: str) -> dict[str, object] | None:
        """按 `device_id` 或用户手里的**设备码**（`XXXX-XXXX-XXXX`）查找。"""
        for device in self.devices:
            if device.get("device_id") == device_id:
                return device
            if device.get("device_code") == device_id:
                return device
        return None

    def search(self, query: str) -> list[dict[str, object]]:
        """`query` 匹配 `device_id` 与 `name`（不区分大小写）。

        备注（remark）本轮不支持——`11` §3.2 的 `principal` 只有 `name`，无列可落
        （§5 第 2 条，登记在 §4.1）。
        """
        needle = query.casefold()
        return [
            device
            for device in self.devices
            if needle in str(device.get("device_id", "")).casefold()
            or needle in str(device.get("device_code", "")).casefold()
            or needle in str(device.get("name", "")).casefold()
        ]


# --------------------------------------------------------------------- 传输接线

#: `ljb_connect` 的执行出口：`(conn_id, device_id, password, purpose) -> 响应体`。
#: 返回 `{"conn_id":…, "ok": true}` 成功体，或 `{"error":{…}}` 失败体。
#: 真实实现由 `client/runtime.py` 的 `ClientRuntime` 注入（发 `connect_request` 帧、
#: 等 `connect_response`）。不给就明确失败，**不假装连上了**。
ConnectExecutor = Callable[[str, str, str, str], Awaitable[dict[str, object]]]

#: `ljb_call` 的执行出口：`(conn_id, action, args, timeouts) -> 响应体`。
#: 返回 `{"task_id":…, "outcome":…, "data":…}` 成功体，或 `{"error":{…}}` 失败体。
CallExecutor = Callable[
    [str, str, dict[str, object], dict[str, object]], Awaitable[dict[str, object]]
]


def _local_env() -> dict[str, str]:
    """本机 `env`：只有本机会话给得出真实值（远端没有承载 `env` 的帧）。"""
    shell = os.environ.get("SHELL") or os.environ.get("COMSPEC") or ""
    return {
        "os": platform.system().lower() or "unknown",
        "arch": platform.machine() or "unknown",
        "shell": os.path.basename(shell) or "sh",
        "encoding": locale.getpreferredencoding(False) or "utf-8",
    }


class LjbTools:
    """5 个 `ljb_*` 的实现。与 MCP 框架解耦：测试可以直接调方法，不必起传输层。

    `connect_executor` / `executor` 是两个执行出口（见上）。**不给就明确失败**，
    不返回假的成功——`TASK-017` 判的就是「不落库为成功」；D-1 判的是「center 明确
    拒绝必须原样带回那个码」，而不是降级成 `E_TASK_UNKNOWN`。
    """

    def __init__(
        self,
        *,
        sessions: SessionTable | None = None,
        snapshot: DeviceSnapshot | None = None,
        credential: Credential | None = None,
        identity: str = "local-client",
        executor: CallExecutor | None = None,
        connect_executor: ConnectExecutor | None = None,
        local_registry: ActionRegistry | dict[str, ActionHandler] | None = None,
    ) -> None:
        self.sessions = sessions or SessionTable()
        self.snapshot = snapshot or DeviceSnapshot()
        #: 本轮没有安全存储时默认 `memory` + `persistent=false`，与 `03` §2.3 的
        #: 「无系统安全存储时 persistent=false 且带 warning」一致。
        self.credential = credential or Credential(source=CredentialSource.MEMORY, persistent=False)
        self.identity = identity
        self.executor = executor
        self.connect_executor = connect_executor
        #: 本机 action 注册表：`ljb_call` 的本机分支就地执行，不经过 WS。
        self.local_registry = local_registry

    # ---------------------------------------------------------------- connect

    async def ljb_connect(
        self, device_id: str, password: str = "", purpose: str | None = None
    ) -> dict[str, object]:
        """`03` §2.2：建立会话；密码错误不自动重试。

        密码只在本方法内存在：不进会话对象、不进日志、不进返回。
        `persistent=false` 时返回带 `warnings`。

        **设备在不在线由 center 说了算**（D-3 裁定）：本地 `peers` 快照是陈旧副本，
        用它做否定判断会误杀刚上线的设备。快照只用来补一句更友好的 `hint`。
        """
        if not isinstance(device_id, str) or not device_id.strip():
            return _invalid("device_id 必须是非空字符串")
        if is_local(device_id):
            # 本机短路：不发任何帧、不碰 `connect_executor`；密码有也忽略。
            return self._local_connect(purpose)
        if not isinstance(password, str) or password == "":
            return _invalid("password 必须是非空字符串")
        if self.connect_executor is None:
            return tool_error(
                ErrorCode.E_INTERNAL,
                "本版本未接入连接通道，无法建立会话",
                hint="缺少本地 WS 运行时；请用 coglink-client 启动，不要直接实例化工具面",
            )

        # `05` §4.1：`conn_id` 由 local-client 生成，格式 `conn-<ULID>`。
        conn_id = new_conn_id()
        answer = await self.connect_executor(conn_id, device_id, password, purpose or "")
        if "error" in answer:
            return answer
        if answer.get("ok") is not True:
            # center 回了 `ok=false` 却没带错误对象：按协议错误处理，不静默当成功。
            return tool_error(
                ErrorCode.E_INTERNAL,
                "center 返回了不带错误对象的失败应答",
                hint="检查 center 版本与协议版本是否一致",
            )

        device = self.snapshot.find(device_id)
        try:
            session = self.sessions.open(
                conn_id=conn_id,
                device_id=device_id,
                device_name=str((device or {}).get("name") or device_id),
                purpose=purpose or "",
            )
            session = self.sessions.mark_ready(conn_id)
        except SessionError as exc:
            return _session_error(exc)

        # `env` 本轮不返回（注 9 第 1 条）：没有承载帧，宁可缺字段也不猜。
        return {
            "conn_id": session.conn_id,
            "device_id": session.device_id,
            "purpose": session.purpose,
            "credential": {
                "source": self.credential.source.value,
                "persistent": self.credential.persistent,
            },
            "warnings": self.sessions.warnings_for(session, self.credential),
        }

    def _local_connect(self, purpose: str | None = None) -> dict[str, object]:
        """本机会话：`open_local` 直接 ready，返回与远端连接同形状的结果。"""
        try:
            session = self.sessions.open_local(purpose=purpose or "local")
        except SessionError as exc:
            return _session_error(exc)
        return {
            "ok": True,
            "conn_id": session.conn_id,
            "device_id": session.device_id,
            "purpose": session.purpose,
            "credential": {"source": "local", "persistent": True},
            "env": _local_env(),
            "warnings": [],
        }

    # ---------------------------------------------------------------- disconnect

    async def ljb_disconnect(self, conn_id: str | None = None) -> dict[str, object]:
        """`11` §7.2 的返回形状：`{"conn_id": …, "closed": <bool>}`。

        **幂等**：本来就没有会话可断 → `{"conn_id": null, "closed": false}`，不是错误
        （R2 审核裁定，依据 `11` §7.2 的 `closed` 布尔字段本身就把「断过没有」编码进去了，
        不需要新增错误码区分）。对已 `lost` 的会话断开也不是错误：状态是 `lost`、
        会话仍属于我们，关掉它就是清理残局。只有「不属于当前客户端」的 `conn_id` 才拒。
        """
        try:
            closed = self.sessions.close(conn_id)
        except SessionError as exc:
            return _session_error(exc)
        if closed is None:
            return {"conn_id": None, "closed": False}
        return {"conn_id": closed, "closed": True}

    # ---------------------------------------------------------------- session

    async def ljb_session(self, conn_id: str | None = None) -> dict[str, object]:
        """只读查询：不传返回**全部**，传则返回单个。不联网、不改状态。

        「传则返回单个」也保持 `sessions` 数组形状——`03` §2.3 的示例就是数组，
        让 Agent 只写一套解析逻辑，不必按参数分支。
        """
        if conn_id is not None:
            session = self.sessions.get(conn_id)
            if session is None:
                return _session_error(
                    SessionError("E_SESSION_FOREIGN", f"会话 {conn_id} 不属于当前客户端")
                )
            selected = [session]
        else:
            selected = self.sessions.all()

        active = self.sessions.active()
        warnings: list[str] = []
        for session in selected:
            warnings.extend(self.sessions.warnings_for(session, self.credential))
        return {
            "active_conn_id": active.conn_id if active is not None else None,
            "sessions": [session.to_wire() for session in selected],
            "credential": {
                "source": self.credential.source.value,
                "persistent": self.credential.persistent,
            },
            "warnings": warnings,
        }

    # ---------------------------------------------------------------- devices

    async def ljb_devices(
        self,
        device_id: str | None = None,
        query: str | None = None,
        limit: int = DEFAULT_DEVICE_LIMIT,
        include_offline: bool = False,
    ) -> dict[str, object]:
        """设备发现：不传 `device_id` 返回列表，传则只答单台「在不在」。

        `device_id` 与 `query` 互斥（`11` §7.1）；`limit` 默认 20、上限 100，
        超出时 `truncated=true` 并提示用 `query` 收窄。
        """
        if device_id is not None and query is not None:
            return _invalid("device_id 与 query 互斥，请只传一个")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            return _invalid("limit 必须是正整数")
        if limit > MAX_DEVICE_LIMIT:
            return _invalid(f"limit 最大 {MAX_DEVICE_LIMIT}，实际 {limit}")
        if query is not None and (
            not isinstance(query, str) or not 1 <= len(query) <= MAX_QUERY_LENGTH
        ):
            return _invalid(f"query 长度必须为 1~{MAX_QUERY_LENGTH}")

        stale = self.snapshot.is_stale()
        fetched_at = _wire_time(self.snapshot.fetched_at)

        if device_id is not None:
            return self._single_device(device_id, fetched_at=fetched_at, stale=stale)
        return self._device_list(
            query=query,
            limit=limit,
            include_offline=include_offline,
            fetched_at=fetched_at,
            stale=stale,
        )

    def _single_device(
        self, device_id: str, *, fetched_at: str | None, stale: bool
    ) -> dict[str, object]:
        """单台：只答「在不在、是什么」。

        **刻意不含** `shell` / `encoding` / `disk_free` / `os_version`（`03` §2.3）：
        执行环境归 `ljb_connect`，重复提供会出现两份来源不一致；磁盘与内核随时变化，
        快照值会被误当成实时值。
        """
        device = self.snapshot.find(device_id)
        if device is None:
            return tool_error(
                ErrorCode.E_DEVICE_NOT_FOUND,
                f"设备 {device_id} 不存在",
                hint="用 ljb_devices 查看可用设备",
            )
        return {
            "device_id": device.get("device_id"),
            "name": device.get("name"),
            "online": device.get("online"),
            "os": device.get("os"),
            "arch": device.get("arch"),
            "agent_version": device.get("agent_version"),
            "capabilities": list(_as_list(device.get("capabilities"))),
            "last_seen": device.get("last_seen"),
            "registered_at": device.get("registered_at"),
            "fetched_at": fetched_at,
            "stale": stale,
        }

    def _device_list(
        self,
        *,
        query: str | None,
        limit: int,
        include_offline: bool,
        fetched_at: str | None,
        stale: bool,
    ) -> dict[str, object]:
        """列表：`{devices, total, truncated, fetched_at, stale}`。

        `total` 是**过滤后**的总数，不是全量——否则 Agent 拿 `total` 与 `devices`
        长度一比就会误判分页。
        """
        candidates = self.snapshot.devices
        if query is not None:
            candidates = self.snapshot.search(query)
        if not include_offline:
            candidates = [item for item in candidates if item.get("online") is True]

        truncated = len(candidates) > limit
        page = candidates[:limit]
        return {
            "devices": [
                {
                    "device_id": item.get("device_id"),
                    "name": item.get("name"),
                    "online": item.get("online"),
                    "os": item.get("os"),
                    "arch": item.get("arch"),
                    "agent_version": item.get("agent_version"),
                    "last_seen": item.get("last_seen"),
                }
                for item in page
            ],
            "total": len(candidates),
            "truncated": truncated,
            "fetched_at": fetched_at,
            "stale": stale,
        }

    # ---------------------------------------------------------------- call

    async def ljb_call(
        self,
        action: str,
        args: dict[str, object] | None = None,
        request_id: str | None = None,
        heartbeat_interval_ms: int | None = None,
        deadline_ms: int | None = None,
        stale_ttl_ms: int | None = None,
    ) -> dict[str, object]:
        """下发一条任务，并按 `args["target"]` 解析到 edge 或本机（P10-05）。

        `target=edge` 必须有可用的远端会话，否则失败；`target=client` 强制本机；
        缺省只自动路由 GET 类参数（无会话时回落本机）。会话 LOST / DEGRADED 时
        一律按原会话报错，**绝不回落本机**。
        """
        if args is not None and not isinstance(args, dict):
            return _invalid("args 必须是对象")
        params = dict(args or {})
        target = params.get("target")
        # action 合法性先于会话解析：无会话时的未知 action 也必须是 E_INVALID_PARAMS（契约）。
        local_names: set[str]
        if self.local_registry is None:
            local_names = set()
        elif isinstance(self.local_registry, ActionRegistry):
            local_names = set(self.local_registry.actions())
        else:
            local_names = set(self.local_registry)
        allowed = set(CALL_ACTIONS) | local_names
        if action not in allowed:
            return _invalid(
                f"未知 action：{action}",
                hint="可用：" + "、".join(sorted(allowed)),
            )
        if target is not None and target not in ("edge", "client"):
            return _invalid(f"未知 target：{target}", hint="可用：edge、client")

        session: Session | None
        missing: SessionError | None = None
        try:
            session = self.sessions.resolve(None)
        except SessionError as exc:
            session, missing = None, exc

        # 缺省路由只自动放行 GET 类参数；非 GET 必须显式指定 target。
        # **仅对 crip_call / crip_scan 生效**：只有这两个 action 用 `method`
        # 参数表达 HTTP 方法；其它 action（如 http_request）完全不受该规则影响。
        if target is None and action in ("crip_call", "crip_scan"):
            method = params.get("method")
            if method is not None and (not isinstance(method, str) or method.upper() != "GET"):
                return _invalid("缺省 target 时只允许 GET 请求，请显式指定 target")

        # 护栏 1：原会话已不可用，按原会话报错，不换设备、不回落本机。
        if session is not None and session.state in (SessionState.LOST, SessionState.DEGRADED):
            return tool_error(
                ErrorCode.E_SESSION_PEER_GONE,
                f"会话 {session.conn_id} 的连接已断开",
                hint="客户端不会自动切换到其他设备，请重新 ljb_connect",
            )

        # R18-B2：参数校验前置于「缺会话」门禁（但保留上面 LOST/DEGRADED 的护栏语义）。
        # 未连设备时先看到参数错误，而不是来回两趟（连上再被打回）。
        bad_params = _dispatch_param_error(action, params, deadline_ms)
        if bad_params is not None:
            return bad_params

        if target == "edge":
            if session is None:
                # T-02：会话缺失按会话类错误返回，避免被误读为「任务还没启动」。
                # 其它会话类错误（如 E_SESSION_SERVER_GONE）仍原样透传。
                if missing is not None and missing.code_name != "E_TASK_NOT_STARTED":
                    return _session_error(missing)
                return tool_error(
                    ErrorCode.E_SESSION_EXPIRED,
                    "当前没有活跃会话，请先 ljb_connect",
                    hint="请先 ljb_connect 建立会话",
                )
            if is_local(session.device_id) or session.state is not SessionState.READY:
                return _session_error(
                    SessionError("E_SESSION_EXPIRED", "当前没有可用的远端会话，请先 ljb_connect")
                )
            return await self._edge_call(
                session,
                action,
                params,
                request_id,
                heartbeat_interval_ms,
                deadline_ms,
                stale_ttl_ms,
                target_reason="explicit",
            )
        if target == "client":
            return await self._local_call(
                session, action, params, target_reason="explicit", request_id=request_id
            )
        if (
            session is not None
            and not is_local(session.device_id)
            and session.state is SessionState.READY
        ):
            return await self._edge_call(
                session,
                action,
                params,
                request_id,
                heartbeat_interval_ms,
                deadline_ms,
                stale_ttl_ms,
                target_reason="active_session",
            )
        # 缺省路由的另一半：只有本轮新增的 crip_call / crip_scan 在无会话时回落本机，
        # 其它 action 沿用原有语义（无会话 → E_TASK_NOT_STARTED）。这里刻意不判断
        # `self.local_registry`：行为不随装配而变，未接线时 run_local 自己会报
        # E_TASK_NOT_STARTED，语义一致且不会假装执行成功。
        if session is None and action not in ("crip_call", "crip_scan"):
            return _session_error(missing)
        return await self._local_call(
            session, action, params, target_reason="no_session", request_id=request_id
        )

    async def _edge_call(
        self,
        session: Session,
        action: str,
        params: dict[str, object],
        request_id: str | None,
        heartbeat_interval_ms: int | None,
        deadline_ms: int | None,
        stale_ttl_ms: int | None,
        *,
        target_reason: str,
    ) -> dict[str, object]:
        """走 edge：executed_on 保持 handler 给的 `edge`，只按路由改写 target_reason。"""
        if self.executor is None:
            return tool_error(
                ErrorCode.E_INTERNAL,
                "本版本未接入任务执行器，无法下发",
                hint="任务下发能力属 R2-P2 的传输层接线，当前构建不含",
            )
        payload = await self.executor(
            session.conn_id,
            action,
            params,
            {
                "request_id": request_id,
                "heartbeat_interval_ms": heartbeat_interval_ms,
                "deadline_ms": deadline_ms,
                "stale_ttl_ms": stale_ttl_ms,
            },
        )
        if "error" not in payload:
            self.sessions.touch(session.conn_id)
            data = payload.get("data")
            data = dict(data) if isinstance(data, dict) else {}
            # 每次 edge 返回都补执行位：handler 自己给的值优先，缺省补 edge。
            data.setdefault("executed_on", "edge")
            if target_reason == "explicit":
                data.setdefault("target_reason", "explicit")
            else:
                data["target_reason"] = target_reason
            payload = {**payload, "data": data}
        else:
            payload = _advise_enroll(payload)
        return payload

    async def _local_call(
        self,
        session: Session | None,
        action: str,
        params: dict[str, object],
        *,
        target_reason: str,
        request_id: str | None = None,
    ) -> dict[str, object]:
        """本机执行：结果帧转成与远端同形的字典，并改写执行位为 `client`。"""
        # 未接线（local_registry=None）时给空注册表而不是 None：run_local 会回
        # E_TASK_NOT_STARTED，既不会偷偷用默认内核执行，也不会假装成功。
        registry = self.local_registry if self.local_registry is not None else {}
        result = await run_local(action, params, registry=registry)
        if result.error is not None:
            # R18-B2：本机执行就是 local-client，handler 里写死的 edge-agent 必须改写。
            error = result.error.model_copy(update={"source": ErrorSource.LOCAL_CLIENT})
            data = dict(result.data) if isinstance(result.data, dict) else result.data
            if isinstance(data, dict):
                data["executed_on"] = "client"
                data["target_reason"] = target_reason
            return {
                "request_id": request_id or result.request_id,
                "task_id": result.task_id,
                "outcome": result.outcome.value,
                "data": data,
                "error": error.to_wire(),
            }
        if session is not None:
            self.sessions.touch(session.conn_id)
        data = dict(result.data or {})
        data["executed_on"] = "client"
        data["target_reason"] = target_reason
        # 内网 hint 只在「缺省回落本机」时加；显式 target=client 不触发。
        if target_reason == "no_session":
            hint = _private_host_hint(params)
            if hint is not None:
                data["hint"] = hint
        return {
            "request_id": request_id or result.request_id,
            "task_id": result.task_id,
            "outcome": result.outcome.value,
            "data": data,
        }

    def with_executor(self, executor: CallExecutor) -> LjbTools:
        """注入执行出口（P2-04 的接线点）。返回自身，便于链式构造。"""
        self.executor = executor
        return self


def _as_list(value: object) -> list[object]:
    return list(value) if isinstance(value, list) else []


def _wire_time(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


# --------------------------------------------------------------------- 组装


def kb_result(name: str, payload: dict[str, object]) -> CallToolResult:
    """把 `KbTools` 的 payload 投影成 MCP 结果（`03` §1.1、§3.2、`11` §7.3）。

    - 检索类：text 只放 `{keys,rows,warnings?}`；`total/truncated/miss` 放
      `structuredContent`，避免纯文本宿主把分页元数据当结果行读。
    - 原文类：text 是原文/大纲/Markdown，分页与来源信息只放 `structuredContent`；
      **不在正文里插入任何附加文字**（`kb_read` 的 frontmatter 因此不会被破坏）。
    - 状态类：text 与 `structuredContent` 是同一个 JSON 对象。
    """
    if "error" in payload:
        return failure_result(payload)

    if name in {ToolName.KB_SEARCH.value, ToolName.KB_BACKLINKS.value}:
        text_payload: dict[str, object] = {
            "keys": payload.get("keys", []),
            "rows": payload.get("rows", []),
        }
        if "warnings" in payload:
            text_payload["warnings"] = payload["warnings"]
        # 零命中的 `miss` 必须同时出现在 text 与 `structuredContent`：MCP 客户端
        # 可能只读 text（真机验收就是如此），只放结构化字段等于 Agent 看不到引导。
        # 命中时 payload 没有 `miss`，这里也不会加。
        if "miss" in payload:
            text_payload["miss"] = payload["miss"]
        structured: dict[str, object] = {}
        if name == ToolName.KB_SEARCH.value:
            structured["total"] = payload.get("total", 0)
            structured["truncated"] = payload.get("truncated", False)
        if "miss" in payload:
            structured["miss"] = payload["miss"]
        return CallToolResult(
            is_error=False,
            content=[TextContent(type="text", text=dump_error(text_payload))],
            structured_content=structured,
        )

    if name == ToolName.KB_READ.value:
        return CallToolResult(
            is_error=False,
            content=[TextContent(type="text", text=str(payload.get("text", "")))],
            structured_content={
                "returned_lines": payload.get("returned_lines", 0),
                "total_lines": payload.get("total_lines", 0),
                "truncated": payload.get("truncated", False),
            },
        )

    if name == ToolName.KB_OUTLINE.value:
        structured = {
            "dirs": payload.get("dirs", []),
            "local_version": payload.get("local_version"),
        }
        if "miss" in payload:
            structured["miss"] = payload["miss"]
        return CallToolResult(
            is_error=False,
            content=[TextContent(type="text", text=str(payload.get("text", "")))],
            structured_content=structured,
        )

    if name == ToolName.KB_EXTRACT.value:
        return CallToolResult(
            is_error=False,
            content=[TextContent(type="text", text=str(payload.get("text", "")))],
            structured_content={
                "source_type": payload.get("source_type"),
                "bytes": payload.get("bytes", 0),
                "truncated": payload.get("truncated", False),
            },
        )

    return success_result(payload)


def _ljb_call_validation_result(exc: ValidationError) -> CallToolResult:
    """R18-B3：MCP schema 层校验失败也回统一错误对象，message 用中文。"""
    errors = exc.errors()
    fields = sorted(
        {".".join(str(part) for part in error.get("loc", ())) for error in errors}
    )
    if fields == ["args"]:
        received = errors[0].get("input")
        message = f"ljb_call 参数非法：args 必须是对象，收到 {type(received).__name__}"
    else:
        message = f"ljb_call 参数非法：{'、'.join(fields) or '参数'} 类型不合法"
    return failure_result(tool_error(ErrorCode.E_INVALID_PARAMS, message))


class _MappedToolErrorServer(MCPServer[None]):
    """R18-B3：在 dispatch 层拦截 `ljb_call` 的 schema 校验错误。

    参数校验发生在工具 handler 之前，逐工具 try/catch 修不到；这里只映射
    `ljb_call`，不改 17 个工具的 schema，也不改其他工具的错误路径。
    """

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, object],
        context: Context[None, object] | None = None,
    ) -> CallToolResult | InputRequiredResult:
        try:
            return await super().call_tool(name, arguments, context)
        except ToolError as exc:
            if name == ToolName.LJB_CALL.value and isinstance(exc.__cause__, ValidationError):
                return _ljb_call_validation_result(exc.__cause__)
            raise


def build_server(tools: LjbTools, kb_tools: KbTools, sync_tools: SyncTools) -> MCPServer[None]:
    """把 5 + 7 + 5 = 17 个工具挂到同一个 MCP server 上。

    三组共用 server，但**不共用连接**：`kb_*` 只读本地，`sync_*` 走 HTTP，
    `ljb_*` 走 WS。不注册任何占位工具。
    """
    server: MCPServer[None] = _MappedToolErrorServer(
        name="coglink",
        instructions=(
            "CogLink 本地控制端。用 ljb_devices 看设备，ljb_connect 建会话，"
            "ljb_call 下发动作，ljb_session 查看会话，ljb_disconnect 断开。"
            "知识库用 kb_search / kb_outline / kb_read / kb_backlinks / kb_status / "
            "kb_extract / kb_reindex；它们全部只读本地，不会自动同步。"
            "需要中心视角时用 sync_status 看版本与下载决策；提交用 sync_submit，"
            "显式拉取用 sync_download；sync_list_submissions / sync_get_submission "
            "只能看本节点提交。"
        ),
    )

    @server.tool(name=ToolName.LJB_CONNECT.value)
    async def ljb_connect(
        device_id: str, password: str, purpose: str | None = None
    ) -> CallToolResult:
        return to_result(await tools.ljb_connect(device_id, password, purpose))

    @server.tool(name=ToolName.LJB_DISCONNECT.value)
    async def ljb_disconnect(conn_id: str | None = None) -> CallToolResult:
        return to_result(await tools.ljb_disconnect(conn_id))

    @server.tool(name=ToolName.LJB_SESSION.value)
    async def ljb_session(conn_id: str | None = None) -> CallToolResult:
        return to_result(await tools.ljb_session(conn_id))

    @server.tool(name=ToolName.LJB_DEVICES.value)
    async def ljb_devices(
        device_id: str | None = None,
        query: str | None = None,
        limit: int = DEFAULT_DEVICE_LIMIT,
        include_offline: bool = False,
    ) -> CallToolResult:
        return to_result(await tools.ljb_devices(device_id, query, limit, include_offline))

    @server.tool(name=ToolName.LJB_CALL.value)
    async def ljb_call(
        action: str,
        args: dict[str, object] | None = None,
        request_id: str | None = None,
        heartbeat_interval_ms: int | None = None,
        deadline_ms: int | None = None,
        stale_ttl_ms: int | None = None,
    ) -> CallToolResult:
        return to_result(
            await tools.ljb_call(
                action, args, request_id, heartbeat_interval_ms, deadline_ms, stale_ttl_ms
            )
        )

    # ---------------------------------------------------------------- kb_*（7）

    @server.tool(name=ToolName.KB_SEARCH.value)
    async def kb_search(query: str, limit: int = 10) -> CallToolResult:
        return kb_result(ToolName.KB_SEARCH.value, await kb_tools.kb_search(query, limit))

    @server.tool(name=ToolName.KB_OUTLINE.value)
    async def kb_outline() -> CallToolResult:
        return kb_result(ToolName.KB_OUTLINE.value, await kb_tools.kb_outline())

    @server.tool(name=ToolName.KB_READ.value)
    async def kb_read(path: str, offset: int = 0, max_lines: int = 200) -> CallToolResult:
        return kb_result(ToolName.KB_READ.value, await kb_tools.kb_read(path, offset, max_lines))

    @server.tool(name=ToolName.KB_BACKLINKS.value)
    async def kb_backlinks(name: str, direction: str = "in") -> CallToolResult:
        return kb_result(ToolName.KB_BACKLINKS.value, await kb_tools.kb_backlinks(name, direction))

    @server.tool(name=ToolName.KB_STATUS.value)
    async def kb_status() -> CallToolResult:
        return kb_result(ToolName.KB_STATUS.value, await kb_tools.kb_status())

    @server.tool(name=ToolName.KB_EXTRACT.value)
    async def kb_extract(source: str) -> CallToolResult:
        return kb_result(ToolName.KB_EXTRACT.value, await kb_tools.kb_extract(source))

    @server.tool(name=ToolName.KB_REINDEX.value)
    async def kb_reindex() -> CallToolResult:
        return kb_result(ToolName.KB_REINDEX.value, await kb_tools.kb_reindex())

    # --------------------------------------------------------------- sync_*（5）

    @server.tool(name=ToolName.SYNC_STATUS.value)
    async def sync_status(node_id: str | None = None) -> CallToolResult:
        return to_result(await sync_tools.sync_status(node_id))

    @server.tool(name=ToolName.SYNC_SUBMIT.value)
    async def sync_submit(
        changes: list[dict[str, object]],
        node_id: str | None = None,
        base_version: str | None = None,
        summary: str | None = None,
    ) -> CallToolResult:
        return to_result(await sync_tools.sync_submit(changes, node_id, base_version, summary))

    @server.tool(name=ToolName.SYNC_DOWNLOAD.value)
    async def sync_download(
        node_id: str | None = None,
        version: str | None = None,
        mode: str = "auto",
        discard_uncommitted: bool = False,
        discard_reason: str | None = None,
    ) -> CallToolResult:
        return to_result(
            await sync_tools.sync_download(
                node_id, version, mode, discard_uncommitted, discard_reason
            )
        )

    @server.tool(name=ToolName.SYNC_LIST_SUBMISSIONS.value)
    async def sync_list_submissions(
        status: str = "pending",
        limit: int = 50,
        cursor: str | None = None,
    ) -> CallToolResult:
        return to_result(
            await sync_tools.sync_list_submissions(status=status, limit=limit, cursor=cursor)
        )

    @server.tool(name=ToolName.SYNC_GET_SUBMISSION.value)
    async def sync_get_submission(
        submission_id: str,
        paths: list[str] | None = None,
        max_bytes: int = 65_536,
    ) -> CallToolResult:
        return to_result(await sync_tools.sync_get_submission(submission_id, paths, max_bytes))

    return server


__all__ = [
    "CALL_ACTIONS",
    "CallExecutor",
    "DEFAULT_DEVICE_LIMIT",
    "DeviceSnapshot",
    "LjbTools",
    "MAX_DEVICE_LIMIT",
    "build_server",
    "dump_error",
    "failure_result",
    "kb_result",
    "success_result",
    "to_result",
    "tool_error",
]
