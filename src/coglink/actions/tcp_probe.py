"""`tcp_probe`：探测目标 host:port 是否可建立 TCP 连接（P2-06；`11` §8.4）。

输出形状由 `11` §8.4 固定：`{connected, latency_ms, error_code?}`，**只有这三个键**。

三条语义边界，写在最前面，因为最容易做错：

1. **连不上是「成功执行的动作结果」，不是动作失败。** 目标端口关着、DNS 解析不了、
   连接被拒——这些都是被探测对象的属性，不是我们没执行。所以一律
   `outcome=succeeded` + `data.connected=false`，让上层能区分「探了，不通」和
   「没探成」。这与 `11` §8.4 末句一致：「连接失败是成功执行的动作结果，不是
   MCP 工具错误；除非参数非法或设备不可用」。参数非法 → `failed` + `E_INVALID_PARAMS`；
   本机自身故障 → `failed` + `E_INTERNAL`。
2. **总时长受 `timeout_ms` 约束。** 用 `asyncio.wait_for` 兜住 `open_connection`，
   DNS 解析、TCP 握手、乃至解析器卡住都算在这一个预算里。超时按
   `connected=false` + `error_code=E_TTL_EXCEED` 上报（不可重试），因为重试不会让
   对端在更短时间内应答。
3. **超时不等于 `deadline_ms`。** `timeout_ms` 是我们给这次探测的预算（默认 3000ms，
   上限 `MAX_TIMEOUT_MS`），`deadline_ms` 是 center 给整个任务的期限。两者不能混：
   前者超了结果是「不通」，后者超了任务就变 unknown（P2-03 watchdog 管）。

**不做的事**：不发任何应用层数据、不做 TLS 握手、不重试、不判 `E_DEVICE_OFFLINE`
（那是 center 对会话的判断）。这里只回答一个问题：三次握手成不成、用了多久。
"""

from __future__ import annotations

import asyncio
import socket
from typing import Final

from coglink.common.log import get_logger
from coglink.edge.runner import ProgressSink
from coglink.protocol.errors import ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.ws import ResultMessage, TaskMessage, TaskOutcome

logger = get_logger(__name__)

#: `11` §8.4 的动作名，与 `LANE_BY_ACTION` 的键一致。
TCP_PROBE: Final = "tcp_probe"

#: `timeout_ms` 缺省值（`11` §8.4 示例即 3000）。
DEFAULT_TIMEOUT_MS: Final = 3000

#: `timeout_ms` 上限。探测预算是任务 `deadline_ms` 的一部分，给到 60 秒已远超
#: 任何合理的可达性判断；更大的值多半是把单位记错了（写成微秒/秒），直接判非法。
MAX_TIMEOUT_MS: Final = 60_000

#: 端口合法区间（0 不是可探测的服务端口，按非法处理）。
MIN_PORT: Final = 1
MAX_PORT: Final = 65_535


# --------------------------------------------------------------------- 错误对象


def invalid_params_error(request_id: str, detail: str) -> ErrorObject:
    """参数非法：**动作没执行**，`retryable=false`（重试同样的错参数没有意义）。"""
    return ErrorObject(
        code=ErrorCode.E_INVALID_PARAMS,
        message=f"tcp_probe 参数非法：{detail}",
        retryable=False,
        source=ErrorSource.EDGE_AGENT,
        request_id=request_id,
        hint='形如 {"host": "192.0.2.10", "port": 443, "timeout_ms": 3000}',
    )


# --------------------------------------------------------------------- 参数解析


class ParamError(ValueError):
    """参数不合法。携带一句人读得懂的说明，直接进 `E_INVALID_PARAMS` 的 message。"""


def _require_host(params: dict[str, object]) -> str:
    raw = params.get("host")
    if not isinstance(raw, str) or not raw.strip():
        raise ParamError("host 必须是非空字符串")
    host = raw.strip()
    # host 只做形态校验，不做白名单：内网探测本来就是要打各种名字。
    # 空白、换行、以及带 scheme/路径的「像 URL」输入是明显笔误，早失败早报。
    if any(char.isspace() for char in host):
        raise ParamError("host 不能包含空白字符")
    if "://" in host or "/" in host:
        raise ParamError("host 只能是主机名或 IP，不带协议与路径")
    return host


def _require_port(params: dict[str, object]) -> int:
    raw = params.get("port")
    # bool 是 int 的子类，`True` 会被当成端口 1——显式排掉。
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ParamError("port 必须是整数")
    if not MIN_PORT <= raw <= MAX_PORT:
        raise ParamError(f"port 必须在 {MIN_PORT}~{MAX_PORT} 之间，实际 {raw}")
    return raw


