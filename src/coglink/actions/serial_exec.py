"""`serial_exec`：一次性串口读写（R12 / P12）。

语义边界（`specs/R12-P12.md` §1.2）：

1. **一次调用 = 打开端口 → 可选写 → 读到匹配或超时 → 关闭**，不保持会话。
2. **默认拒绝**：`serial.allow` 为空、含 `"*"`、端口不在白名单，一律不开端口。
3. **`target` 必填**：串口只存在于某一台机器，不能靠推断。
4. **写需确认**：`write` 非空时 `confirmed` 必须为 `true`。
5. **pyserial 惰性导入**：缺失时返回 `E_TASK_NOT_STARTED`，不抛异常。
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import importlib
import os
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Protocol, cast

from coglink.protocol.errors import RETRYABLE, ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.ws import ResultMessage, TaskMessage, TaskOutcome

if TYPE_CHECKING:
    from coglink.edge.runner import ProgressSink

#: 单次最多读回的字节数（`11` 配置段上限）。
MAX_READ_CAP: Final = 65_536

#: 读等待总预算上限 / 下限。
MAX_TIMEOUT_MS: Final = 30_000
MIN_TIMEOUT_MS: Final = 100

#: 供 runner 登记车道（FAST）。
LANE: Final = "fast"

_DEFAULT_BAUDRATE: Final = 115_200
_DEFAULT_BYTESIZE: Final = 8
_DEFAULT_PARITY: Final = "N"
_DEFAULT_STOPBITS: Final = 1
_DEFAULT_READ_TIMEOUT_MS: Final = 3_000
_DEFAULT_TEXT_ENCODING: Final = "utf-8"

_OPS: Final[frozenset[str]] = frozenset({"list", "exec"})
_TARGETS: Final[frozenset[str]] = frozenset({"edge", "client"})
_BYTESIZES: Final[frozenset[int]] = frozenset({5, 6, 7, 8})
_PARITIES: Final[frozenset[str]] = frozenset({"N", "E", "O", "M", "S"})
_STOPBITS: Final[frozenset[float]] = frozenset({1.0, 1.5, 2.0})
_ENCODINGS: Final[frozenset[str]] = frozenset({"hex", "text"})

_RX_TEXT_LIMIT: Final = 2 * 1024
_READ_CHUNK: Final = 4_096
# 单次 read 的阻塞上限：必须远小于 read_timeout_ms，否则 expect 命中也要等到读满/超时。
_READ_SLICE: Final = 0.05
_COM_PATTERN: Final = re.compile(r"COM\d+", re.IGNORECASE)

_PYSERIAL: object | None = None
_PYSERIAL_LOADED = False


class _SerialPort(Protocol):
    """`serial.Serial` 实例的最小面；真实类型来自惰性导入，无法静态引用。"""

    @property
    def in_waiting(self) -> int: ...

    def read(self, size: int) -> bytes: ...

    def write(self, data: bytes) -> int: ...

    def close(self) -> None: ...


class _ListPorts(Protocol):
    def comports(self) -> list[_PortInfo]: ...


class _PortInfo(Protocol):
    @property
    def device(self) -> str: ...

    @property
    def description(self) -> str: ...


class _SerialModule(Protocol):
    """pyserial 模块的最小面（`tools.list_ports.comports` 与 `Serial`）。"""

    tools: _Tools

    def Serial(  # noqa: N802 - 与 pyserial 的类名一致
        self,
        *,
        port: str,
        baudrate: int,
        bytesize: int,
        parity: str,
        stopbits: float,
        timeout: float,
    ) -> _SerialPort: ...


class _Tools(Protocol):
    list_ports: _ListPorts


class SerialParamError(ValueError):
    """串口参数不合法。message 直接进 `E_INVALID_PARAMS` 的说明。"""


@dataclass(frozen=True, slots=True)
class SerialParams:
    """`serial_exec` 校验后的参数。"""

    op: str
    port: str | None
    baudrate: int
    bytesize: int
    parity: str
    stopbits: float
    write: str
    encoding: str
    text_encoding: str
    expect: str | None
    read_timeout_ms: int
    max_read_bytes: int
    target: str
    confirmed: bool
    allow: list[str]
    max_read_config: int


# --------------------------------------------------------------------- 依赖


def load_pyserial() -> object | None:
    """惰性导入 pyserial；进程内缓存结果（测试可 monkeypatch 本函数）。"""
    global _PYSERIAL, _PYSERIAL_LOADED
    if not _PYSERIAL_LOADED:
        try:
            _PYSERIAL = importlib.import_module("serial")
            # `import serial` 不会带出子模块；`serial.tools.list_ports` 必须显式导入，
            # 否则真实 pyserial 上 `serial.tools` 会 AttributeError（假模块测试发现不了）。
            importlib.import_module("serial.tools.list_ports")
        except ImportError:
            _PYSERIAL = None
        _PYSERIAL_LOADED = True
    return _PYSERIAL


# --------------------------------------------------------------------- 参数


def _as_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SerialParamError(f"{name} 必须是整数")
    return value


def _parse_allow(raw: object) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)) or any(not isinstance(item, str) for item in raw):
        raise SerialParamError("allow 必须是字符串列表")
    return [str(item) for item in raw]


def _validate_port(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise SerialParamError("op=exec 时 port 必填")
    port = raw.strip()
    if ".." in port:
        raise SerialParamError(f"port 不允许包含 '..'：{port}")
    if _COM_PATTERN.fullmatch(port):
        return port.upper()
    if not port.startswith("/"):
        raise SerialParamError(f"port 必须是绝对路径或 COM 端口：{port}")
    # §1.4：先解析符号链接，再在真实路径上判 .. / 绝对路径 / 白名单。
    resolved = os.path.realpath(port)
    if ".." in resolved or not resolved.startswith("/"):
        raise SerialParamError(f"port 解析后不是合法的绝对路径：{port} -> {resolved}")
    return resolved


def parse_serial_params(raw: dict[str, object]) -> SerialParams:
    """校验并归一化参数；任何不合规都抛 `SerialParamError`（此时绝不打开端口）。"""
    op = raw.get("op")
    if not isinstance(op, str) or op not in _OPS:
        raise SerialParamError("op 只允许 list 或 exec")

    target = raw.get("target")
    if not isinstance(target, str) or target not in _TARGETS:
        raise SerialParamError("target 必填，必须显式指定 edge 或 client（串口只存在于某一台机器）")

    port = _validate_port(raw.get("port")) if op == "exec" else None

    baudrate = _as_int(raw.get("baudrate", _DEFAULT_BAUDRATE), "baudrate")
    if baudrate < 1 or baudrate > 4_000_000:
        raise SerialParamError(f"baudrate 必须在 1..4000000 之间，实际 {baudrate}")

    bytesize = _as_int(raw.get("bytesize", _DEFAULT_BYTESIZE), "bytesize")
    if bytesize not in _BYTESIZES:
        raise SerialParamError(f"bytesize 只允许 5/6/7/8，实际 {bytesize}")

    parity = raw.get("parity", _DEFAULT_PARITY)
    if not isinstance(parity, str) or parity.upper() not in _PARITIES:
        raise SerialParamError("parity 只允许 N/E/O/M/S")
    parity = parity.upper()

    stopbits_raw = raw.get("stopbits", _DEFAULT_STOPBITS)
    if isinstance(stopbits_raw, bool) or not isinstance(stopbits_raw, (int, float)):
        raise SerialParamError("stopbits 只允许 1/1.5/2")
    stopbits = float(stopbits_raw)
    if stopbits not in _STOPBITS:
        raise SerialParamError("stopbits 只允许 1/1.5/2")

    write = raw.get("write", "")
    if not isinstance(write, str):
        raise SerialParamError("write 必须是字符串")
    if write and raw.get("confirmed") is not True:
        raise SerialParamError("write 非空时需要确认：必须传 confirmed=true")

    encoding = raw.get("encoding", "hex")
    if not isinstance(encoding, str) or encoding not in _ENCODINGS:
        raise SerialParamError("encoding 只允许 hex 或 text")

    text_encoding = raw.get("text_encoding", _DEFAULT_TEXT_ENCODING)
    if not isinstance(text_encoding, str) or not text_encoding:
        raise SerialParamError("text_encoding 必须是非空编码名")

    if write:
        if encoding == "hex":
            _hex_bytes(write)
        else:
            try:
                write.encode(text_encoding)
            except (LookupError, UnicodeError) as exc:
                raise SerialParamError(f"write 无法按 {text_encoding} 编码：{exc}") from exc

    expect_raw = raw.get("expect", "")
    if expect_raw is None:
        expect_raw = ""
    if not isinstance(expect_raw, str):
        raise SerialParamError("expect 必须是正则字符串")
    expect = expect_raw or None
    if expect is not None:
        try:
            re.compile(expect)
        except re.error as exc:
            raise SerialParamError(f"expect 不是合法正则：{exc}") from exc

    read_timeout_ms = _as_int(
        raw.get("read_timeout_ms", _DEFAULT_READ_TIMEOUT_MS), "read_timeout_ms"
    )
    if read_timeout_ms < MIN_TIMEOUT_MS or read_timeout_ms > MAX_TIMEOUT_MS:
        raise SerialParamError(
            f"read_timeout_ms 必须在 {MIN_TIMEOUT_MS}..{MAX_TIMEOUT_MS} 之间，"
            f"实际 {read_timeout_ms}"
        )

    max_read_raw = (
        raw["_serial_max_read"]
        if "_serial_max_read" in raw
        else raw.get("max_read_config", MAX_READ_CAP)
    )
    max_read_config = _as_int(max_read_raw, "max_read_config")
    if max_read_config < 1 or max_read_config > MAX_READ_CAP:
        raise SerialParamError(f"max_read_config 必须在 1..{MAX_READ_CAP} 之间")

    max_read_bytes = _as_int(raw.get("max_read_bytes", max_read_config), "max_read_bytes")
    if max_read_bytes < 1 or max_read_bytes > MAX_READ_CAP:
        raise SerialParamError(f"max_read_bytes 必须在 1..{MAX_READ_CAP} 之间")
    max_read_bytes = min(max_read_bytes, max_read_config)

    return SerialParams(
        op=op,
        port=port,
        baudrate=baudrate,
        bytesize=bytesize,
        parity=parity,
        stopbits=stopbits,
        write=write,
        encoding=encoding,
        text_encoding=text_encoding,
        expect=expect,
        read_timeout_ms=read_timeout_ms,
        max_read_bytes=max_read_bytes,
        target=target,
        confirmed=raw.get("confirmed") is True,
        allow=(
            _parse_allow(raw["_serial_allow"])
            if "_serial_allow" in raw
            else _parse_allow(raw.get("allow"))
        ),
        max_read_config=max_read_config,
    )


def _hex_bytes(text: str) -> bytes:
    try:
        return bytes.fromhex(text)
    except ValueError as exc:
        raise SerialParamError(f"write 不是合法十六进制串：{text!r}") from exc


def _write_payload(params: SerialParams) -> bytes:
    if not params.write:
        return b""
    if params.encoding == "hex":
        return _hex_bytes(params.write)
    return params.write.encode(params.text_encoding)


# --------------------------------------------------------------------- 白名单


def _normalize_for_match(value: str) -> str:
    text = value.strip()
    if _COM_PATTERN.fullmatch(text):
        return text.upper()
    if text.upper().startswith("COM"):
        return text.upper()
    if text.startswith("/"):
        return os.path.realpath(text)
    return text


def _matches_allowlist(port: str, allow: list[str]) -> bool:
    candidate = _normalize_for_match(port)
    return any(fnmatch.fnmatchcase(candidate, _normalize_for_match(pattern)) for pattern in allow)


def check_allowlist(port: str, allow: list[str]) -> None:
    """默认拒绝：空白名单、通配符、未命中，三种都抛 `SerialParamError`。"""
    if not allow:
        raise SerialParamError("未配置串口白名单（serial.allow），拒绝访问串口")
    if any(item.strip() == "*" for item in allow):
        raise SerialParamError('串口白名单配置非法：不允许 "*" 通配符')
    if not _matches_allowlist(port, allow):
        raise SerialParamError(f"串口 {port} 不在白名单内")


# --------------------------------------------------------------------- 结果


def _failed(
    task: TaskMessage,
    code: ErrorCode,
    message: str,
    *,
    reason: str | None = None,
) -> ResultMessage:
    details = {"reason": reason} if reason is not None else None
    return ResultMessage(
        request_id=task.request_id,
        task_id=task.task_id,
        outcome=TaskOutcome.FAILED,
        error=ErrorObject(
            code=code,
            message=message,
            retryable=RETRYABLE[code],
            source=ErrorSource.EDGE_AGENT,
            request_id=task.request_id,
            details=details,
        ),
    )


def _succeeded(task: TaskMessage, data: dict[str, object]) -> ResultMessage:
    return ResultMessage(
        request_id=task.request_id,
        task_id=task.task_id,
        outcome=TaskOutcome.SUCCEEDED,
        data=data,
    )


def _open_reason(exc: BaseException) -> str:
    if isinstance(exc, PermissionError):
        return "permission"
    if isinstance(exc, FileNotFoundError):
        return "not_found"
    text = str(exc).lower()
    if "busy" in text or "in use" in text:
        return "busy"
    if type(exc).__name__ == "SerialException" or "could not open" in text:
        return "not_found"
    return "io"


def _single_line(payload: bytes, encoding: str) -> str:
    text = payload.decode(encoding, errors="replace")
    text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    # §1.3：连续空格折叠成一个，再去首尾，最后才截断 2 KiB。
    return re.sub(r" +", " ", text).strip()[:_RX_TEXT_LIMIT]


# --------------------------------------------------------------------- 动作


async def serial_exec_action(task: TaskMessage, sink: ProgressSink) -> ResultMessage:
    """`serial_exec` 的 handler；**不抛异常**，一切失败都折成结果帧。"""
    del sink  # 一次性动作不报进度：调用即完成，进度帧没有增量信息。
    try:
        params = parse_serial_params(task.params)
    except SerialParamError as exc:
        return _failed(task, ErrorCode.E_INVALID_PARAMS, f"serial_exec 参数非法：{exc}")

    if params.op == "list":
        return _list_ports(task, params)

    try:
        check_allowlist(cast(str, params.port), params.allow)
    except SerialParamError as exc:
        return _failed(task, ErrorCode.E_INVALID_PARAMS, f"serial_exec 参数非法：{exc}")

    serial_mod = load_pyserial()
    if serial_mod is None:
        return _failed(
            task,
            ErrorCode.E_TASK_NOT_STARTED,
            "未安装 pyserial：串口能力为可选依赖，请在目标机器安装后再执行",
        )
    return await _exec(task, params, cast(_SerialModule, serial_mod))


def _list_ports(task: TaskMessage, params: SerialParams) -> ResultMessage:
    # P12-028：能力缺失必须先于白名单判空——否则会伪造「成功但空列表」。
    serial_mod = load_pyserial()
    if serial_mod is None:
        return _failed(
            task,
            ErrorCode.E_TASK_NOT_STARTED,
            "未安装 pyserial：串口能力为可选依赖，请在目标机器安装后再执行",
        )
    if any(item.strip() == "*" for item in params.allow):
        return _failed(
            task,
            ErrorCode.E_INVALID_PARAMS,
            'serial_exec 参数非法：串口白名单配置非法，不允许 "*" 通配符',
        )
    if not params.allow:
        return _succeeded(task, {"op": "list", "ports": [], "allow_configured": False})

    module = cast(_SerialModule, serial_mod)
    ports: list[dict[str, object]] = []
    for info in module.tools.list_ports.comports():
        device = str(getattr(info, "device", ""))
        if _matches_allowlist(device, params.allow):
            ports.append(
                {"device": device, "description": str(getattr(info, "description", "") or "")}
            )
    return _succeeded(task, {"op": "list", "ports": ports, "allow_configured": True})


async def _exec(
    task: TaskMessage, params: SerialParams, serial_mod: _SerialModule
) -> ResultMessage:
    started = time.monotonic()
    port = cast(str, params.port)
    try:
        ser = serial_mod.Serial(
            port=port,
            baudrate=params.baudrate,
            bytesize=params.bytesize,
            parity=params.parity,
            stopbits=params.stopbits,
            timeout=_READ_SLICE,
        )
    except Exception as exc:  # noqa: BLE001 - 打开失败必须变成结果帧
        reason = _open_reason(exc)
        return _failed(
            task,
            ErrorCode.E_TASK_FAILED,
            f"打开串口 {port} 失败：{exc}",
            reason=reason,
        )

    try:
        written = 0
        payload = _write_payload(params)
        if payload:
            written = int(ser.write(payload) or len(payload))
        rx, matched, truncated = _read_until(ser, params)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 读写异常同样折成结果帧
        return _failed(
            task,
            ErrorCode.E_TASK_FAILED,
            f"串口 {port} 读写失败：{exc}",
            reason="io",
        )
    finally:
        # 一次性语义：无论成败都必须关端口；关闭失败不覆盖已有结论。
        with contextlib.suppress(Exception):
            ser.close()

    elapsed_ms = max(int((time.monotonic() - started) * 1000), 0)
    data: dict[str, object] = {
        "op": "exec",
        "rx_hex": rx.hex(" "),
        "rx_text": _single_line(rx, params.text_encoding),
        "bytes_written": written,
        "elapsed_ms": elapsed_ms,
        "truncated": truncated,
    }
    if params.expect is not None:
        data["matched"] = matched
    return _succeeded(task, data)


def _read_until(ser: _SerialPort, params: SerialParams) -> tuple[bytes, bool, bool]:
    """读到 `expect` 命中、读满上限或超时；返回 `(rx, matched, truncated)`。"""
    cap = params.max_read_bytes
    pattern = re.compile(params.expect) if params.expect is not None else None
    deadline = time.monotonic() + params.read_timeout_ms / 1000
    buffer = bytearray()
    matched = False
    truncated = False

    while True:
        remaining = cap - len(buffer)
        if remaining <= 0:
            truncated = bool(getattr(ser, "in_waiting", 0)) or truncated
            break
        # 只读「已经到手的字节」，没有就阻塞一个切片——保证 expect 一命中就返回。
        try:
            waiting = int(getattr(ser, "in_waiting", 0) or 0)
        except Exception:  # noqa: BLE001 - 假对象可能没有该属性
            waiting = 0
        want = min(_READ_CHUNK, remaining, waiting or 1)
        read_started = time.monotonic()
        chunk = ser.read(want)
        if not chunk:
            # 空读只是「这一片没有数据」，不等于整段读超时：真机常在收到命令后
            # 100–500ms 才回包，提前 break 会让 read_timeout_ms 形同虚设。
            now = time.monotonic()
            if now >= deadline:
                break
            # 真机 read 自己会阻塞到 timeout；但驱动/假对象可能立刻返回空，
            # 此时补一段让出来，避免在 deadline 前忙等满 CPU。
            if now - read_started < _READ_SLICE / 2:
                time.sleep(min(_READ_SLICE / 2, max(deadline - now, 0.0)))
            continue
        buffer.extend(chunk[:remaining])
        if len(chunk) > remaining:
            truncated = True
        if pattern is not None:
            decoded = bytes(buffer).decode(params.text_encoding, "replace")
            if pattern.search(decoded):
                matched = True
                break
        if len(buffer) >= cap:
            truncated = bool(getattr(ser, "in_waiting", 0)) or truncated
            break
        if time.monotonic() >= deadline:
            break

    return bytes(buffer), matched, truncated
