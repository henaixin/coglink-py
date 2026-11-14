"""local-client 进程入口：`python -m coglink.client mcp --config <path>`。

`08` §5 的 MCP 配置示例写的是：

```json
{"command": "/home/user/.local/bin/coglink-client", "args": ["mcp", "--config", "..."]}
```

所以本模块的子命令叫 `mcp`。它做三件事：连 center WS、把 5 个 `ljb_*` 挂到 stdio
MCP server 上、把 WS 读循环跑起来。**工具调用与 WS 读循环共用同一个事件循环**——
结果帧要靠读循环分发，两者分属不同 loop 的话 `TaskWaiter` 的 future 永远等不到。

`doctor` 子命令按 `08` §5 的清单做最小自检（本轮只覆盖配置与本地库，center 可达性
与 17 个工具枚举属 R3，未实现的部分明确说「本轮未覆盖」，不假装通过）。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Final

from coglink import __version__
from coglink.client.mcp_server import build_server
from coglink.client.runtime import connect
from coglink.common.config import ClientConfig, ConfigError, load_client_config
from coglink.common.log import configure_logging

DEFAULT_CONFIG_PATH: Final = "~/.config/coglink/client.yaml"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="coglink-client", description="CogLink 本地控制端：MCP 工具面 + WS 连接。"
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("mcp", "以 stdio MCP server 方式运行（给 Agent 用）"),
        ("run", "不带 MCP，只跑 WS 连接（排障用）"),
    ):
        child = sub.add_parser(name, help=help_text)
        child.add_argument(
            "--config",
            type=Path,
            default=Path(DEFAULT_CONFIG_PATH).expanduser(),
            help=f"配置文件路径（默认 {DEFAULT_CONFIG_PATH}）",
        )
    doctor = sub.add_parser("doctor", help="启动前自检")
    doctor.add_argument(
        "--config",
        type=Path,
        default=Path(DEFAULT_CONFIG_PATH).expanduser(),
        help=f"配置文件路径（默认 {DEFAULT_CONFIG_PATH}）",
    )
    return parser


async def _serve(config: ClientConfig, *, with_mcp: bool) -> int:
    runtime, writer = await connect(config)
    try:
        if not with_mcp:
            await runtime.pump()
            return 0
        server = build_server(runtime.tools, runtime.kb_tools, runtime.sync_tools)
        # 读循环与 MCP server 必须并发跑在**同一个**事件循环里：`result` 帧由前者分发，
        # `ljb_call` 在后者里等 future。用 TaskGroup 让任一先结束就收掉另一个。
        # `pump()` 等的是**连接守护**（读循环 + 断线重连都在里面），所以这里不会再起
        # 第二条读循环去抢同一条连接。
        async with asyncio.TaskGroup() as group:
            group.create_task(runtime.pump(), name="coglink-client-pump")
            await server.run_stdio_async()
    finally:
        await runtime.close()
        await writer.close()
    return 0


async def _doctor(config: ClientConfig) -> int:
    """按 `08` §5 的清单做能做的部分，逐项打印结论。"""
    from coglink.client.tasks import LocalTaskStore

    failures = 0
    print(f"配置：{config.client.id}")  # noqa: T201 - doctor 的输出就是给人看的
    state_dir = Path(config.knowledge.state_dir).expanduser()
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        probe = state_dir / ".doctor-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        print(f"  state_dir 可写：{state_dir}")  # noqa: T201
    except OSError as exc:
        failures += 1
        print(f"  state_dir 不可写：{state_dir}（{exc}）")  # noqa: T201

    try:
        database = LocalTaskStore.database(state_dir)
        database.migrate()
        print(f"  tasks.db 可用：{database.path}")  # noqa: T201
    except Exception as exc:  # noqa: BLE001 - doctor 要把任何异常都报出来
        failures += 1
        print(f"  tasks.db 不可用：{exc}")  # noqa: T201

    if config.credentials.token is None:
        failures += 1
        print("  client_token：缺失（credentials.token 未设置）")  # noqa: T201
    else:
        print("  client_token：已配置")  # noqa: T201
    print(f"  center.ws_url：{config.center.ws_url}")  # noqa: T201
    print("  知识库 API / 17 个工具枚举：本轮未覆盖（R3）")  # noqa: T201
    print(f"结论：{'ok' if failures == 0 else f'{failures} 项失败'}")  # noqa: T201
    return 0 if failures == 0 else 1


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config: ClientConfig = load_client_config(args.config)
    except ConfigError as exc:
        print(f"配置无效：{args.config}", file=sys.stderr)
        for field, reason in exc.errors:
            print(f"  {field}: {reason}", file=sys.stderr)
        return 2

    configure_logging(
        component="client",
        level=config.logging.level,
        log_dir=str(Path(config.logging.file).parent),
    )
    if args.command == "doctor":
        return asyncio.run(_doctor(config))
    try:
        return asyncio.run(_serve(config, with_mcp=args.command == "mcp"))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
