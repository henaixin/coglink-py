"""edge-agent 进程入口：`python -m coglink.edge run --config <path>`。

`08` §六 的 systemd 单元写的是 `coglink-agent run --config …`，因此本模块提供 `run`
子命令；`python -m coglink.edge` 与 console script `coglink-agent` 共用 `main()`。

**这一层负责的是接线**（D-3）：把 `EdgeWs` + `Runner` + `connect_request` 应答回调
真正连起来，让「注册 → 收 task → 执行 → 回 result」与「收 connect_request → 回
connect_response」两条往返都在产品代码里跑通，而不是只在测试夹具里存在。

重连按 `08` §六 的要求做指数退避（下限/上限取配置 `center.reconnect_min_ms` /
`center.reconnect_max_ms`）。**不补传**：`outbox` 属 P5-03，断线期间不缓存任务。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import platform
import sys
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Final, Protocol

import websockets

from coglink import __version__
from coglink.actions.tcp_probe import tcp_probe
from coglink.common.config import ConfigError, EdgeConfig, load_edge_config
from coglink.common.ids import new_request_id
from coglink.common.log import configure_logging, get_logger
from coglink.edge.runner import ActionRegistry
from coglink.edge.runner import Runner as EdgeRunner
from coglink.edge.ws import EdgeConnectionError, EdgeWs
from coglink.protocol.errors import ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.ws import ConnectRequestMessage, ProgressMessage

logger = get_logger(__name__)

DEFAULT_CONFIG_PATH: Final = "/etc/coglink-agent/config.yaml"

#: 本版本的 agent 标识（`05` §3.2 的 `client_version`）。
CLIENT_VERSION: Final = __version__

#: 注册超时兜底；配置里 `center.register_timeout_seconds` 有意覆盖它。
DEFAULT_REGISTER_TIMEOUT_S: Final = 60


def build_registry() -> ActionRegistry:
    """本轮只注册 `tcp_probe`（`specs/R2-P2.md` §1 的 P2-06）。

    另外三个 action 在契约里存在但本版本不支持：**不注册** = `Runner.handle()` 会回
    `E_TASK_NOT_STARTED`，正是「明确失败、不假装成功」。
    """
    registry = ActionRegistry()
    registry.register("tcp_probe", tcp_probe)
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


def make_connect_handler(ws: EdgeWs) -> Callable[[dict[str, object]], Awaitable[None]]:
    """`connect_request` 的应答回调（D-3 的第三处缺口）。

    `05` §4.1 的往返是 client → center → edge → center → client：edge 收到
    `connect_request` 后必须回 `connect_response`，且 `conn_id` **原样带回**、不新造
    ——center 靠它把等待中的 `connect_request` 配对。以前 `on_connect_request` 默认
    `None`，于是这条往返在真实链路上根本不存在，`ljb_connect` 只能自己假装成功。
    """

    async def handle(frame: dict[str, object]) -> None:
        try:
            message = ConnectRequestMessage.model_validate(frame)
        except Exception:  # noqa: BLE001 - 单帧不合规不该拖垮整条连接
            logger.warning("connect_request 帧不合规，已忽略")
            return
        # 密码只在本方法里存在：不记日志、不回显、不落盘（`05` §二 末条）。
        # 本轮 edge 侧不做口令校验（校验闭环属 P5），收到即认。
        logger.info(
            "收到会话建立请求",
            conn_id=message.conn_id,
            device_id=message.device_id,
        )
        await ws.respond_connect(
            conn_id=message.conn_id, request_id=frame_request_id(frame), ok=True
        )

    return handle


async def serve_once(config: EdgeConfig, *, stop: asyncio.Event | None = None) -> None:
    """连一次、跑到断开（或 `stop` 被置位）为止。重连由 `run_forever` 决定。"""
    async with websockets.connect(
        config.center.ws_url,
        open_timeout=config.center.register_timeout_seconds,
        # 协议层自己的 ping/pong 归 `05` §3.5 管，别让 websockets 库再发一套心跳。
        ping_interval=None,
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
            build_registry(),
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
        # 用公开 setter，不碰私有字段。
        ws.set_connect_handler(make_connect_handler(ws))
        sink["send"] = ws.send_progress
        await runner.start()
        try:
            await ws.register(
                entity_id=config.agent.name,
                secret=agent_secret(config),
                capabilities=capabilities(),
                client_version=CLIENT_VERSION,
            )
            logger.info("edge 已注册", entity_id=config.agent.name, ws_url=config.center.ws_url)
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


def agent_secret(config: EdgeConfig) -> str:
    """取连接密码：优先 `state_dir/device.json`，其次 `COGLINK_EDGE_SECRET`。

    `08` §六 的正式路径是 `enroll` 把密码写进 `device.json`（0600）后用到底；
    enroll 链路属 P5，这里保留环境变量兜底，仅为端到端联调。
    **配置文件里永远不出现明文密码**（`05` §二）。
    """
    device_file = Path(config.agent.state_dir) / "device.json"
    if device_file.exists():
        payload = json.loads(device_file.read_text(encoding="utf-8"))
        secret = payload.get("device_secret")
        if isinstance(secret, str) and secret:
            return secret
    secret = os.environ.get("COGLINK_EDGE_SECRET", "")
    if not secret:
        raise SystemExit(
            "缺少 edge 连接密码：请让 state_dir/device.json 提供 device_secret，"
            "或设置环境变量 COGLINK_EDGE_SECRET"
        )
    return secret


def capabilities() -> list[str]:
    """`05` §3.2：字符串数组；`os` / `arch` 按 §5 第 2 条以 `k=v` 塞进同一数组。"""
    return [
        "tcp_probe",
        f"os={platform.system().lower()}",
        f"arch={platform.machine().lower()}",
        f"agent_version={CLIENT_VERSION}",
    ]


async def run_forever(config: EdgeConfig) -> None:
    """按 `08` §六 的指数退避重连，直到进程被终止。"""
    delay_ms = config.center.reconnect_min_ms
    while True:
        try:
            await serve_once(config)
        except asyncio.CancelledError:
            raise
        except (EdgeConnectionError, OSError, websockets.WebSocketException) as exc:
            logger.warning("edge 连接结束，准备重连", detail=str(exc))
        except Exception:  # noqa: BLE001 - 任何异常都不该让 agent 直接退出
            logger.exception("edge 运行期异常，准备重连")
        await asyncio.sleep(delay_ms / 1000)
        delay_ms = min(delay_ms * 2, config.center.reconnect_max_ms)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="coglink-agent", description="CogLink 被控端：注册、执行动作、回报进度与结果。"
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="前台运行（systemd 用这个）")
    run.add_argument(
        "--config",
        type=Path,
        default=Path(DEFAULT_CONFIG_PATH),
        help=f"配置文件路径（默认 {DEFAULT_CONFIG_PATH}）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command != "run":  # argparse 的 required=True 已挡住，这里只做类型收窄
        return 2
    try:
        config: EdgeConfig = load_edge_config(args.config)
    except ConfigError as exc:
        print(f"配置无效：{args.config}", file=sys.stderr)
        for field, reason in exc.errors:
            print(f"  {field}: {reason}", file=sys.stderr)
        return 2

    configure_logging(component="edge", level=config.logging.level, log_dir=config.logging.dir)
    try:
        asyncio.run(run_forever(config))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    # 没有这一行时 `python -m coglink.edge` 会静默什么都不做——模块被导入、`main()`
    # 从未被调用，退出码 0。这是 entry point 最隐蔽的一种坏法：看起来「跑通了」。
    raise SystemExit(main())


__all__ = [
    "CLIENT_VERSION",
    "agent_secret",
    "build_parser",
    "build_registry",
    "capabilities",
    "main",
    "make_connect_handler",
    "run_forever",
    "serve_once",
]
