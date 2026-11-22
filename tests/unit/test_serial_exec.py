"""R12 / P12-002~019：`serial_exec` 的动作核心（假 pyserial 注入）。

真机不在单测里：`load_pyserial` 被 monkeypatch 成一个记录调用的假模块，
既可以断言写出的字节、读的节奏、`close()` 次数，也能注入打开/读写异常。
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from coglink.actions import serial_exec
from coglink.actions.serial_exec import (
    MAX_READ_CAP,
    MAX_TIMEOUT_MS,
    MIN_TIMEOUT_MS,
    SerialParamError,
    check_allowlist,
    parse_serial_params,
    serial_exec_action,
)
from coglink.common.ids import new_conn_id, new_request_id, new_task_id
from coglink.edge.runner import ProgressSink
from coglink.protocol.errors import ErrorCode, ErrorSource
from coglink.protocol.ws import ProgressMessage, ResultMessage, TaskMessage, TaskOutcome


class SerialException(Exception):
    """模拟 pyserial 的 `SerialException`（按类名识别，不依赖真实包）。"""


class FakePortInfo:
    def __init__(self, device: str, description: str = "") -> None:
        self.device = device
        self.description = description


class FakeSerialPort:
    def __init__(
        self,
        rx: bytes = b"",
        *,
        fail: BaseException | None = None,
        write_error: BaseException | None = None,
    ) -> None:
        self._rx = rx
        self._pos = 0
        self._fail = fail
        self._write_error = write_error
        self.writes: list[bytes] = []
        self.read_sizes: list[int] = []
        self.closed = 0

    @property
    def in_waiting(self) -> int:
        return max(len(self._rx) - self._pos, 0)

    def read(self, size: int) -> bytes:
        if self._fail is not None:
            raise self._fail
        self.read_sizes.append(size)
        chunk = self._rx[self._pos : self._pos + size]
        self._pos += len(chunk)
        return chunk

    def write(self, data: bytes) -> int:
        if self._write_error is not None:
            raise self._write_error
        self.writes.append(bytes(data))
        return len(data)

    def close(self) -> None:
        self.closed += 1


class FakeSerialModule:
    def __init__(
        self,
        *,
        ports: list[FakePortInfo] | None = None,
        rx: bytes = b"",
        open_error: BaseException | None = None,
        read_error: BaseException | None = None,
        write_error: BaseException | None = None,
    ) -> None:
        self.created: list[FakeSerialPort] = []
        self.serial_kwargs: list[dict[str, object]] = []
        self.tools = SimpleNamespace(list_ports=SimpleNamespace(comports=lambda: list(ports or [])))
        self._rx = rx
        self._open_error = open_error
        self._read_error = read_error
        self._write_error = write_error
        self.Serial = self._factory  # type: ignore[assignment]

    def _factory(self, **kwargs: object) -> FakeSerialPort:
        self.serial_kwargs.append(kwargs)
        if self._open_error is not None:
            raise self._open_error
        port = FakeSerialPort(self._rx, fail=self._read_error, write_error=self._write_error)
        self.created.append(port)
        return port


def _task(params: dict[str, object]) -> TaskMessage:
    return TaskMessage(
        request_id=new_request_id(),
        task_id=new_task_id(),
        conn_id=new_conn_id(),
        action="serial_exec",
        params=params,
        heartbeat_interval_ms=0,
        deadline_ms=1_800_000,
        stale_ttl_ms=60_000,
    )


def _sink() -> ProgressSink:
    async def _collect(_: ProgressMessage) -> None:
        return None

    return ProgressSink(task_id=new_task_id(), send=_collect)


def _exec_params(**overrides: object) -> dict[str, object]:
    params: dict[str, object] = {
        "op": "exec",
        "port": "/dev/ttyUSB0",
        "target": "edge",
        "allow": ["/dev/ttyUSB*"],
    }
    params.update(overrides)
    return params


async def _run(params: dict[str, object], fake: object) -> ResultMessage:
    return await serial_exec_action(_task(params), _sink())


# --------------------------------------------------------------------- 白名单 / 列表


async def test_list_filters_by_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    """P12-002：只返回白名单内端口；未配置白名单返回空且 allow_configured=false。"""
    fake = FakeSerialModule(
        ports=[FakePortInfo("/dev/ttyUSB0", "USB Serial"), FakePortInfo("/dev/ttyS0", "ttyS0")]
    )
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    result = await _run({"op": "list", "target": "edge", "allow": ["/dev/ttyUSB*"]}, fake)
    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data == {
        "op": "list",
        "ports": [{"device": "/dev/ttyUSB0", "description": "USB Serial"}],
        "allow_configured": True,
    }

    empty = await _run({"op": "list", "target": "edge"}, FakeSerialModule())
    assert empty.data == {"op": "list", "ports": [], "allow_configured": False}


async def test_no_allowlist_rejects(monkeypatch: pytest.MonkeyPatch) -> None:
    """P12-003：空白名单 → E_INVALID_PARAMS，且不打开端口。"""
    fake = FakeSerialModule()
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    result = await _run({"op": "exec", "port": "/dev/ttyUSB0", "target": "edge"}, fake)

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_INVALID_PARAMS
    assert "未配置串口白名单" in result.error.message
    assert fake.serial_kwargs == [], "校验失败必须先于打开端口"


async def test_wildcard_allow_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """P12-004：allow=["*"] 是配置非法，exec 与 list 都不放行。"""
    fake = FakeSerialModule(ports=[FakePortInfo("/dev/ttyUSB0")])
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    exec_result = await _run(_exec_params(allow=["*"]), fake)
    assert exec_result.outcome is TaskOutcome.FAILED
    assert exec_result.error is not None
    assert exec_result.error.code is ErrorCode.E_INVALID_PARAMS
    assert "通配" in exec_result.error.message
    assert fake.serial_kwargs == []

    list_result = await _run({"op": "list", "target": "edge", "allow": ["*"]}, fake)
    assert list_result.outcome is TaskOutcome.FAILED

    with pytest.raises(SerialParamError):
        check_allowlist("/dev/ttyUSB0", ["*"])


async def test_path_escape_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """P12-005：含 `..` 或非绝对路径 → E_INVALID_PARAMS，不打开端口。"""
    fake = FakeSerialModule()
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    for bad in ("/dev/../etc/passwd", "dev/ttyUSB0", "ttyUSB0"):
        result = await _run(_exec_params(port=bad), fake)
        assert result.outcome is TaskOutcome.FAILED
        assert result.error is not None
        assert result.error.code is ErrorCode.E_INVALID_PARAMS
        with pytest.raises(SerialParamError):
            parse_serial_params(_exec_params(port=bad))
    assert fake.serial_kwargs == []


async def test_port_not_allowlisted(monkeypatch: pytest.MonkeyPatch) -> None:
    """P12-006：端口不在白名单 → message 含「不在白名单」。"""
    fake = FakeSerialModule()
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    result = await _run(_exec_params(port="/dev/ttyS0"), fake)

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_INVALID_PARAMS
    assert "不在白名单" in result.error.message
    assert fake.serial_kwargs == []


# --------------------------------------------------------------------- 一次性 / 关端口


async def test_port_closed_after_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """P12-007：调用结束（成功或读写失败）端口必被关闭一次。"""
    ok = FakeSerialModule(rx=b"ready")
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: ok)
    result = await _run(_exec_params(), ok)
    assert result.outcome is TaskOutcome.SUCCEEDED
    assert len(ok.created) == 1
    assert ok.created[0].closed == 1

    broken = FakeSerialModule(read_error=OSError("usb unplugged"))
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: broken)
    failed = await _run(_exec_params(), broken)
    assert failed.outcome is TaskOutcome.FAILED
    assert broken.created[0].closed == 1, "异常路径同样必须 close()"


# --------------------------------------------------------------------- 写


async def test_hex_write_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    """P12-008：`"01 03 00 00"` → 4 字节；非法 hex 是参数错误。"""
    fake = FakeSerialModule()
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    result = await _run(_exec_params(write="01 03 00 00", confirmed=True, encoding="hex"), fake)

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert fake.created[0].writes == [bytes.fromhex("01030000")]
    assert result.data is not None
    assert result.data["bytes_written"] == 4

    before = len(fake.serial_kwargs)
    bad = await _run(_exec_params(write="zz", confirmed=True, encoding="hex"), fake)
    assert bad.outcome is TaskOutcome.FAILED
    assert bad.error is not None
    assert bad.error.code is ErrorCode.E_INVALID_PARAMS
    assert len(fake.serial_kwargs) == before


async def test_text_write_encoding(monkeypatch: pytest.MonkeyPatch) -> None:
    """P12-009：`encoding=text` 按 `text_encoding` 编码写入。"""
    fake = FakeSerialModule()
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    result = await _run(
        _exec_params(write="中文", confirmed=True, encoding="text", text_encoding="gbk"),
        fake,
    )

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert fake.created[0].writes == ["中文".encode("gbk")]
    assert result.data is not None
    assert result.data["bytes_written"] == len("中文".encode("gbk"))


async def test_write_requires_confirm(monkeypatch: pytest.MonkeyPatch) -> None:
    """P12-013：write 非空但缺 confirmed → message 含「需要确认」，不打开端口。"""
    fake = FakeSerialModule()
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    result = await _run(_exec_params(write="01", encoding="hex"), fake)

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_INVALID_PARAMS
    assert "需要确认" in result.error.message
    assert fake.serial_kwargs == []


# --------------------------------------------------------------------- expect / 读


async def test_expect_match_early_return(monkeypatch: pytest.MonkeyPatch) -> None:
    """P12-010：命中 expect 立即返回，不等满超时。"""
    fake = FakeSerialModule(rx=b"booting...\r\npong\r\n")
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    result = await _run(_exec_params(expect="pong", read_timeout_ms=MAX_TIMEOUT_MS), fake)

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data is not None
    assert result.data["matched"] is True
    assert result.data["elapsed_ms"] < 1000
    assert len(fake.created[0].read_sizes) == 1, "命中后不该继续读"


async def test_read_size_capped_by_available_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    """P12-010：`read()` 只能要「已经到手的字节」。

    真机上 `serial.Serial.read(n)` 会阻塞到读满 n 或超时——若按 4096 要，
    `expect` 即便马上命中也要等满 `read_timeout_ms`。这条测试钉死这个回归：
    可读字节只有 64 时，任何一次 `read` 的 size 都不得大于 64。
    """
    payload = b"pong" + b" " * 60
    fake = FakeSerialModule(rx=payload)
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    result = await _run(
        _exec_params(
            write="ping", encoding="text", expect="pong", read_timeout_ms=3000, confirmed=True
        ),
        fake,
    )

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data is not None
    assert result.data["matched"] is True
    sizes = fake.created[0].read_sizes
    assert sizes, "至少读一次"
    assert all(size <= len(payload) for size in sizes), sizes


async def test_expect_timeout_not_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """P12-011：expect 未命中 → matched=false，仍是成功执行，不是动作失败。"""
    fake = FakeSerialModule(rx=b"")
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    result = await _run(_exec_params(expect="pong", read_timeout_ms=MIN_TIMEOUT_MS), fake)

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.error is None
    assert result.data is not None
    assert result.data["matched"] is False
    assert result.data["rx_hex"] == ""
    # 静默设备也必须读满 read_timeout_ms（MF-2）：以前 50ms 就返回。
    assert result.data["elapsed_ms"] >= MIN_TIMEOUT_MS - 20


class _DelayedSerialPort:
    """模拟真机：`read()` 阻塞一个切片；`reply_after_s` 之前一律返回空。"""

    _SLICE = 0.05

    def __init__(self, payload: bytes, reply_after_s: float) -> None:
        self._payload = payload
        self._reply_after = reply_after_s
        self._started: float | None = None
        self._pos = 0
        self.closed = 0

    def _ready(self) -> bool:
        if self._started is None:
            return False
        return time.monotonic() - self._started >= self._reply_after

    @property
    def in_waiting(self) -> int:
        return len(self._payload) - self._pos if self._ready() else 0

    def read(self, size: int) -> bytes:
        if self._started is None:
            self._started = time.monotonic()
        time.sleep(self._SLICE)
        if not self._ready():
            return b""
        chunk = self._payload[self._pos : self._pos + size]
        self._pos += len(chunk)
        return chunk

    def write(self, data: bytes) -> int:
        return len(data)

    def close(self) -> None:
        self.closed += 1


class _DelayedSerialModule:
    tools = SimpleNamespace(list_ports=SimpleNamespace(comports=lambda: []))

    def __init__(self, port: _DelayedSerialPort) -> None:
        self._port = port
        self.created: list[_DelayedSerialPort] = []

    def Serial(self, **kwargs: object) -> _DelayedSerialPort:  # noqa: N802 - 对齐 pyserial
        del kwargs
        self.created.append(self._port)
        return self._port


async def test_expect_late_reply_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    """MF-2：设备 200ms 后才回包，`read_timeout_ms=1000` 仍要命中。"""
    fake = _DelayedSerialModule(_DelayedSerialPort(b"pong", reply_after_s=0.2))
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    result = await _run(_exec_params(expect="pong", read_timeout_ms=1000), fake)

    assert result.data is not None
    assert result.data["matched"] is True
    assert result.data["rx_hex"] == "70 6f 6e 67"
    assert result.data["elapsed_ms"] < 1000


async def test_silent_device_waits_full_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """MF-2 / P12-011：静默设备必须等满 `read_timeout_ms`，不能提前 break。"""
    fake = _DelayedSerialModule(_DelayedSerialPort(b"", reply_after_s=60.0))
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    result = await _run(_exec_params(expect="pong", read_timeout_ms=1000), fake)

    assert result.data is not None
    assert result.data["matched"] is False
    assert result.data["rx_hex"] == ""
    assert result.data["elapsed_ms"] >= 800


async def test_read_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    """P12-012：读满 max_read_bytes 后截断，rx_hex 长度受控。"""
    fake = FakeSerialModule(rx=b"A" * 32)
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    result = await _run(_exec_params(max_read_bytes=8), fake)

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data is not None
    assert result.data["truncated"] is True
    assert result.data["rx_hex"] == (b"A" * 8).hex(" ")
    assert result.data["rx_text"] == "A" * 8


# --------------------------------------------------------------------- 参数 / 依赖 / 打开失败


@pytest.mark.parametrize(
    "overrides",
    [
        {"baudrate": 0},
        {"baudrate": 4_000_001},
        {"bytesize": 9},
        {"parity": "X"},
        {"stopbits": 3},
        {"read_timeout_ms": MIN_TIMEOUT_MS - 1},
        {"read_timeout_ms": MAX_TIMEOUT_MS + 1},
        {"max_read_bytes": MAX_READ_CAP + 1},
        {"encoding": "utf8"},
        {"expect": "(["},
    ],
)
async def test_param_bounds(monkeypatch: pytest.MonkeyPatch, overrides: dict[str, object]) -> None:
    """P12-014：越界/非法参数 → E_INVALID_PARAMS，不打开端口。"""
    fake = FakeSerialModule()
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    result = await _run(_exec_params(**overrides), fake)

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_INVALID_PARAMS
    assert fake.serial_kwargs == []


@pytest.mark.parametrize("overrides", [{"bytesize": 9}, {"parity": "X"}, {"stopbits": 3}])
async def test_frame_params_bounds(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, object]
) -> None:
    """P12-025：帧参数（bytesize/parity/stopbits）越界 → E_INVALID_PARAMS，不打开端口。"""
    fake = FakeSerialModule()
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    result = await _run(_exec_params(**overrides), fake)

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_INVALID_PARAMS
    assert fake.serial_kwargs == []


async def test_result_fields_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    """P12-026：exec 七字段且无 allow_configured；list 三字段且端口键恰为两项。"""
    fake = FakeSerialModule(rx=b"hello", ports=[FakePortInfo("/dev/ttyUSB0", "USB Serial")])
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    result = await _run(_exec_params(expect="hello"), fake)
    assert result.data is not None
    assert set(result.data) == {
        "op",
        "matched",
        "rx_hex",
        "rx_text",
        "bytes_written",
        "elapsed_ms",
        "truncated",
    }
    assert "allow_configured" not in result.data

    listed = await _run({"op": "list", "target": "edge", "allow": ["/dev/ttyUSB*"]}, fake)
    assert listed.data is not None
    assert set(listed.data) == {"op", "ports", "allow_configured"}
    ports = listed.data["ports"]
    assert isinstance(ports, list)
    assert ports
    assert all(set(port) == {"device", "description"} for port in ports)


async def test_config_max_read_applies(monkeypatch: pytest.MonkeyPatch) -> None:
    """P12-027：配置 1024、请求 4096 → 实际只读 1024 且标记 truncated。"""
    fake = FakeSerialModule(rx=b"A" * 4096)
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    params = _exec_params(max_read_bytes=4096)
    params["_serial_max_read"] = 1024

    result = await _run(params, fake)

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data is not None
    assert result.data["truncated"] is True
    assert len(str(result.data["rx_hex"]).split(" ")) == 1024


async def test_missing_pyserial_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """P12-028：未装 pyserial 时 op=list 也必须 E_TASK_NOT_STARTED（即使无白名单）。"""
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: None)

    result = await _run({"op": "list", "target": "edge"}, FakeSerialModule())

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_TASK_NOT_STARTED
    assert "未安装 pyserial" in result.error.message


async def test_close_on_exception_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    """P12-030：非法正则不打开端口；读/写异常各 close 恰好一次并返回结构化错误。"""
    fake = FakeSerialModule()
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)
    bad_expect = await _run(_exec_params(expect="(["), fake)
    assert bad_expect.outcome is TaskOutcome.FAILED
    assert bad_expect.error is not None
    assert bad_expect.error.code is ErrorCode.E_INVALID_PARAMS
    assert fake.created == [], "非法正则在校验阶段拒绝，端口不应被打开"

    read_broken = FakeSerialModule(read_error=SerialException("rx boom"))
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: read_broken)
    read_result = await _run(_exec_params(), read_broken)
    assert read_result.outcome is TaskOutcome.FAILED
    assert read_result.error is not None
    assert read_result.error.code is ErrorCode.E_TASK_FAILED
    assert read_broken.created[0].closed == 1

    write_broken = FakeSerialModule(write_error=SerialException("tx boom"))
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: write_broken)
    write_result = await _run(
        _exec_params(write="ping", encoding="text", confirmed=True), write_broken
    )
    assert write_result.outcome is TaskOutcome.FAILED
    assert write_result.error is not None
    assert write_result.error.code is ErrorCode.E_TASK_FAILED
    assert write_broken.created[0].closed == 1


def test_windows_com_matching() -> None:
    """P12-031：COM 端口大小写不敏感；COM 端口不会命中 POSIX 白名单。"""
    check_allowlist("COM3", ["COM[0-9]*"])
    check_allowlist("com3", ["COM[0-9]*"])
    with pytest.raises(SerialParamError):
        check_allowlist("COM3", ["/dev/*"])


async def test_posix_realpath_resolves_symlink(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """§1.4：POSIX 先 realpath 再匹配；指向白名单外的符号链接必须被拒。"""
    target = tmp_path / "outside"
    target.write_text("x", encoding="utf-8")
    link = tmp_path / "ttyLINK"
    link.symlink_to(target)
    fake = FakeSerialModule()
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    result = await _run(_exec_params(port=str(link), allow=[str(tmp_path / "tty*")]), fake)

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_INVALID_PARAMS
    assert "不在白名单" in result.error.message
    assert fake.serial_kwargs == []


async def test_rx_text_collapse_and_strip(monkeypatch: pytest.MonkeyPatch) -> None:
    """§1.3：换行转空格、连续空格折叠、去首尾，再截断。"""
    fake = FakeSerialModule(rx=b"  a  b\r\n\r\nc  ")
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    result = await _run(_exec_params(), fake)

    assert result.data is not None
    assert result.data["rx_text"] == "a b c"


def test_serial_whitelisted_in_packaging(tmp_path: Path) -> None:
    """P12-032：serial.md 在打包白名单内；client 样例含 serial 段且能加载。"""
    from tools.release_common import _SKILL_FILES

    from coglink.common.config import load_client_config

    assert "skills/remote/references/serial.md" in _SKILL_FILES

    root = Path(__file__).resolve().parents[2]
    sample = root / "ops" / "examples" / "client.yaml"
    text = sample.read_text(encoding="utf-8")
    assert "serial:" in text
    assert load_client_config(sample).serial.allow == []

    custom = tmp_path / "client.yaml"
    custom.write_text(
        "version: 1\n"
        "client:\n  id: client-serial\n  name: serial\n"
        "center:\n"
        "  ws_url: ws://127.0.0.1:8080/ws/v1/client\n"
        "  api_url: http://127.0.0.1:8080/api/v1\n"
        "credentials:\n  token_store: inline\n  token: test-token\n"
        "knowledge:\n  node_id: client-serial\n"
        "logging:\n  file: client.log\n"
        "serial:\n  allow:\n    - /dev/ttyUSB*\n  max_read_bytes: 1024\n",
        encoding="utf-8",
    )
    config = load_client_config(custom)
    assert config.serial.allow == ["/dev/ttyUSB*"]
    assert config.serial.max_read_bytes == 1024


async def test_missing_pyserial(monkeypatch: pytest.MonkeyPatch) -> None:
    """P12-015：未安装 pyserial → E_TASK_NOT_STARTED，不抛异常。"""
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: None)

    result = await _run(_exec_params(), FakeSerialModule())

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_TASK_NOT_STARTED
    assert "未安装 pyserial" in result.error.message
    assert result.error.source is ErrorSource.EDGE_AGENT


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (PermissionError("access denied"), "permission"),
        (OSError("device busy"), "busy"),
        (OSError("resource in use"), "busy"),
        (SerialException("could not open port /dev/ttyS1"), "not_found"),
    ],
)
async def test_open_failure_reasons(
    monkeypatch: pytest.MonkeyPatch, error: BaseException, reason: str
) -> None:
    """P12-016：打开失败 → E_TASK_FAILED + details.reason 三类区分。"""
    fake = FakeSerialModule(open_error=error)
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    result = await _run(_exec_params(), fake)

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_TASK_FAILED
    assert result.error.details == {"reason": reason}
    assert fake.created == []


async def test_result_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    """P12-017：结果字段固定；rx_text 单行化且 ≤ 2 KiB。"""
    fake = FakeSerialModule(rx=b"A" * 3000 + b"\r\nend")
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    result = await _run(_exec_params(expect="A"), fake)

    assert result.data is not None
    assert set(result.data) == {
        "op",
        "matched",
        "rx_hex",
        "rx_text",
        "bytes_written",
        "elapsed_ms",
        "truncated",
    }
    text = str(result.data["rx_text"])
    assert "\n" not in text and "\r" not in text
    assert len(text) <= 2048
    assert result.data["bytes_written"] == 0


async def test_requires_explicit_target(monkeypatch: pytest.MonkeyPatch) -> None:
    """P12-018：缺 target → E_INVALID_PARAMS，且不打开端口。"""
    fake = FakeSerialModule()
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    result = await _run({"op": "exec", "port": "/dev/ttyUSB0", "allow": ["/dev/ttyUSB*"]}, fake)

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_INVALID_PARAMS
    assert "target" in result.error.message
    assert fake.serial_kwargs == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"op": "shell"},
        {"op": ""},
        {"baudrate": -1},
    ],
)
async def test_invalid_params_not_persisted(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, object]
) -> None:
    """P12-019：非法参数明确失败、data 为空，不会被当成成功落库。"""
    fake = FakeSerialModule()
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    result = await _run(_exec_params(**overrides), fake)

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_INVALID_PARAMS
    assert result.data is None, "失败结果不得带 data，避免被落库成成功"
    assert fake.serial_kwargs == []


async def test_injected_allow_takes_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    """配置注入的 `_serial_allow` 优先于入参 `allow`：空注入即默认拒绝。"""
    fake = FakeSerialModule()
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: fake)

    params = _exec_params(allow=["/dev/ttyUSB*"])
    params["_serial_allow"] = []
    params["_serial_max_read"] = 1024

    result = await _run(params, fake)

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_INVALID_PARAMS
    assert "未配置串口白名单" in result.error.message
    assert fake.serial_kwargs == []


@pytest.mark.skipif(serial_exec.load_pyserial() is None, reason="本机未安装 pyserial（可选依赖）")
def test_real_pyserial_exposes_tools_list_ports() -> None:
    """真实 pyserial 上 `serial.tools.list_ports` 必须可用。

    `import serial` 不带子模块；只导入 `serial` 时 `serial.tools` 会 AttributeError，
    而假模块自带 `tools`，所以这条只能对真实模块断言。
    """
    module = serial_exec.load_pyserial()
    assert module is not None
    assert hasattr(module, "tools")
    assert hasattr(module.tools, "list_ports")
    assert callable(module.tools.list_ports.comports)


async def test_exec_without_port_is_invalid_params_not_keyerror() -> None:
    """R18-B2：`op=exec` 缺 port 必须回 E_INVALID_PARAMS，不能抛 KeyError 穿透 handler。"""
    result = await _run({"op": "exec", "target": "client"}, FakeSerialModule())

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_INVALID_PARAMS
    assert "port" in result.error.message
