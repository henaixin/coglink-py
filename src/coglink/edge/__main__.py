"""edge-agent 进程入口：`python -m coglink.edge run --config <path>`。

打包后的 `coglink-edge` 与 `python -m coglink.edge` 共用 `main()`。

**这一层负责的是接线**（D-3）：把 `EdgeWs` + `Runner` + `connect_request` 应答回调
真正连起来，让「注册 → 收 task → 执行 → 回 result」与「收 connect_request → 回
connect_response」两条往返都在产品代码里跑通，而不是只在测试夹具里存在。

重连按 `08` §六 的要求做指数退避（下限/上限取配置 `center.reconnect_min_ms` /
`center.reconnect_max_ms`）。**不补传**：`outbox` 属 P5-03，断线期间不缓存任务。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import os
import platform
import sys
import traceback
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol

import websockets

from coglink import __version__
from coglink.actions.crip_call import crip_call_action
from coglink.actions.crip_scan import crip_scan_action
from coglink.actions.serial_exec import serial_exec_action
from coglink.actions.tcp_probe import tcp_probe
from coglink.common.certs import install_bundled_ca, ssl_context_for
from coglink.common.config import (
    EDGE_TOKEN_PLACEHOLDER,
    ConfigError,
    EdgeConfig,
    load_edge_config,
    load_embedded_edge_config,
)
from coglink.common.ids import new_request_id
from coglink.common.licenses import print_licenses
from coglink.common.log import configure_logging, get_logger
from coglink.common.redact import mask_center_url, mask_center_url_in_text, redact_text
from coglink.edge import bundled, ssh_resolve
from coglink.edge.commands import auto_enroll
from coglink.edge.commands import doctor as doctor_command
from coglink.edge.commands import enroll as enroll_command
from coglink.edge.commands import status as status_command
from coglink.edge.exec import exec_action
from coglink.edge.http_request import http_request_action
from coglink.edge.runner import ActionHandler, ActionRegistry, ProgressSink
from coglink.edge.runner import Runner as EdgeRunner
from coglink.edge.ssh_exec import ssh_exec_action
from coglink.edge.state import (
    DEVICE_FILENAME,
    PENDING_DEVICE_FILENAME,
    DeviceFileDamaged,
    DeviceIdentity,
    DeviceKeyMismatch,
    EnrollmentInProgress,
    StateError,
    derive_device_key,
    initialization_in_progress,
    migrate_device_file,
    read_device,
    read_runtime,
    set_device_key,
    write_runtime,
)
from coglink.edge.ws import EdgeConnectionError, EdgeWs
from coglink.protocol.errors import ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.ws import ConnectRequestMessage, ProgressMessage, ResultMessage, TaskMessage

if TYPE_CHECKING:  # pragma: no cover - 仅类型
    from coglink.edge.gui import GuiState

logger = get_logger(__name__)

EDGE_CONFIG_PATH_ENV: Final = "COGLINK_EDGE_CONFIG"
CONFIG_HELP: Final = f"配置文件路径（--config > ${EDGE_CONFIG_PATH_ENV} > 内嵌配置）"

#: 本版本的 agent 标识（`05` §3.2 的 `client_version`）。
CLIENT_VERSION: Final = __version__

#: 注册超时兜底；配置里 `center.register_timeout_seconds` 有意覆盖它。
DEFAULT_REGISTER_TIMEOUT_S: Final = 60

# 校验异常可能包含未经验证的 URL，显示时仅保留字段和配置要求。
_CENTER_URL_CONFIG_HINTS: Final = {
    "center.ws_url": "请输入带主机名的 ws:// 或 wss:// URL",
    "center.enroll_url": "请输入带主机名的 http:// 或 https:// URL",
}

_DEVICE_STOP_REASONS: Final = {
    ErrorCode.E_DEVICE_RESET: "本设备已被注销，请向管理员索取新令牌。",
    ErrorCode.E_DEVICE_EVICTED: "本设备已被禁用或清理，请联系管理员恢复设备。",
}


def program_dir() -> Path | None:
    """返回可执行文件解析软链后的目录。"""
    try:
        if sys.executable:
            return Path(sys.executable).resolve().parent
        if sys.argv and os.path.dirname(sys.argv[0]):
            executable = Path(sys.argv[0]).resolve()
            if executable.is_file():
                return executable.parent
    except (OSError, RuntimeError):
        return None
    return None


def _has_device(state_dir: Path) -> bool:
    # 非特权用户可能无法访问加载配置中的旧系统目录。
    return os.path.lexists(state_dir / DEVICE_FILENAME)


def apply_portable_defaults(
    config: EdgeConfig, *, state_dir: Path | None = None, external_config: bool = False
) -> EdgeConfig:
    """应用命令行状态目录和冻结版内嵌配置的便携目录默认值。"""
    directory = program_dir() if not external_config and getattr(sys, "frozen", False) else None
    updates: dict[str, object] = {}
    if (
        state_dir is None
        and directory is not None
        and "COGLINK__AGENT__STATE_DIR" not in os.environ
    ):
        state_dir = directory / "state"
    if state_dir is not None:
        updates["agent"] = config.agent.model_copy(update={"state_dir": str(state_dir.absolute())})
    if directory is not None and "COGLINK__LOGGING__DIR" not in os.environ:
        updates["logging"] = config.logging.model_copy(update={"dir": str(directory / "logs")})
    return config.model_copy(update=updates) if updates else config


def _embedded_config_bytes() -> bytes:
    if bundled.EMBEDDED_CONFIG is None:
        raise ConfigError(
            [(
                "path",
                f"缺少内嵌配置，请用 --config 或 ${EDGE_CONFIG_PATH_ENV} 指定文件，或重新构建 Edge",
            )],
            source="内嵌 Edge 配置",
        )
    try:
        return base64.b64decode(bundled.EMBEDDED_CONFIG[-1], validate=True)
    except ValueError:
        raise ConfigError([("path", "内嵌配置编码无效")], source="内嵌 Edge 配置") from None


def config_sha256() -> str:
    """Return the embedded configuration hash, or an empty string if unavailable."""
    try:
        payload = _embedded_config_bytes()
    except ConfigError:
        return ""
    return hashlib.sha256(payload).hexdigest()


class _VersionAction(argparse.Action):
    """`--version` 在 stdout 输出版本号，在 stderr 输出内嵌配置摘要。"""

    def __init__(self, option_strings: list[str], dest: str, **kwargs: Any) -> None:  # type: ignore[explicit-any]
        super().__init__(option_strings, dest, nargs=0, **kwargs)

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        # stdout 保留版本号单行契约，指纹写入 stderr。
        print(__version__)
        fingerprint = config_sha256()[:12]
        if fingerprint and sys.stderr is not None:
            print(f"config_sha256={fingerprint}", file=sys.stderr)
        parser.exit()


def _with_serial_config(handler: ActionHandler, allow: list[str], max_read: int) -> ActionHandler:
    """调用前注入 `serial` 配置段；注入值优先于入参里的 `allow`。"""

    async def wrapped(task: TaskMessage, sink: ProgressSink) -> ResultMessage:
        params = dict(task.params)
        params["_serial_allow"] = list(allow)
        params["_serial_max_read"] = max_read
        return await handler(task.model_copy(update={"params": params}), sink)

    return wrapped


def _with_ssh_config(handler: ActionHandler, cache_root: Path | None) -> ActionHandler:
    async def wrapped(task: TaskMessage, sink: ProgressSink) -> ResultMessage:
        params = {
            **task.params,
            "_ssh_cache_root": str(cache_root) if cache_root is not None else None,
        }
        return await handler(task.model_copy(update={"params": params}), sink)

    return wrapped


def build_registry(
    *,
    serial_allow: list[str] | None = None,
    serial_max_read: int = 65536,
    ssh_cache_root: Path | None = None,
) -> ActionRegistry:
    """注册已实现的 action：`tcp_probe`、`exec`、`ssh_exec`、`http_request`、
    `crip_call`、`crip_scan`、`serial_exec`。

    共用同一张注册表；未登记的动作仍由 `Runner.handle()` 回
    `E_TASK_NOT_STARTED`（明确失败、不假装成功）。`serial_exec` 的白名单由配置注入，
    未给时是空列表（默认拒绝）。
    """
    registry = ActionRegistry()
    registry.register("tcp_probe", tcp_probe)
    registry.register("exec", exec_action)
    registry.register("ssh_exec", _with_ssh_config(ssh_exec_action, ssh_cache_root))
    registry.register("http_request", http_request_action)
    registry.register("crip_call", crip_call_action)
    registry.register("crip_scan", crip_scan_action)
    registry.register(
        "serial_exec",
        _with_serial_config(serial_exec_action, serial_allow or [], serial_max_read),
    )
    return registry


def frame_request_id(frame: dict[str, object]) -> str:
    """取帧里的 `request_id`。`connect_response` 必须回同一个（ERR-002）。"""
    value = frame.get("request_id")
    return value if isinstance(value, str) and value else ""


class _WebsocketsAdapter:
    """把 `websockets` 的客户端连接适配成 `FrameSocket`。

    `websockets` 的 `send` / `recv` 收发的是 **str/bytes**，而线上契约是 UTF-8 JSON
    文本帧（`05` §一）。直接在 `EdgeWs` 里假定某一种库，会让这条链路只能在真连接下
    测、只能在测试里换假 socket；把适配放在入口，`EdgeWs` 就只认协议、不认库。

    `connection` 用结构化类型而不是 `websockets` 的泛型连接类：本适配只需要 `send`
    与 `recv` 两个方法，写死具体类型会把协议层和库版本绑在一起。
    """

    def __init__(self, connection: _JsonTransport) -> None:
        self._connection = connection

    async def send_json(self, payload: object) -> None:
        await self._connection.send(json.dumps(payload, ensure_ascii=False))

    async def receive_json(self) -> Mapping[str, object]:
        raw = await self._connection.recv()
        if isinstance(raw, bytes):
            raise EdgeConnectionError(
                ErrorObject(
                    code=ErrorCode.E_INVALID_PARAMS,
                    message="只接受 UTF-8 JSON 文本帧",
                    retryable=False,
                    source=ErrorSource.EDGE_AGENT,
                    request_id=new_request_id(),
                )
            )
        parsed = json.loads(raw)
        if not isinstance(parsed, Mapping):
            raise EdgeConnectionError(
                ErrorObject(
                    code=ErrorCode.E_INVALID_PARAMS,
                    message="帧必须是 JSON 对象",
                    retryable=False,
                    source=ErrorSource.EDGE_AGENT,
                    request_id=new_request_id(),
                )
            )
        return dict(parsed)


class _JsonTransport(Protocol):
    """`websockets` 连接里本适配实际用到的那两个方法。"""

    async def send(self, message: str) -> None: ...

    async def recv(self) -> str | bytes: ...


def make_connect_handler(
    ws: EdgeWs, *, state_dir: Path | None = None
) -> Callable[[dict[str, object]], Awaitable[None]]:
    """`connect_request` 的应答回调（D-3 的第三处缺口）。

    `05` §4.1 的往返是 client → center → edge → center → client：edge 收到
    `connect_request` 后必须回 `connect_response`，且 `conn_id` **原样带回**、不新造
    ——center 靠它把等待中的 `connect_request` 配对。以前 `on_connect_request` 默认
    `None`，于是这条往返在真实链路上根本不存在，`ljb_connect` 只能自己假装成功。

    鉴权取 `<state_dir>/device.json` 的 `local_password`：与 `device_secret` 同级的
    本机凭据，由 `enroll` 生成并在启动窗口显示。旧 `device.json` 没有该字段时
    **不做校验**（向后兼容），新设备则用常量时间比较拒绝错误密码。
    """

    async def handle(frame: dict[str, object]) -> None:
        try:
            message = ConnectRequestMessage.model_validate(frame)
        except Exception:  # noqa: BLE001 - 单帧不合规不该拖垮整条连接
            logger.warning("connect_request 帧不合规，已忽略")
            return
        # 密码只在本方法里存在：不记日志、不回显、不落盘（`05` §二 末条）。
        expected = _expected_local_password(state_dir)
        if expected is not None and not hmac.compare_digest(
            message.password.get_secret_value().encode("utf-8"),
            expected.encode("utf-8"),
        ):
            logger.warning(
                "会话建立被拒绝：本地密码不匹配",
                conn_id=message.conn_id,
                device_id=message.device_id,
            )
            await ws.respond_connect(
                conn_id=message.conn_id,
                request_id=frame_request_id(frame),
                ok=False,
                error=ErrorObject(
                    code=ErrorCode.E_AUTH_UNAUTHORIZED,
                    message="本地密码不正确",
                    retryable=False,
                    source=ErrorSource.EDGE_AGENT,
                    request_id=frame_request_id(frame),
                ),
            )
            return
        logger.info(
            "收到会话建立请求",
            conn_id=message.conn_id,
            device_id=message.device_id,
        )
        await ws.respond_connect(
            conn_id=message.conn_id, request_id=frame_request_id(frame), ok=True
        )

    return handle


def _expected_local_password(state_dir: Path | None) -> str | None:
    """读设备本地密码；`None` 表示「不做校验」。

    - 未注入 `state_dir`：调用方没有提供设备状态目录（单测/旧装配），保持原行为；
    - 旧 `device.json` 没有 `local_password`：`None`，向后兼容；
    - `device.json` 不可读：返回一个不可能匹配的占位值，宁可拒绝也不 fail-open。
    """
    if state_dir is None:
        return None
    try:
        device = read_device(state_dir)
    except StateError as exc:
        logger.warning("无法读取 device.json，连接将被拒绝", detail=str(exc))
        return "\x00device.json-unreadable"
    return None if device.local_password is None else device.local_password.reveal()


async def serve_once(
    config: EdgeConfig,
    *,
    stop: asyncio.Event | None = None,
    on_connected: Callable[[], None] | None = None,
) -> None:
    """连一次、跑到断开（或 `stop` 被置位）为止。重连由 `run_forever` 决定。"""
    # 身份必须在连之前取好：`entity_id` 只能来自 device.json（`05` L163），
    # 不是 `agent.name`——那是页面上的显示名，center 侧 `principal.entity_id` 不认它。
    entity_id, secret = agent_credentials(config)
    async with websockets.connect(
        config.center.ws_url,
        open_timeout=config.center.register_timeout_seconds,
        # 协议层自己的 ping/pong 归 `05` §3.5 管，别让 websockets 库再发一套心跳。
        ping_interval=None,
        # 自签/内网 CA 部署：`tls_verify` 与内联 `ca_pem` 同时作用于 WS。
        ssl=ssl_context_for(config.center.ws_url, config.center.tls_verify, config.center.ca_pem),
    ) as socket:
        # Runner 与 EdgeWs 互相需要：runner 的进度出口是 ws.send_progress，
        # ws 的执行入口是 runner.handle。用一个可替换的转发器破环，而不是
        # 先建一个半成品再改它的私有字段。
        sink: dict[str, Callable[[ProgressMessage], Awaitable[None]]] = {}

        async def forward(message: ProgressMessage) -> None:
            sender = sink.get("send")
            if sender is not None:
                await sender(message)

        runner = EdgeRunner(
            build_registry(
                serial_allow=config.serial.allow,
                serial_max_read=config.serial.max_read_bytes,
                ssh_cache_root=ssh_resolve.cache_root_for(config.agent.state_dir),
            ),
            fast_lane=config.runtime.fast_lane,
            slow_lane=config.runtime.slow_lane,
            queue_size=config.runtime.queue_size,
            send_progress=forward,
        )
        ws = EdgeWs(
            socket=_WebsocketsAdapter(socket),
            runner=runner,
            on_connect_request=None,
        )
        # 顺序有讲究：ws 必须先存在（回调要用它发应答），handler 才能补上。
        # 用公开 setter，不碰私有字段。`state_dir` 让回调在连接时比对 device.json。
        ws.set_connect_handler(make_connect_handler(ws, state_dir=Path(config.agent.state_dir)))
        sink["send"] = ws.send_progress
        await runner.start()
        try:
            await ws.register(
                entity_id=entity_id,
                secret=secret,
                capabilities=capabilities(),
                client_version=CLIENT_VERSION,
            )
            if on_connected is not None:
                on_connected()
            logger.info(
                "edge 已连接", entity_id=entity_id, ws_url=mask_center_url(config.center.ws_url)
            )
            _record_runtime(config, connection="connected", last_error=None)
            _console_message("[edge] 已连接")
            await _run_until(config, ws, stop)
        finally:
            await runner.stop()


async def _run_until(config: EdgeConfig, ws: EdgeWs, stop: asyncio.Event | None) -> None:
    """跑读循环，直到对端关闭或 `stop` 被置位。"""
    del config  # 保留形参是为了签名稳定：将来要按配置做 idle 超时
    if stop is None:
        await ws.receive_loop()
        return
    loop_task = asyncio.create_task(ws.receive_loop())
    stopper = asyncio.create_task(stop.wait())
    done, _ = await asyncio.wait({loop_task, stopper}, return_when=asyncio.FIRST_COMPLETED)
    if stopper in done:
        loop_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop_task
    else:
        stopper.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stopper
        await loop_task


def agent_credentials(config: EdgeConfig) -> tuple[str, str]:
    """返回 `(entity_id, device_secret)`：唯一来源是 `<state_dir>/device.json`。

    **`entity_id` 必须是 `device_id`**（`05` L163）：center 侧的
    `principal.entity_id` 就是 enroll 时生成的 `dev-…`，不是配置里的显示名。
    R4 遗留的「凭据无效」正是把 `agent.name` 当身份用的结果。

    身份只能来自 `device.json`（`06` S19）：环境变量与配置文件都不能提供或覆盖
    身份；写盘成功前不建立 WS 连接。
    """
    device_file = Path(config.agent.state_dir) / "device.json"
    if not device_file.exists():
        raise SystemExit(
            "缺少 edge 身份：请先运行 coglink-edge enroll --token <token> --center <url>，"
            "它会写入 <state_dir>/device.json"
        )
    try:
        device = read_device(Path(config.agent.state_dir))
    except StateError as exc:
        raise SystemExit(f"device.json 不可用：{exc}") from exc
    return device.device_id, device.device_secret.reveal()


def _record_runtime(config: EdgeConfig, *, connection: str, last_error: str | None) -> None:
    """把连接结论写到 `<state_dir>/runtime.json`，供 `status` 读。

    诊断文件写不进去不该拖垮 agent：记一条 warning 后继续。
    """
    try:
        write_runtime(Path(config.agent.state_dir), connection=connection, last_error=last_error)
    except OSError as exc:
        logger.warning("运行状态写入失败", detail=str(exc))


def capabilities() -> list[str]:
    """`05` §3.2：字符串数组；`os` / `arch` 按 §5 第 2 条以 `k=v` 塞进同一数组。

    action 部分直接来自注册表：注册了什么就上报什么，避免两份清单各写各的。
    """
    return [
        *build_registry().actions(),
        f"os={platform.system().lower()}",
        f"arch={platform.machine().lower()}",
        f"agent_version={CLIENT_VERSION}",
    ]


async def run_forever(config: EdgeConfig) -> int:
    """按 `08` §六 的指数退避重连，直到进程被终止。"""
    try:
        device = _startup_device(config)
    except StateError as exc:
        _report_startup_error(exc)
        return 3
    center_url = device.center_url or config.center.enroll_url
    center_urls = (center_url, config.center.enroll_url, config.center.ws_url)
    _console_message(
        f"[edge] 设备码：{device.device_code}  "
        f"中心地址：{mask_center_url(center_url)}  "
        f"日志目录：{config.logging.dir}"
    )
    if sys.stderr is not None and sys.stderr.isatty():
        password = None if device.local_password is None else device.local_password.reveal()
        _console_message(f"[edge] 本地口令：{password or '（未设置）'}")
    connected = False

    def mark_connected() -> None:
        nonlocal connected
        connected = True

    delay_ms = config.center.reconnect_min_ms
    while True:
        try:
            await serve_once(config, on_connected=mark_connected)
            _record_runtime(config, connection="disconnected", last_error=None)
            _console_message("[edge] 连接失败：连接已关闭")
        except asyncio.CancelledError:
            raise
        except (EdgeConnectionError, OSError, websockets.WebSocketException) as exc:
            stop_reason = (
                _DEVICE_STOP_REASONS.get(exc.error.code)
                if isinstance(exc, EdgeConnectionError)
                else None
            )
            if stop_reason is not None:
                if (
                    isinstance(exc, EdgeConnectionError)
                    and exc.error.code == ErrorCode.E_DEVICE_RESET
                ):
                    stop_reason += _enroll_guidance(config, replace=True)
                _record_runtime(config, connection="stopped", last_error=stop_reason)
                logger.warning(stop_reason)
                _console_message(f"[edge] {stop_reason}")
                return 1
            reason = (
                f"连接认证或协议错误（{exc.error.code.value}）"
                if isinstance(exc, EdgeConnectionError)
                else mask_center_url_in_text(redact_text(str(exc)), *center_urls)
            )
            if (
                not connected
                and isinstance(exc, EdgeConnectionError)
                and exc.error.code == ErrorCode.E_AUTH_UNAUTHORIZED
            ):
                reason += "。" + _device_recovery(
                    config, "中心拒绝了 device.json 中的设备凭据。"
                )
            _record_runtime(config, connection="disconnected", last_error=reason)
            logger.warning(
                "edge 连接结束，准备重连" if connected else "edge 首次连接失败", detail=reason
            )
            _console_message(f"[edge] 连接失败：{reason or type(exc).__name__}")
        except Exception:  # noqa: BLE001 - 运行期异常统一记录
            _record_runtime(config, connection="disconnected", last_error="运行期异常")
            logger.error(
                "edge 运行期异常",
                error=mask_center_url_in_text(redact_text(traceback.format_exc()), *center_urls),
            )
            _console_message("[edge] 连接失败：运行期异常")
        if not connected:
            return 1
        await asyncio.sleep(delay_ms / 1000)
        delay_ms = min(delay_ms * 2, config.center.reconnect_max_ms)


def _gui_state(config: EdgeConfig, device: DeviceIdentity | None = None) -> GuiState:
    """供窗口定时刷新用：重新读一次设备与运行态。"""
    from coglink.edge.gui import GuiState

    state_dir = Path(config.agent.state_dir)
    try:
        if device is None:
            device = _startup_device(config)
    except StateError as exc:
        return GuiState("", "", config.center.enroll_url, False, "", str(exc), stopped=True)
    try:
        runtime = read_runtime(state_dir)
    except StateError:
        runtime = None
    return GuiState(
        device_code=device.device_code,
        device_secret="" if device.local_password is None else device.local_password.reveal(),
        center_url=device.center_url or config.center.enroll_url,
        online=runtime is not None and runtime.connection == "connected",
        enrolled_at=device.enrolled_at or "",
        last_error=mask_center_url_in_text(
            runtime.last_error or "" if runtime is not None else "",
            device.center_url or config.center.enroll_url,
            config.center.enroll_url,
            config.center.ws_url,
        ),
        stopped=runtime is not None and runtime.connection == "stopped",
    )


def _qt_available() -> bool:
    """在启动服务线程之前确认 Qt 的 Python 扩展和本机依赖可加载。"""
    try:
        import PySide6.QtCore  # noqa: F401
        import PySide6.QtGui  # noqa: F401
        import PySide6.QtWidgets  # noqa: F401
    except (ImportError, OSError):
        return False
    return True


def _console_message(message: str) -> None:
    stream = sys.stderr
    if stream is not None:
        with contextlib.suppress(OSError, ValueError):
            print(" ".join(redact_text(message).splitlines()), file=stream, flush=True)


def _enroll_guidance(config: EdgeConfig, *, replace: bool = False) -> str:
    state_dir = Path(config.agent.state_dir)
    command = "coglink-edge enroll --token <code>"
    if replace:
        command += " --replace"
    return (
        f'当前状态目录为 {state_dir}。请使用 {command} --state-dir "<当前状态目录>"，'
        "并沿用启动时的外部 --config（如有）。"
        "使用 systemd 时，登记成功后运行 sudo systemctl restart coglink-edge.service。"
    )


def _device_recovery(config: EdgeConfig, reason: str) -> str:
    return reason + "请先将 device.json 重命名为 .bak 备份。" + _enroll_guidance(config)


def _startup_device(config: EdgeConfig) -> DeviceIdentity:
    state_dir = Path(config.agent.state_dir)
    if os.path.lexists(state_dir / PENDING_DEVICE_FILENAME):
        raise StateError("存在待提交的设备身份。" + _enroll_guidance(config, replace=True))
    if not _has_device(state_dir) and initialization_in_progress(state_dir):
        raise EnrollmentInProgress("另一个实例正在自动登记，请等待其完成后再启动。")
    try:
        return read_device(state_dir)
    except DeviceKeyMismatch:
        raise
    except DeviceFileDamaged as exc:
        raise StateError(_device_recovery(config, str(exc))) from None
    except StateError as exc:
        if _has_device(state_dir):
            raise StateError(
                _device_recovery(config, "无法读取现有 device.json，文件可能已损坏。")
            ) from exc
        raise StateError(
            "缺少 device.json，请恢复原状态目录中的身份文件，或人工重新登记。"
            + _enroll_guidance(config)
        ) from exc


def _report_startup_error(exc: StateError) -> None:
    logger.error("edge 启动失败", detail=str(exc))
    _console_message(f"[edge] {exc}")


def _run_headless(config: EdgeConfig, *, qt_unavailable: bool = False) -> int:
    if qt_unavailable:
        _console_message("[edge] Qt 或其系统依赖不可用，转为无界面模式运行。")
    try:
        return asyncio.run(run_forever(config))
    except KeyboardInterrupt:
        return 0


def _run_gui(config: EdgeConfig) -> int:
    """有显示环境：先开设备信息窗口，再让服务在后台运行。

    Qt 没打进二进制（或系统缺 Qt 库）时**不崩溃**：打印一行提示后回落到无界面运行，
    否则现场只会看到一个 traceback（R15 在 Windows 上实际踩到）。
    """
    import threading

    try:
        from coglink.edge.gui import run_gui, show_startup_error, xcb_available

        platform_available = xcb_available()
    except (ImportError, OSError):
        platform_available = False
    if not platform_available:
        return _run_headless(config, qt_unavailable=True)

    try:
        device = _startup_device(config)
    except StateError as exc:
        _report_startup_error(exc)
        show_startup_error(redact_text(str(exc)))
        return 3
    state = _gui_state(config, device)
    exit_code: int | None = None

    def serve() -> None:
        nonlocal exit_code
        try:
            exit_code = asyncio.run(run_forever(config))
        except KeyboardInterrupt:
            exit_code = 0

    worker = threading.Thread(target=serve, daemon=True, name="edge-service")
    worker.start()
    result = run_gui(state, provider=lambda: _gui_state(config), exit_status=lambda: exit_code)
    return exit_code or result


def _state_dir_argument(value: str) -> Path:
    if not value.strip():
        raise argparse.ArgumentTypeError("状态目录不能为空")
    return Path(value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="coglink-edge", description="CogLink 被控端：注册、执行动作、回报进度与结果。"
    )
    parser.add_argument("--version", action=_VersionAction)
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="前台运行（systemd 用这个）")
    run.add_argument("--no-gui", action="store_true", help="即使有显示环境也只跑 CLI（不开窗口）")

    enroll = sub.add_parser("enroll", help="用注册令牌申领设备身份（写 device.json，0600）")
    enroll.add_argument(
        "--token",
        default=None,
        help="注册令牌明文；不传则读配置中的 tokens.edge_token",
    )
    enroll.add_argument("--replace", action="store_true", help="使用显式令牌替换既有设备身份")
    enroll.add_argument("--center", default=None, help="center 基址（默认取 center.enroll_url）")
    enroll.add_argument("--json", dest="as_json", action="store_true", help="输出固定 JSON")

    doctor = sub.add_parser("doctor", help="逐项自检：device.json、连通性、注册、SSH 客户端")
    doctor.add_argument("--json", dest="as_json", action="store_true", help="输出固定 JSON")

    doctor.add_argument(
        "--ssh-diag",
        dest="ssh_diag",
        action="store_true",
        help="诊断密码认证通道：plink 是否就位、路径编码、环境变量干扰（不连网、不传口令）",
    )

    status = sub.add_parser("status", help="查看注册状态与最近一次错误（只读）")
    status.add_argument("--json", dest="as_json", action="store_true", help="输出固定 JSON")

    doctor.add_argument(
        "--show-center-url", action="store_true", help="显示中心地址真值（JSON 模式下写入 stderr）"
    )
    status.add_argument("--show-center-url", action="store_true", help="在 JSON 中显示中心地址真值")
    for command in (run, enroll, doctor, status):
        state_help = "使用指定的状态目录" if command is run else "使用指定的现有设备状态目录"
        command.add_argument("--config", type=Path, default=None, help=CONFIG_HELP)
        command.add_argument(
            "--state-dir", type=_state_dir_argument, help=state_help
        )

    licenses = sub.add_parser("licenses", help="列出内置第三方依赖及许可证（离线，读已安装元数据）")
    licenses.add_argument("--json", dest="as_json", action="store_true", help="输出固定 JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    # Windows 窗口版没有命令行：双击 exe 时 argv 为空，默认按 run 启动。
    if argv is None and len(sys.argv) == 1:
        argv = ["run"]
    # 注意：CA 安装**不能**放在最前面——`--version` 这类纯本地命令不该碰 SSL/
    # 临时文件，Windows 上曾因此 exit=1 且无输出（2026-11-21 实测）。
    args = build_parser().parse_args(argv)
    install_bundled_ca()  # 随包 CA 并入信任链（自签 center 免手工导入）

    if args.command == "licenses":
        return print_licenses("edge", as_json=args.as_json)

    config_path = None
    embedded_config = None
    config_override = args.config or os.environ.get(EDGE_CONFIG_PATH_ENV, "").strip()
    try:
        if config_override:
            config_path = Path(config_override).expanduser()
            config = load_edge_config(config_path)
        else:
            config = load_embedded_edge_config(_embedded_config_bytes(), Path(sys.executable))
            embedded_config = config
        if config_override:
            with contextlib.suppress(ConfigError):
                embedded_config = load_embedded_edge_config(
                    _embedded_config_bytes(), Path(sys.executable)
                )
        if config.tokens and config.tokens.edge_token.get_secret_value() == EDGE_TOKEN_PLACEHOLDER:
            raise ConfigError(
                [("tokens.edge_token", "配置需要有效的注册令牌")],
                source=str(config_path) if config_path else "内嵌 Edge 配置",
            )
    except ConfigError as exc:
        print(f"配置无效：{exc.source or config_path or '内嵌 Edge 配置'}", file=sys.stderr)
        for field, reason in exc.errors:
            detail = _CENTER_URL_CONFIG_HINTS.get(field, reason)
            print(f"  {field}: {detail}", file=sys.stderr)
        return 2

    state_dir = args.state_dir
    if state_dir is not None and args.command != "run" and not (
        state_dir.is_dir() and os.access(state_dir, os.W_OK)
    ):
        print(f"状态目录不存在或不可写：{state_dir}", file=sys.stderr)
        return 3
    config = apply_portable_defaults(
        config,
        state_dir=state_dir,
        external_config=config_path is not None,
    )

    key = None
    if embedded_config is not None and embedded_config.tokens is not None:
        token = embedded_config.tokens.edge_token.get_secret_value()
        if token and token != EDGE_TOKEN_PLACEHOLDER:
            key = derive_device_key(token)
    set_device_key(key)
    try:
        return _dispatch(args, config, embedded_config, external_config=config_path is not None)
    finally:
        set_device_key(None)


def _dispatch(
    args: argparse.Namespace,
    config: EdgeConfig,
    embedded_config: EdgeConfig | None,
    *,
    external_config: bool,
) -> int:
    state_dir = Path(config.agent.state_dir)
    if args.command == "enroll":
        return enroll_command(
            config, token=args.token, center=args.center, as_json=args.as_json, replace=args.replace
        )
    if args.command == "doctor":
        return doctor_command(
            config, as_json=args.as_json, diag=args.ssh_diag, show_center_url=args.show_center_url
        )
    if args.command == "status":
        return status_command(config, as_json=args.as_json, show_center_url=args.show_center_url)
    # 日志目录可以位于状态目录内，因此要先抢占新状态目录，再初始化文件日志。
    enrolled = False
    startup_error: StateError | None = None
    if not os.path.lexists(state_dir):
        try:
            enrollment_config = config
            if external_config:
                if embedded_config is None:
                    _report_startup_error(
                        StateError("缺少可用的内嵌登记配置。" + _enroll_guidance(config))
                    )
                    return 3
                enrollment_config = embedded_config
                embedded_center = enrollment_config.center
                if (
                    config.center.ws_url != embedded_center.ws_url
                    or config.center.enroll_url != embedded_center.enroll_url
                    or config.center.tls_verify != embedded_center.tls_verify
                    or config.center.ca_pem != embedded_center.ca_pem
                ):
                    _report_startup_error(
                        StateError(
                            "外部配置的中心地址或 TLS 设置与内嵌配置不一致。"
                            "请先创建状态目录，再人工登记。" + _enroll_guidance(config)
                        )
                    )
                    return 3
            enrolled = auto_enroll(enrollment_config, state_dir)
        except EnrollmentInProgress as exc:
            _report_startup_error(exc)
            return 3
        except StateError as exc:
            startup_error = StateError(f"{exc}。" + _enroll_guidance(config))
    try:
        configure_logging(component="edge", level=config.logging.level, log_dir=config.logging.dir)
    except OSError:
        if startup_error is None:
            startup_error = StateError(
                "无法启动，请检查日志路径及 device.json。" + _enroll_guidance(config)
            )
    if startup_error is not None:
        _report_startup_error(startup_error)
        return 3
    if enrolled:
        logger.info("edge 首次启动自动登记成功")
    try:
        migrate_device_file(state_dir)
    except StateError as exc:
        _report_startup_error(exc)
        return 3
    if args.command == "run" and sys.stdout is None:
        from coglink.edge.gui import has_display

        if not args.no_gui and has_display():
            if not _qt_available():
                return _run_headless(config, qt_unavailable=True)
            return _run_gui(config)

    return _run_headless(config)


if __name__ == "__main__":
    # 没有这一行时 `python -m coglink.edge` 会静默什么都不做——模块被导入、`main()`
    # 从未被调用，退出码 0。这是 entry point 最隐蔽的一种坏法：看起来「跑通了」。
    raise SystemExit(main())


__all__ = [
    "CLIENT_VERSION",
    "agent_credentials",
    "build_parser",
    "build_registry",
    "capabilities",
    "main",
    "make_connect_handler",
    "run_forever",
    "serve_once",
]