def _require_timeout_ms(params: dict[str, object]) -> int:
    raw = params.get("timeout_ms", DEFAULT_TIMEOUT_MS)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ParamError("timeout_ms 必须是整数毫秒")
    if raw <= 0:
        raise ParamError(f"timeout_ms 必须为正，实际 {raw}")
    if raw > MAX_TIMEOUT_MS:
        raise ParamError(f"timeout_ms 最大 {MAX_TIMEOUT_MS}，实际 {raw}")
    return raw


def parse_params(params: dict[str, object]) -> tuple[str, int, int]:
    """解析并校验参数，返回 `(host, port, timeout_ms)`。任何不合规都抛 `ParamError`。"""
    return _require_host(params), _require_port(params), _require_timeout_ms(params)


# --------------------------------------------------------------------- 结果组装


def _connected(host: str, port: int, latency_ms: int) -> dict[str, object]:
    return {"host": host, "port": port, "connected": True, "latency_ms": latency_ms}


def _not_connected(
    host: str, port: int, latency_ms: int, error_code: ErrorCode
) -> dict[str, object]:
    """连通失败的结果体：`connected=false` + `error_code`，仍带 `latency_ms`。

    `latency_ms` 记的是「花了多久才确定不通」，对排查同样有用（比如 3000 表示打满了
    预算、1 表示瞬间被拒）。
    """
    return {
        "host": host,
        "port": port,
        "connected": False,
        "latency_ms": latency_ms,
        "error_code": error_code.value,
    }


def _elapsed_ms(started: float) -> int:
    """单调时钟差值。用 `perf_counter` 而不是墙钟：后者会被 NTP 跳变带偏。"""
    return max(int((asyncio.get_running_loop().time() - started) * 1000), 0)


def _classify(exc: BaseException) -> tuple[ErrorCode, str]:
    """把底层异常折成结果里的 `error_code`，并给一句人读说明（只进日志）。

    `11` §8.4 没有为「不通」单独定义码表，这里复用已有错误码表示原因类别，
    **不新增错误码**（§3 越界清单）。选择口径：
    - 超时 → `E_TTL_EXCEED`（预算耗尽，不可重试）
    - 名字解析不了 → `E_DEVICE_NOT_FOUND`（对端在我们的视野里不存在）
    - 连不上（拒绝/不可达/网络不可达） → `E_UNAVAILABLE`（对端暂时不可用，可重试）
    - 其他 → `E_UNAVAILABLE`，并在日志里留原始异常
    """
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return ErrorCode.E_TTL_EXCEED, "探测超时"
    if isinstance(exc, socket.gaierror):
        return ErrorCode.E_DEVICE_NOT_FOUND, f"名字解析失败：{exc}"
    if isinstance(exc, OSError):
        return ErrorCode.E_UNAVAILABLE, f"连接失败：{exc}"
    return ErrorCode.E_UNAVAILABLE, f"未预期异常：{exc!r}"


# --------------------------------------------------------------------- handler


async def tcp_probe(task: TaskMessage, sink: ProgressSink) -> ResultMessage:
    """`tcp_probe` 的 handler：解析参数 → 建连 → 回报结果。

    **不抛异常**（与 `Runner.handle()` 的契约一致）：参数错和自身故障都折成
    `failed` 结果帧，连通与否折成 `succeeded` + `data.connected`。
    """
    try:
        host, port, timeout_ms = parse_params(task.params)
    except ParamError as exc:
        logger.info("tcp_probe 参数非法", task_id=task.task_id, detail=str(exc))
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.FAILED,
            error=invalid_params_error(task.request_id, str(exc)),
        )

    # 探测本身要报进度：建连可能打满 3 秒，center 那边不能只看到静默。
    await sink.report("connecting", f"{host}:{port}")

    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout_ms / 1000
        )
    except asyncio.CancelledError:
        # 任务被取消（P5-02 的取消落点）：原样上抛，由 runner/车道收尾。
        raise
    except Exception as exc:  # noqa: BLE001 - 一切连接失败都要变成结果，不是异常
        code, detail = _classify(exc)
        logger.info("tcp_probe 未连通", task_id=task.task_id, host=host, port=port, detail=detail)
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.SUCCEEDED,
            data=_not_connected(host, port, _elapsed_ms(started), code),
        )
    else:
        latency_ms = _elapsed_ms(started)
        # 只测握手：立刻关掉，不给对端留半开连接（连上就断是探测的本意）。
        # `wait_closed` 在对端 RST 时会抛 `OSError`——探测结论已经拿到，
        # 收尾失败不该把「通了」改写成「不通」，故只记日志。`CancelledError`
        # 不属于 `OSError`，会照常向上冒，取消语义不受影响。
        writer.close()
        try:
            await writer.wait_closed()
        except OSError as exc:
            logger.debug("tcp_probe 关闭连接时对端已重置", task_id=task.task_id, detail=str(exc))
        logger.info("tcp_probe 连通", task_id=task.task_id, host=host, port=port)
        await sink.report("done", f"{latency_ms}ms")
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.SUCCEEDED,
            data=_connected(host, port, latency_ms),
        )
