#!/usr/bin/env python3
"""Call a CogLink Admin API using a local credentials file."""

from __future__ import annotations

import argparse
import http.client
import os
import re
import ssl
import sys
from pathlib import Path
from urllib.parse import urlsplit

import yaml

CONFIG_ENV = "COGLINK_ADMIN_CONFIG"
DEFAULT_CONFIG = "~/.config/coglink/admin.yaml"
# Match coglink.common.config.ADMIN_TOKEN_PLACEHOLDER in the standalone ZIP.
ADMIN_TOKEN_PLACEHOLDER = "admin-" + "0" * 32


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config", help=f"Admin YAML path (default: ${CONFIG_ENV} or {DEFAULT_CONFIG})"
    )
    parser.add_argument("method", choices=("GET", "POST", "PUT", "PATCH", "DELETE"))
    parser.add_argument("path", help="API path starting with /admin/")
    parser.add_argument("--body-file", type=Path, help="JSON request body file")
    args = parser.parse_args()
    if not args.path.startswith("/admin/"):
        parser.error("API path must start with /admin/")

    config_path = Path(args.config or os.environ.get(CONFIG_ENV) or DEFAULT_CONFIG)
    try:
        config_path = config_path.expanduser()
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        parser.exit(
            1, f"缺少 Admin 配置。请复制包内 admin.yaml 到 {config_path}，填入有效管理令牌。\n"
        )
    except (OSError, RuntimeError, UnicodeError, yaml.YAMLError):
        parser.exit(1, f"无法读取 Admin 配置：{config_path}\n")
    try:
        token = config["credentials"]["admin_token"]
    except (KeyError, TypeError):
        parser.exit(1, f"缺少 {config_path} 的 credentials.admin_token。请填入管理令牌。\n")
    if token == ADMIN_TOKEN_PLACEHOLDER:
        parser.exit(1, f"Admin 令牌仍是占位符。请修改 {config_path} 的 credentials.admin_token。\n")
    # Center accepts both its configured bootstrap token and its issued Bearer tokens.
    if not isinstance(token, str) or not re.fullmatch(
        r"admin-[0-9a-f]{32}|[A-Za-z0-9_-]{43}", token
    ):
        parser.exit(1, f"无法识别 {config_path} 中 credentials.admin_token 的格式。\n")

    try:
        center = config["center"]
        base = urlsplit(center["api_base"])
        version = center["api_version"]
        ca_pem = center.get("ca_pem")
        if (
            base.scheme != "https"
            or not base.hostname
            or base.username is not None
            or base.query
            or base.fragment
            or base.path not in {"", "/"}
            or not re.fullmatch(r"v[0-9]+", version)
            or center["tls_verify"] is not True
            or (ca_pem is not None and (not isinstance(ca_pem, str) or not ca_pem.strip()))
        ):
            raise ValueError
        port = base.port
        context = (
            ssl.create_default_context()
            if ca_pem is None
            else ssl.create_default_context(cadata=ca_pem)
        )
    except (AttributeError, KeyError, TypeError, ValueError, ssl.SSLError):
        parser.exit(1, f"Admin 配置中的 HTTPS 地址、API 版本或 CA 无效：{config_path}\n")

    headers = {"Authorization": f"Bearer {token}"}
    body = None
    if args.body_file is not None:
        try:
            body = args.body_file.read_bytes()
        except OSError:
            parser.exit(1, f"无法读取请求体：{args.body_file}\n")
        headers["Content-Type"] = "application/json"

    connection = http.client.HTTPSConnection(base.hostname, port, context=context, timeout=30)
    try:
        connection.request(args.method, f"/api/{version}{args.path}", body=body, headers=headers)
        response = connection.getresponse()
        sys.stdout.buffer.write(response.read())
        return 0 if 200 <= response.status < 300 else 1
    except (OSError, http.client.HTTPException, ValueError):
        parser.exit(1, "Admin 请求失败。请检查请求路径、网络连接及服务端 TLS 证书。\n")
    finally:
        connection.close()


if __name__ == "__main__":
    sys.exit(main())
