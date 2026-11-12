"""center 进程入口：`python -m coglink.center --config <path>`。

`08` §四 只规定了「装成 systemd 服务、命令形如 `coglink center`」，没有冻结可执行文件名；
`09` §四 写的是 uvicorn 承载。这里给两件等价的东西：

- `python -m coglink.center`（本文件）——不依赖 console script，装完源码即可跑；
- `coglink-center` console script（`pyproject.toml` 的 `[project.scripts]`）。

两者都走同一个 `main()`，行为不可能分叉。

**这一层只做三件事**：读配置 → 装配 `create_app` → 交给 uvicorn。装配逻辑、迁移、
watchdog 全在 `app.py` 的 lifespan 里，入口不重复实现，也不做「环境不对就悄悄降级」
这类兜底——起不来就带着原因退出，比半死不活地监听端口好排查。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Final

import uvicorn

from coglink.center.app import create_app
from coglink.common.config import CenterConfig, ConfigError, load_center_config

DEFAULT_CONFIG_PATH: Final = "/etc/coglink/config.yaml"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="coglink-center",
        description="CogLink 中心端：转发面 WS + 管理面 HTTP + watchdog。",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(DEFAULT_CONFIG_PATH),
        help=f"配置文件路径（默认 {DEFAULT_CONFIG_PATH}）",
    )
    parser.add_argument("--host", default=None, help="覆盖 server.host")
    parser.add_argument("--port", type=int, default=None, help="覆盖 server.port")
    parser.add_argument(
        "--log-level",
        default=None,
        choices=("debug", "info", "warning", "error"),
        help="覆盖 logging.level（只影响 uvicorn 自身的输出，应用日志由配置决定）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config: CenterConfig = load_center_config(args.config)
    except ConfigError as exc:
        # 配置错误按行打出来：现场排障最需要的是「哪一行、错在哪」，
        # 而不是一句被包了五层的 pydantic 报错。
        print(f"配置无效：{args.config}", file=sys.stderr)
        for field, reason in exc.errors:
            print(f"  {field}: {reason}", file=sys.stderr)
        return 2

    host = args.host or config.server.host
    port = args.port or config.server.port
    uvicorn.run(
        create_app(config),
        host=host,
        port=port,
        log_level=args.log_level or config.logging.level,
        # 关掉 uvicorn 的默认 access log：管理面与转发面的每次访问都由应用自身按
        # `request_id` 记日志（ERR-002），两套输出并存只会让排障时对不上号。
        access_log=False,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
