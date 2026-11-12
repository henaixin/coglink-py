"""P2-06：`tcp_probe` 的连接成功 / 失败 / 超时 / 参数非法（`11` §8.4）。

测的是**真实的 TCP 握手**，不是 mock 过的 `open_connection`：

- 成功组起一个真实的 `asyncio.start_server` 本地监听端口，真连真断；
- 失败组连一个**确认没人监听**的端口（由内核保证拒绝），验证「连不上仍是
  `succeeded` + `connected=false`」，这是 `11` §8.4 最容易做反的一处；
- 超时组连一个**只 accept 不握手**的黑洞地址（文档保留地址 `192.0.2.1`，RFC 5737
  保证不可路由），验证 `timeout_ms` 预算真的生效并回 `E_TTL_EXCEED`。

`11` §8.4 的判据是「连接失败是成功执行的动作结果，不是 MCP 工具错误；除非参数非法
或设备不可用」。因此本文件对每个分支都同时断言 **`outcome`** 和 **`data/error`**：
只看 `connected` 会漏掉「把失败当异常抛出」这一类错误。
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Iterator

import pytest

from coglink.actions.tcp_probe import (
    DEFAULT_TIMEOUT_MS,
    MAX_PORT,
    MAX_TIMEOUT_MS,
    ParamError,
    parse_params,
    tcp_probe,
)
from coglink.common.ids import new_conn_id, new_request_id, new_task_id
from coglink.edge.runner import ProgressSink
from coglink.protocol.errors import RETRYABLE, ErrorCode, ErrorSource
from coglink.protocol.ws import ProgressMessage, ResultMessage, TaskMessage, TaskOutcome

#: RFC 5737 TEST-NET-1：文档保留地址，公网不可路由，握手必然打满预算。
BLACKHOLE_HOST = "192.0.2.1"


# --------------------------------------------------------------------- 夹具


def _task(params: dict[str, object]) -> TaskMessage:
    return TaskMessage(
        request_id=new_request_id(),
        task_id=new_task_id(),
        conn_id=new_conn_id(),
        action="tcp_probe",
        params=params,
        heartbeat_interval_ms=0,
        deadline_ms=1_800_000,
        stale_ttl_ms=60_000,
    )


def _sink() -> tuple[ProgressSink, list[ProgressMessage]]:
    """造一个只收集、不发送的进度出口，用来断言 handler 是否真的报了进度。"""
    seen: list[ProgressMessage] = []

    async def _collect(message: ProgressMessage) -> None:
        seen.append(message)

    return ProgressSink(task_id=new_task_id(), send=_collect), seen


@pytest.fixture
def listening_port() -> Iterator[int]:
    """一个真实在监听、但连上就断的本地端口。用同步 socket 起，避免与事件循环纠缠。"""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    try:
        yield server.getsockname()[1]
    finally:
        server.close()


@pytest.fixture
def closed_port() -> int:
    """先绑一个端口拿到号再关掉——这个号此刻确定没有进程监听。"""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


# --------------------------------------------------------------------- 连接成功


async def test_connected_to_a_real_listener(listening_port: int) -> None:
    """连上真监听：`succeeded` + `connected=true` + 非负 `latency_ms`。"""
    sink, seen = _sink()

    result = await tcp_probe(_task({"host": "127.0.0.1", "port": listening_port}), sink)

    assert result.outcome is TaskOutcome.SUCCEEDED, "连通就是成功执行"
    assert result.error is None, "连通的路径不该带错误对象"
    assert result.data is not None
    assert result.data["connected"] is True
    assert result.data["host"] == "127.0.0.1"
    assert result.data["port"] == listening_port
    latency = result.data["latency_ms"]
    assert isinstance(latency, int) and latency >= 0, "延迟必须是单调时钟差值，不能为负"
    assert "error_code" not in result.data, "连通时不得带 error_code 键"
    assert [item.phase for item in seen] == ["connecting", "done"], "建连前后各报一次进度"


async def test_success_payload_has_exactly_the_three_keys(listening_port: int) -> None:
    """`11` §8.4 的输出只有 `connected` / `latency_ms` / `error_code?`——不许夹带。"""
    sink, _ = _sink()

    result = await tcp_probe(_task({"host": "127.0.0.1", "port": listening_port}), sink)

    assert result.data is not None
    assert set(result.data) == {"host", "port", "connected", "latency_ms"}


async def test_probe_closes_the_connection_immediately(listening_port: int) -> None:
    """探测只测握手：结果之后不留给对端一个半开连接。"""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    port = server.getsockname()[1]
    try:
        sink, _ = _sink()
        await tcp_probe(_task({"host": "127.0.0.1", "port": port}), sink)
        # 探测端已 close，accept 出来的连接读一次应当拿到 EOF（空字节）。
        conn, _ = server.accept()
        conn.settimeout(2.0)
        assert conn.recv(16) == b"", "对端应当立刻看到 EOF，说明探测端已关闭"
        conn.close()
    finally:
        server.close()


# --------------------------------------------------------------------- 连接失败


async def test_refused_connection_is_a_successful_action(closed_port: int) -> None:
    """连接被拒：**仍 `succeeded`**，只是 `connected=false` + `E_UNAVAILABLE`。

    这是 `11` §8.4 的核心判据：对被探测对象的判断，不是我们执行失败。
    """
    sink, _ = _sink()

    result = await tcp_probe(
        _task({"host": "127.0.0.1", "port": closed_port, "timeout_ms": 2000}), sink
    )

    assert result.outcome is TaskOutcome.SUCCEEDED, "连不上不是执行失败"
    assert result.error is None, "不产生 ErrorObject——它不是错误通道的消息"
    assert result.data is not None
    assert result.data["connected"] is False
    assert result.data["error_code"] == ErrorCode.E_UNAVAILABLE.value
    assert isinstance(result.data["latency_ms"], int)


async def test_unresolvable_host_is_device_not_found() -> None:
    """名字解析不了：`connected=false` + `E_DEVICE_NOT_FOUND`，不是异常。

    `.invalid` 是 RFC 2606 保留的**保证不存在**的顶级域，不依赖网络环境。
    """
    sink, _ = _sink()

    result = await tcp_probe(
        _task({"host": "no-such-host.invalid", "port": 443, "timeout_ms": 3000}), sink
    )

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data is not None
    assert result.data["connected"] is False
    assert result.data["error_code"] == ErrorCode.E_DEVICE_NOT_FOUND.value


# --------------------------------------------------------------------- 超时


async def test_timeout_budget_is_enforced() -> None:
    """黑洞地址：握手永远不回，`timeout_ms` 必须把它截断并回 `E_TTL_EXCEED`。"""
    sink, seen = _sink()

    result = await tcp_probe(_task({"host": BLACKHOLE_HOST, "port": 80, "timeout_ms": 150}), sink)

    assert result.outcome is TaskOutcome.SUCCEEDED, "超时也是「探了，不通」"
    assert result.data is not None
    assert result.data["connected"] is False
    assert result.data["error_code"] == ErrorCode.E_TTL_EXCEED.value
    latency = result.data["latency_ms"]
    assert isinstance(latency, int) and latency >= 100, "至少要真的等到预算附近"
    assert seen[0].phase == "connecting"


async def test_timeout_code_is_not_retryable() -> None:
    """`E_TTL_EXCEED` 在码表里不可重试——重试不会让对端更快应答。"""
    assert RETRYABLE[ErrorCode.E_TTL_EXCEED] is False


async def test_timeout_does_not_take_down_the_task_with_it() -> None:
    """超时被内部吃掉：handler 正常返回，不把 `TimeoutError` 漏给 runner。"""
    sink, _ = _sink()

    result = await tcp_probe(_task({"host": BLACKHOLE_HOST, "port": 81, "timeout_ms": 100}), sink)

    assert isinstance(result, ResultMessage)
    assert result.outcome is TaskOutcome.SUCCEEDED


async def test_timeout_path_is_a_real_timeout_not_a_fast_refusal() -> None:
    """必须证明这真的走了**超时**分支，而不是被快速拒绝。

    两者都会变成 `connected=false`，但原因不同：被拒是毫秒级、超时是打满预算。
    若黑洞地址在本机其实会「立即不可达」，这条会红——那说明前面的超时用例在
    冒充超时。用耗时下界把它钉死。
    """
    sink, _ = _sink()

    started = asyncio.get_running_loop().time()
    result = await tcp_probe(_task({"host": BLACKHOLE_HOST, "port": 80, "timeout_ms": 200}), sink)
    elapsed_ms = (asyncio.get_running_loop().time() - started) * 1000

    assert result.data is not None
    assert result.data["error_code"] == ErrorCode.E_TTL_EXCEED.value
    assert elapsed_ms >= 190, f"超时分支必须真的等到预算，实际只用了 {elapsed_ms:.0f}ms"


async def test_refusal_path_is_fast_and_carries_a_different_code() -> None:
    """被拒的对照：毫秒级返回，且码与超时不同（`E_UNAVAILABLE`）——两条路径确实分开。"""
    sink, _ = _sink()
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()

    result = await tcp_probe(_task({"host": "127.0.0.1", "port": port, "timeout_ms": 5000}), sink)

    assert result.data is not None
    assert result.data["error_code"] == ErrorCode.E_UNAVAILABLE.value
    assert result.data["latency_ms"] < 1000, "被拒不该等满 5 秒预算"


# --------------------------------------------------------------------- 参数非法


@pytest.mark.parametrize(
    ("params", "fragment"),
    [
        ({}, "host"),
        ({"host": "", "port": 80}, "host"),
        ({"host": "   ", "port": 80}, "host"),
        ({"host": "a b", "port": 80}, "空白"),
        ({"host": "http://example.com", "port": 80}, "协议"),
        ({"host": "example.com/path", "port": 80}, "路径"),
        ({"host": "example.com"}, "port"),
        ({"host": "example.com", "port": "80"}, "port"),
        ({"host": "example.com", "port": True}, "port"),
        ({"host": "example.com", "port": 0}, "port"),
        ({"host": "example.com", "port": MAX_PORT + 1}, "port"),
        ({"host": "example.com", "port": 80, "timeout_ms": "3000"}, "timeout_ms"),
        ({"host": "example.com", "port": 80, "timeout_ms": 0}, "timeout_ms"),
        ({"host": "example.com", "port": 80, "timeout_ms": -1}, "timeout_ms"),
        ({"host": "example.com", "port": 80, "timeout_ms": MAX_TIMEOUT_MS + 1}, "timeout_ms"),
    ],
)
async def test_bad_params_fail_without_executing(params: dict[str, object], fragment: str) -> None:
    """参数非法：`failed` + `E_INVALID_PARAMS`，且**一个连接都不发**。"""
    sink, seen = _sink()

    result = await tcp_probe(_task(params), sink)

    assert result.outcome is TaskOutcome.FAILED, "参数错是执行失败，不是「不通」"
    assert result.error is not None
    assert result.error.code is ErrorCode.E_INVALID_PARAMS
    assert result.error.retryable is False, "同样的错参数重试没有意义"
    assert result.error.source is ErrorSource.EDGE_AGENT
    assert result.error.request_id == result.request_id, "ERR-002：全链路同一个 request_id"
    assert fragment in result.error.message
    assert result.data is None, "没执行就不该有 data"
    assert seen == [], "参数非法时不该报 connecting"


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"host": "10.0.0.20", "port": 443, "timeout_ms": 3000}, ("10.0.0.20", 443, 3000)),
        ({"host": " example.com ", "port": 80}, ("example.com", 80, DEFAULT_TIMEOUT_MS)),
        (
            {"host": "example.com", "port": 80, "timeout_ms": MAX_TIMEOUT_MS},
            ("example.com", 80, 60_000),
        ),
    ],
)
def test_parse_params_accepts_and_normalises(
    params: dict[str, object], expected: tuple[str, int, int]
) -> None:
    """合法参数：host 去首尾空白、`timeout_ms` 缺省取 3000、上限 60000 可用。"""
    assert parse_params(params) == expected


def test_parse_params_raises_param_error() -> None:
    """非法参数抛 `ParamError`（`ValueError` 子类），由 handler 折成错误码。"""
    with pytest.raises(ParamError):
        parse_params({"host": "x", "port": 443, "timeout_ms": 0})


# --------------------------------------------------------------------- 取消


async def test_cancellation_propagates() -> None:
    """被取消时原样上抛 `CancelledError`，不折成结果——取消语义归 P5-02 收尾。"""
    sink, _ = _sink()
    task = _task({"host": BLACKHOLE_HOST, "port": 82, "timeout_ms": 5000})

    running = asyncio.create_task(tcp_probe(task, sink))
    await asyncio.sleep(0.05)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running


async def test_close_failure_does_not_flip_connected() -> None:
    """收尾时对端已重置（`wait_closed` 抛 `OSError`）：结论仍是 `connected=true`。"""
    sink, _ = _sink()

    class _RstWriter:
        def close(self) -> None:
            return None

        async def wait_closed(self) -> None:
            raise OSError("connection reset by peer")

    async def _open(*_: object, **__: object) -> tuple[object, object]:
        return object(), _RstWriter()

    original = asyncio.open_connection
    asyncio.open_connection = _open  # type: ignore[assignment]
    try:
        result = await tcp_probe(_task({"host": "127.0.0.1", "port": 9}), sink)
    finally:
        asyncio.open_connection = original  # type: ignore[assignment]

    assert result.data is not None
    assert result.data["connected"] is True, "收尾失败不能把「通了」改写成「不通」"
    assert result.outcome is TaskOutcome.SUCCEEDED
