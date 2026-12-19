"""local-client 进程入口：`python -m coglink.client mcp --config <path>`。

`08` §5 的 MCP 配置示例写的是：

```json
{"command": "/home/user/.local/bin/coglink-client", "args": ["mcp", "--config", "..."]}
```

所以本模块的子命令叫 `mcp`。它做三件事：连 center WS、把 5 个 `ljb_*` 挂到 stdio
MCP server 上、把 WS 读循环跑起来。**工具调用与 WS 读循环共用同一个事件循环**——
结果帧要靠读循环分发，两者分属不同 loop 的话 `TaskWaiter` 的 future 永远等不到。

`doctor` 子命令检查配置、本地库、凭据和 WSS 端点的 TLS 握手，并按 `mcp`
子命令同一份装配列一次工具面（必须正好 17 个）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import tempfile
import threading
from pathlib import Path
from typing import Final, cast
from urllib.parse import urlsplit

import yaml
from pydantic import ValidationError

from coglink import __version__
from coglink.client.enroll import (
    ENROLL_PLACEHOLDER,
    EnrollmentError,
    request_client_enrollment,
)
from coglink.client.kb_tools import KbTools
from coglink.client.mcp_install import (
    InstallResult,
    emit_result,
    find_unknown_client_dirs,
    install_mcp,
)
from coglink.client.mcp_server import LjbTools, build_server
from coglink.client.runtime import connect
from coglink.client.sync_tools import SyncTools
from coglink.common.certs import https_verify_for
from coglink.common.config import (
    CONFIG_PATH_ENV,
    ClientConfig,
    ConfigError,
    load_client_layers,
    resolve_config_path,
)
from coglink.common.licenses import print_licenses
from coglink.common.log import configure_logging
from coglink.common.resources import resource_root
from coglink.protocol.tools import ToolName

DEFAULT_CONFIG_PATH: Final = "~/.config/coglink/client.yaml"
CONFIG_HELP: Final = (
    f"配置文件路径（--config > ${CONFIG_PATH_ENV} > 包内 config/client.yaml > "
    f"{DEFAULT_CONFIG_PATH}）"
)
_CLOSE_TIMEOUT_S: Final = 5.0
_BUNDLE_LOCK: int | None = None
logger = logging.getLogger("coglink.client")


def _bundled_config() -> Path | None:
    """找随包分发的 `config/client.yaml`（onefile 解包目录或安装前缀）。"""
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if isinstance(meipass, str):
        candidates.append(Path(meipass) / "config" / "client.yaml")
    # 安装布局：<prefix>/bin/coglink-client 与 <prefix>/config/client.yaml
    candidates.append(Path(sys.argv[0]).resolve().parent.parent / "config" / "client.yaml")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _default_config_path() -> Path:
    """默认配置：优先包内真配置，没有才回退用户目录。"""
    bundled = _bundled_config()
    return bundled if bundled is not None else Path(DEFAULT_CONFIG_PATH).expanduser()


def _config_origin(explicit: Path | None, path: Path) -> str:
    """`doctor` 用：说明这份配置是**按哪一级优先级**选出来的。

    现场最常见的困惑是“改了包里的 yaml 却不生效”，根因往往是 `COGLINK_CONFIG`
    或用户目录里的旧配置优先。把来源打出来，一次就能看清。
    """
    if explicit is not None:
        return "--config"
    if os.environ.get(CONFIG_PATH_ENV, "").strip():
        return f"${CONFIG_PATH_ENV}"
    bundled = _bundled_config()
    if bundled is not None and bundled.resolve() == path.expanduser().resolve():
        return "包内 config/client.yaml"
    return "默认用户配置"


def _has_placeholder_center(config_path: Path, *urls: object) -> bool:
    for url in urls:
        if not isinstance(url, str):
            continue
        try:
            hostname = urlsplit(url).hostname
        except ValueError:
            continue  # Let the existing URL validation report malformed configuration.
        if hostname is not None and hostname.rstrip(".").endswith(".invalid"):
            print(
                "请把 `client.yaml` 里的 `center.example.invalid` 改成你的域名"
                f"（同时更新 center.ws_url 和 center.api_url）。配置文件：{config_path}",
                file=sys.stderr,
            )
            return True
    return False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="coglink-client",
        description="CogLink 本地控制端：MCP 工具面 + WS 连接。",
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("mcp", "以 stdio MCP server 方式运行（给 Agent 用）"),
        ("run", "不带 MCP，只跑 WS 连接（排障用）"),
    ):
        child = sub.add_parser(name, help=help_text, allow_abbrev=False)
        child.add_argument(
            "--config",
            type=Path,
            default=None,
            help=CONFIG_HELP,
        )
    doctor = sub.add_parser("doctor", help="启动前自检", allow_abbrev=False)
    doctor.add_argument(
        "--config",
        type=Path,
        default=None,
        help=CONFIG_HELP,
    )
    init = sub.add_parser(
        "init", help="用 client_token 或一次性登记码初始化客户端身份", allow_abbrev=False
    )
    source = init.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--token-file",
        type=Path,
        help="含 client_token 的临时文件；写入成功后删除（不接受命令行明文）",
    )
    source.add_argument(
        "--enrollment-code-file",
        type=Path,
        help="含一次性客户端登记码的临时文件；兑换成功后删除",
    )
    init.add_argument(
        "--force",
        action="store_true",
        help="允许覆盖已有非占位的 client.id / knowledge.node_id",
    )
    init.add_argument(
        "--config",
        type=Path,
        default=None,
        help=CONFIG_HELP,
    )
    install_mcp_cmd = sub.add_parser(
        "install-mcp", help="合并 MCP 条目（安装器内部使用）", allow_abbrev=False
    )
    install_mcp_cmd.add_argument("--prefix", type=Path, required=True, help="安装前缀")
    install_mcp_cmd.add_argument("--binary", type=Path, required=True, help="实际可执行文件路径")
    install_mcp_cmd.add_argument(
        "--config",
        type=Path,
        default=None,
        help=CONFIG_HELP,
    )
    install_mcp_cmd.add_argument(
        "--home", type=Path, default=None, help="用户 HOME（默认环境变量）"
    )
    install_mcp_cmd.add_argument("--target", default=None, help="显式客户端名或目录")
    install_mcp_cmd.add_argument("--mcp-config", default=None, help="显式配置文件路径")
    install_mcp_cmd.add_argument("--result-dir", type=Path, required=True, help="回执片段输出目录")
    licenses = sub.add_parser(
        "licenses", help="列出内置第三方依赖及许可证（离线，读已安装元数据）", allow_abbrev=False
    )
    licenses.add_argument("--json", dest="as_json", action="store_true", help="输出固定 JSON")
    return parser


async def _serve(config: ClientConfig, *, with_mcp: bool) -> int:
    runtime, writer = await connect(config)
    try:
        if not with_mcp:
            await runtime.pump()
            return 0
        server = build_server(runtime.tools, runtime.kb_tools, runtime.sync_tools)
        pump_task = asyncio.create_task(runtime.pump(), name="coglink-client-pump")
        stdio_task = asyncio.create_task(
            server.run_stdio_async(), name="coglink-client-stdio"
        )
        try:
            done, _ = await asyncio.wait(
                {pump_task, stdio_task}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                if task.cancelled():
                    continue
                exc = task.exception()
                if exc is not None:
                    raise exc
        finally:
            for task in (pump_task, stdio_task):
                task.cancel()
            # 取消失败的任务若一直不收敛，这里会变成新的死锁点，所以照样带超时。
            # 局限：这只保证清理流程不被卡住；`asyncio.run` 收尾时仍会无超时地等剩余
            # 任务，真要彻底兜住得在返回后强退进程，代价是丢掉正常收尾，暂不做。
            try:
                await asyncio.wait_for(
                    asyncio.gather(pump_task, stdio_task, return_exceptions=True),
                    timeout=_CLOSE_TIMEOUT_S,
                )
            except Exception as exc:
                logger.warning(
                    "client tasks did not stop after cancel (%s)", type(exc).__name__
                )
    finally:
        try:
            await asyncio.wait_for(runtime.close(), timeout=_CLOSE_TIMEOUT_S)
        except Exception as exc:
            logger.warning(
                "client runtime close failed (%s)", type(exc).__name__
            )
        try:
            await asyncio.wait_for(writer.close(), timeout=_CLOSE_TIMEOUT_S)
        except Exception as exc:
            logger.warning("client writer close failed (%s)", type(exc).__name__)
    return 0


async def _enumerate_tools(config: ClientConfig) -> list[str]:
    """按 `mcp` 子命令的真实装配方式起 server，再列一次工具面。

    `build_server()` 就是 `coglink-client mcp` 用的同一个函数；这里不联网、不启动
    stdio 传输，只向 server 要一次 `list_tools`，因此结论反映的是实际注册结果，
    不是把 17 这个数字抄一遍。
    """
    kb_tools = KbTools.from_config(config)
    sync_tools = SyncTools.from_config(config)
    try:
        server = build_server(LjbTools(), kb_tools, sync_tools)
        return [tool.name for tool in await server.list_tools()]
    finally:
        await sync_tools.aclose()


async def _doctor(config: ClientConfig, *, config_path: Path, origin: str) -> int:
    """按 `08` §5 的清单做能做的部分，逐项打印结论。"""
    from coglink.client.tasks import LocalTaskStore

    print(f"配置文件：{config_path}（来源：{origin}）")  # noqa: T201 - doctor 的输出就是给人看的
    token = config.credentials.token
    if ENROLL_PLACEHOLDER in (config.client.id, config.knowledge.node_id) or (
        config.credentials.token_store == "inline"
        and (token is None or not token.get_secret_value().strip())
    ):
        print(  # noqa: T201
            "客户端待登记，请先运行 coglink-client init --enrollment-code-file <路径>。",
            file=sys.stderr,
        )
        return 1

    failures = 0
    print(f"配置：{config.client.id}")  # noqa: T201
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

    if token is None:
        failures += 1
        print("  client_token：缺失（credentials.token 未设置）")  # noqa: T201
    else:
        print("  client_token：已配置")  # noqa: T201
    print(f"  center.ws_url：{config.center.ws_url}")  # noqa: T201

    endpoint = urlsplit(config.center.ws_url)
    if endpoint.scheme == "wss" and config.center.tls_verify:
        try:
            context = https_verify_for(True, config.center.ca_pem)
            port = endpoint.port if endpoint.port is not None else 443
            async with asyncio.timeout(config.center.connect_timeout_ms / 1000):
                _, writer = await asyncio.open_connection(endpoint.hostname, port, ssl=context)
                writer.close()
        except (OSError, ValueError) as exc:
            failures += 1
            detail = str(exc) or type(exc).__name__
            print(f"  TLS 证书链：失败（{detail}）")  # noqa: T201
        else:
            print("  TLS 证书链：通过")  # noqa: T201
    else:
        print("  TLS 证书链：跳过（未启用 WSS 证书验证）")  # noqa: T201

    expected = {tool.value for tool in ToolName}
    try:
        names = await _enumerate_tools(config)
    except Exception as exc:  # noqa: BLE001 - 枚举失败也要逐项报告，而不是中断自检
        failures += 1
        print(f"  MCP 工具面：枚举失败（{exc}）")  # noqa: T201
    else:
        missing = sorted(expected - set(names))
        extra = sorted(set(names) - expected)
        if len(names) == len(expected) and not missing and not extra:
            print(f"  MCP 工具面：{len(names)} 个工具（5 + 7 + 5）：{', '.join(names)}")  # noqa: T201
        else:
            failures += 1
            print(  # noqa: T201
                f"  MCP 工具面：期望 {len(expected)} 个，实际 {len(names)} 个"
                f"（缺失 {missing}，多出 {extra}）"
            )

    print(f"结论：{'ok' if failures == 0 else f'{failures} 项失败'}")  # noqa: T201
    return 0 if failures == 0 else 1


def _client_sample(config: Path) -> Path | None:
    """在装好的包里找 `config/client.example.yaml`，开发环境退回仓库样例。"""
    executable = Path(sys.argv[0]).resolve()
    candidates = (
        executable.parent.parent / "config" / "client.example.yaml",
        resource_root() / "ops" / "examples" / "client.yaml",
        Path(__file__).resolve().parents[3] / "ops" / "examples" / "client.yaml",
    )
    for candidate in candidates:
        if candidate.is_file() and candidate != config:
            return candidate
    return None


def _load_init_config(config_path: Path) -> dict[str, object] | None:
    """Load config or sample as raw YAML, without `ClientConfig` validation.

    Enrollment templates intentionally contain `__enroll__` placeholders and an
    empty token, so validation must wait until after the exchange succeeds.
    """

    source: Path
    if config_path.is_file():
        source = config_path
    else:
        sample = _client_sample(config_path)
        if sample is None:
            print("找不到配置样例；请先安装 client 包或手动创建 client.yaml", file=sys.stderr)
            return None
        source = sample
    try:
        loaded = cast(object, yaml.safe_load(source.read_text(encoding="utf-8")))
    except (OSError, yaml.YAMLError) as exc:
        print(f"无法读取配置：{source}（{exc}）", file=sys.stderr)
        return None
    if not isinstance(loaded, dict):
        print(f"配置顶层必须是对象：{source}", file=sys.stderr)
        return None
    return {str(key): value for key, value in loaded.items()}


def _is_placeholder_identity(raw: dict[str, object]) -> bool:
    client = raw.get("client")
    knowledge = raw.get("knowledge")
    return (
        isinstance(client, dict)
        and isinstance(knowledge, dict)
        and client.get("id") == ENROLL_PLACEHOLDER
        and knowledge.get("node_id") == ENROLL_PLACEHOLDER
    )


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        temporary.chmod(0o600)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _init_with_token(args: argparse.Namespace) -> int:
    """`coglink-client init --token-file`：唯一写 `client_token` 的入口。"""
    token_path = args.token_file.expanduser()
    config_path = resolve_config_path(args.config, _default_config_path)
    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        print(f"无法读取 token 文件：{token_path}（{exc}）", file=sys.stderr)
        return 2
    if not token:
        print(f"token 文件为空：{token_path}", file=sys.stderr)
        return 2

    if config_path.is_file():
        try:
            loaded = cast(object, yaml.safe_load(config_path.read_text(encoding="utf-8")))
        except (OSError, yaml.YAMLError) as exc:
            print(f"无法读取配置：{config_path}（{exc}）", file=sys.stderr)
            return 2
        if not isinstance(loaded, dict):
            print(f"配置顶层必须是对象：{config_path}", file=sys.stderr)
            return 2
        raw = {str(key): value for key, value in loaded.items()}
    else:
        sample = _client_sample(config_path)
        if sample is None:
            print("找不到配置样例；请先安装 client 包或手动创建 client.yaml", file=sys.stderr)
            return 2
        sample_data = cast(object, yaml.safe_load(sample.read_text(encoding="utf-8")))
        if not isinstance(sample_data, dict):
            print(f"配置样例顶层不是对象：{sample}", file=sys.stderr)
            return 2
        raw = {str(key): value for key, value in sample_data.items()}

    credentials = raw.get("credentials")
    if not isinstance(credentials, dict):
        credentials = {}
    else:
        credentials = {str(key): value for key, value in credentials.items()}
    credentials["token_store"] = "inline"
    credentials["token"] = token
    credentials.pop("client_token_ref", None)
    raw["credentials"] = credentials

    try:
        ClientConfig.model_validate(raw)
    except ValidationError as exc:
        print(f"配置校验失败：{config_path}", file=sys.stderr)
        for error in exc.errors():
            print(
                f"  {'.'.join(str(part) for part in error['loc'])}: {error['msg']}", file=sys.stderr
            )
        return 2

    text = yaml.safe_dump(raw, allow_unicode=True, sort_keys=False)
    _write_private(config_path, text)
    token_path.unlink(missing_ok=True)
    print(
        json.dumps(
            {"ok": True, "config": str(config_path), "token_store": "inline"},
            ensure_ascii=False,
        )
    )
    return 0


def _init_with_enrollment(args: argparse.Namespace) -> int:
    """Exchange an enrollment code and write the returned identity/token."""

    code_path = args.enrollment_code_file.expanduser()
    config_path = resolve_config_path(args.config, _default_config_path)
    try:
        code = code_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        print(f"无法读取登记码文件：{code_path}（{exc}）", file=sys.stderr)
        return 2
    if not code:
        print(f"登记码文件为空：{code_path}", file=sys.stderr)
        return 2

    raw = _load_init_config(config_path)
    if raw is None:
        return 2
    if config_path.is_file() and not args.force and not _is_placeholder_identity(raw):
        print(
            f"配置已有非占位客户端身份：{config_path}；如需覆盖请加 --force",
            file=sys.stderr,
        )
        return 2

    center = raw.get("center")
    if not isinstance(center, dict):
        print(f"配置缺少 center 段：{config_path}", file=sys.stderr)
        return 2
    api_url = center.get("api_url")
    if not isinstance(api_url, str) or not api_url.strip():
        print(f"配置缺少 center.api_url：{config_path}", file=sys.stderr)
        return 2
    if _has_placeholder_center(config_path, center.get("ws_url"), api_url):
        return 2
    ca_pem = center.get("ca_pem")
    if ca_pem is not None and not isinstance(ca_pem, str):
        print(f"配置中的 center.ca_pem 必须是字符串：{config_path}", file=sys.stderr)
        return 2
    timeout_ms = center.get("connect_timeout_ms", 10000)
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms <= 0:
        print(f"配置中的 center.connect_timeout_ms 必须是正整数：{config_path}", file=sys.stderr)
        return 2

    try:
        grant = request_client_enrollment(
            code=code,
            api_url=api_url,
            ca_pem=ca_pem,
            connect_timeout_ms=timeout_ms,
            client_version=__version__,
        )
    except EnrollmentError as exc:
        print(f"登记失败：{exc}", file=sys.stderr)
        return 2

    client = raw.get("client")
    if not isinstance(client, dict):
        client = {}
    else:
        client = {str(key): value for key, value in client.items()}
    client["id"] = grant.node_id
    client["name"] = grant.name
    raw["client"] = client

    knowledge = raw.get("knowledge")
    if not isinstance(knowledge, dict):
        knowledge = {}
    else:
        knowledge = {str(key): value for key, value in knowledge.items()}
    knowledge["node_id"] = grant.node_id
    raw["knowledge"] = knowledge

    credentials = raw.get("credentials")
    if not isinstance(credentials, dict):
        credentials = {}
    else:
        credentials = {str(key): value for key, value in credentials.items()}
    credentials["token_store"] = "inline"
    credentials["token"] = grant.client_token.get_secret_value()
    credentials.pop("client_token_ref", None)
    credentials.pop("token_ref", None)
    raw["credentials"] = credentials

    try:
        ClientConfig.model_validate(raw)
    except ValidationError as exc:
        print(f"配置校验失败：{config_path}", file=sys.stderr)
        for error in exc.errors():
            print(
                f"  {'.'.join(str(part) for part in error['loc'])}: {error['msg']}",
                file=sys.stderr,
            )
        return 2

    text = yaml.safe_dump(raw, allow_unicode=True, sort_keys=False)
    try:
        _write_private(config_path, text)
    except OSError as exc:
        print(f"无法写入配置：{config_path}（{exc}）", file=sys.stderr)
        return 2
    try:
        code_path.unlink()
    except OSError as exc:
        print(
            f"配置已写入，但无法删除登记码文件：{code_path}（{exc}）；请手动删除",
            file=sys.stderr,
        )
        return 2
    print(
        json.dumps(
            {
                "ok": True,
                "config": str(config_path),
                "node_id": grant.node_id,
                "name": grant.name,
                "token_store": "inline",
            },
            ensure_ascii=False,
        )
    )
    return 0


def _install_mcp(args: argparse.Namespace) -> int:
    home = (args.home or Path(os.environ.get("HOME", "~"))).expanduser()
    result: InstallResult = install_mcp(
        home=home,
        prefix=args.prefix.expanduser(),
        binary=args.binary.expanduser(),
        config=resolve_config_path(args.config, _default_config_path),
        explicit_target=args.target,
        explicit_config=args.mcp_config,
        env_config=os.environ.get("COGLINK_MCP_CONFIG"),
        unknown_dirs=find_unknown_client_dirs(home),
    )
    emit_result(result, args.result_dir.expanduser())
    for warning in result.warnings:
        print(f"install-mcp: {warning}", file=sys.stderr)
    return 2 if result.status == "failed" else 0


def main(argv: list[str] | None = None) -> int:
    global _BUNDLE_LOCK
    if getattr(sys, "frozen", False):
        try:
            from coglink.client.reap import claim_bundle, reap_stale_bundles

            _BUNDLE_LOCK = claim_bundle()
        except Exception as exc:  # noqa: BLE001 - 启动期清理失败不能挡住主流程
            # 打包漏带模块、或 claim_bundle 抛出非 OSError 时，"清理没跑"和
            # "清理跑了但没事可清"必须能区分，否则残留会一直涨而没人知道原因。
            print(
                f"警告：client 解包目录清理不可用（{type(exc).__name__}）。",
                file=sys.stderr,
            )
        else:
            if _BUNDLE_LOCK is None:
                print(
                    "警告：未取得 client 解包目录锁，跳过残留清理以免删除正在使用的目录。",
                    file=sys.stderr,
                )
            else:
                threading.Thread(
                    target=reap_stale_bundles, name="coglink-client-reap", daemon=True
                ).start()
    # 见 edge 同名注释：`--version` 等本地命令不碰 SSL。
    arguments = list(sys.argv[1:] if argv is None else argv)
    # 不接受命令行明文 token；错误信息里也不回显它。
    if any(item == "--token" or item.startswith("--token=") for item in arguments):
        print(
            "不接受命令行明文 token；请使用 coglink-client init --token-file <path>",
            file=sys.stderr,
        )
        return 2
    args = build_parser().parse_args(arguments)
    if args.command == "licenses":
        return print_licenses("client", as_json=args.as_json)
    if args.command == "init":
        if args.enrollment_code_file is not None:
            return _init_with_enrollment(args)
        return _init_with_token(args)
    if args.command == "install-mcp":
        return _install_mcp(args)

    config_path = resolve_config_path(args.config, _default_config_path)
    config_origin = _config_origin(args.config, config_path)
    try:
        loaded = load_client_layers(config_path)
    except ConfigError as exc:
        print(f"配置无效：{config_path}", file=sys.stderr)
        for field, reason in exc.errors:
            print(f"  {field}: {reason}", file=sys.stderr)
        return 2
    config = loaded.config
    if _has_placeholder_center(config_path, config.center.ws_url, config.center.api_url):
        return 2

    configure_logging(
        component="client",
        level=config.logging.level,
        log_dir=str(Path(config.logging.file).parent),
    )
    if args.command == "doctor":
        return asyncio.run(_doctor(config, config_path=config_path, origin=config_origin))
    try:
        return asyncio.run(_serve(config, with_mcp=args.command == "mcp"))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
