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
import getpass
import json
import os
import secrets
import sqlite3
import sys
from datetime import timedelta
from pathlib import Path
from typing import Final

import uvicorn

from coglink import __version__
from coglink.center.app import create_app
from coglink.center.backup import BackupError, create_backup, restore_backup
from coglink.common.config import (
    CONFIG_PATH_ENV,
    CenterConfig,
    ConfigError,
    load_center_config,
    resolve_config_path,
)
from coglink.common.credentials import (
    PasswordPolicyError,
    fingerprint_secret,
    hash_secret,
    validate_admin_password,
)
from coglink.common.db import Database, default_migrations_dir
from coglink.common.ids import new_ulid
from coglink.common.request_id import new_request_id
from coglink.common.secret_key import SecretKeyError
from coglink.common.time import parse_rfc3339, to_rfc3339, utc_now, utc_now_rfc3339

DEFAULT_CONFIG_PATH: Final = "/etc/coglink/config.yaml"
CONFIG_HELP: Final = f"配置文件路径（--config > ${CONFIG_PATH_ENV} > {DEFAULT_CONFIG_PATH}）"

#: `08` §四 的管理员命令。密码只从终端/标准输入读，不接受命令行明文。
ADMIN_COMMANDS: Final = frozenset({"create-admin", "create-user", "admin"})
#: P4-08 的整机迁移命令。`backup <dir>` / `restore <archive>` 是位置参数，
#: 与 `08` §4 的命令表一致；`--out` 只是文档里出现过的别名，不另立一套行为。
BACKUP_COMMANDS: Final = frozenset({"backup", "restore"})
#: P5-PKG-06：签发被控端内置注册令牌（`08` §六、`12` §5.3）。
ENROLL_TOKEN_COMMANDS: Final = frozenset({"create-enroll-token"})
#: 内置 `edge_token` 与 `device_secret` 同口径：32 字节随机数（`05` §3.1）。
ENROLL_TOKEN_BYTES: Final = 32


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="coglink-center",
        description="CogLink 中心端：转发面 WS + 管理面 HTTP + watchdog。",
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help=CONFIG_HELP,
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
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and args_list[0] in ADMIN_COMMANDS:
        if args_list[0] == "create-admin":
            return _create_admin(args_list[1:])
        if args_list[0] == "create-user":
            return _create_user(args_list[1:])
        return _admin_command(args_list[1:])
    if args_list and args_list[0] in BACKUP_COMMANDS:
        if args_list[0] == "backup":
            return _backup_command(args_list[1:])
        return _restore_command(args_list[1:])
    if args_list and args_list[0] in ENROLL_TOKEN_COMMANDS:
        return _create_enroll_token(args_list[1:])

    # 兼容 `08` §四 的 `coglink-center serve`：serve 只是默认行为的显式写法。
    if args_list and args_list[0] == "serve":
        args_list = args_list[1:]

    args = build_parser().parse_args(args_list)
    config = _load_config(resolve_config_path(args.config, DEFAULT_CONFIG_PATH))
    if config is None:
        return 2

    host = args.host or config.server.host
    port = args.port or config.server.port
    try:
        app = create_app(config)
    except SecretKeyError as exc:
        # 唯一不能走到 uvicorn 的启动错误：没有密钥就不该监听端口。
        print(str(exc), file=sys.stderr)
        return 2
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level=args.log_level or config.logging.level,
        # 关掉 uvicorn 的默认 access log：管理面与转发面的每次访问都由应用自身按
        # `request_id` 记日志（ERR-002），两套输出并存只会让排障时对不上号。
        access_log=False,
    )
    return 0


def _load_config(path: Path) -> CenterConfig | None:
    try:
        return load_center_config(path)
    except ConfigError as exc:
        # 配置错误按行打出来：现场排障最需要的是「哪一行、错在哪」，
        # 而不是一句被包了五层的 pydantic 报错。
        print(f"配置无效：{path}", file=sys.stderr)
        for field, reason in exc.errors:
            print(f"  {field}: {reason}", file=sys.stderr)
        return None


def _admin_database(config: CenterConfig) -> Database:
    """打开并迁移 admin 库。CLI 不启动服务，因此直接用一次性连接。"""
    database = Database(
        path=Path(config.storage.admin_db),
        migrations_dir=default_migrations_dir("center_admin"),
    )
    database.migrate()
    return database


def _forward_database(config: CenterConfig) -> Database:
    """打开并迁移 forward 库（`edge_enroll_token` 在这里，`11` §3.2）。"""
    database = Database(
        path=Path(config.storage.forward_db),
        migrations_dir=default_migrations_dir("center_forward"),
    )
    database.migrate()
    return database


def _read_password() -> str | None:
    """交互终端读两遍；非交互环境（部署脚本/测试）从 stdin 读一行。

    **不接受命令行参数传密码**（`08` §四 明确要求），避免密码进入 shell history
    与进程列表。
    """
    if sys.stdin.isatty():
        first = getpass.getpass("密码: ")
        second = getpass.getpass("再次输入: ")
        if first != second:
            print("两次输入不一致", file=sys.stderr)
            return None
        return first or None
    line = sys.stdin.readline()
    return line.rstrip("\r\n") or None


def _create_admin(argv: list[str]) -> int:
    """`coglink-center create-admin`：仅在没有任何 admin 时创建首个管理员。"""
    parser = argparse.ArgumentParser(
        prog="coglink-center create-admin",
        description="创建首个管理员（交互输入密码；已有 admin 时拒绝）。",
    )
    parser.add_argument("--config", type=Path, default=None, help=CONFIG_HELP)
    parser.add_argument("--username", default="admin")
    args = parser.parse_args(argv)

    config = _load_config(resolve_config_path(args.config, DEFAULT_CONFIG_PATH))
    if config is None:
        return 2
    database = _admin_database(config)
    conn = database.connect()
    try:
        existing = conn.execute("SELECT 1 FROM admin_user WHERE role = 'admin' LIMIT 1").fetchone()
        if existing is not None:
            print("已存在管理员，拒绝重复初始化", file=sys.stderr)
            return 1
        password = _read_password()
        if password is None:
            print("密码不能为空", file=sys.stderr)
            return 1
        conn.execute(
            "INSERT INTO admin_user (user_id, username, password_hash, role, enabled, created_at)"
            " VALUES (?, ?, ?, 'admin', 1, ?)",
            (new_ulid(), args.username, hash_secret(password), utc_now_rfc3339()),
        )
    except sqlite3.IntegrityError as exc:
        print(f"创建管理员失败：{exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(f"管理员已创建：{args.username}")
    return 0


def _read_user_password(*, password_stdin: bool) -> str | None:
    """读取 create-user 口令：交互不回显并确认；非交互或显式 stdin 读一行。"""
    if password_stdin or not sys.stdin.isatty():
        line = sys.stdin.readline()
        return line.rstrip("\r\n") or None
    first = getpass.getpass("密码: ")
    second = getpass.getpass("再次输入: ")
    if first != second:
        print("两次输入不一致", file=sys.stderr)
        return None
    return first or None


def _create_user(argv: list[str]) -> int:
    """`coglink-center create-user`：创建指定角色的管理员用户。"""
    parser = argparse.ArgumentParser(
        prog="coglink-center create-user",
        description="创建管理员用户（密码交互不回显；非交互或 --password-stdin 从 stdin 读取）。",
    )
    parser.add_argument("--config", type=Path, default=None, help=CONFIG_HELP)
    parser.add_argument("--username", required=True)
    parser.add_argument("--role", required=True, choices=("viewer", "operator", "admin"))
    parser.add_argument(
        "--password-stdin",
        action="store_true",
        help="从标准输入读取密码（不提示、不回显）",
    )
    args = parser.parse_args(argv)

    config = _load_config(resolve_config_path(args.config, DEFAULT_CONFIG_PATH))
    if config is None:
        return 2

    password = _read_user_password(password_stdin=args.password_stdin)
    if password is None:
        print("密码不能为空", file=sys.stderr)
        return 1
    try:
        validate_admin_password(password)
    except PasswordPolicyError as exc:
        print(f"密码强度不足：{exc.message}", file=sys.stderr)
        return 1

    database = _admin_database(config)
    conn = database.connect()
    user_id = new_ulid()
    request_id = new_request_id()
    try:
        with conn:
            conn.execute(
                "INSERT INTO admin_user"
                " (user_id, username, password_hash, role, enabled, created_at)"
                " VALUES (?, ?, ?, ?, 1, ?)",
                (user_id, args.username, hash_secret(password), args.role, utc_now_rfc3339()),
            )
            conn.execute(
                "INSERT INTO admin_audit"
                " (audit_id, actor_type, actor_id, action, resource_type, resource_id,"
                " request_id, ip, result, error_code, detail_json, created_at)"
                " VALUES (?, 'system', 'coglink-center', 'create_user', 'admin_user',"
                " ?, ?, NULL, 'ok', NULL, ?, ?)",
                (
                    new_ulid(),
                    args.username,
                    request_id,
                    json.dumps(
                        {
                            "reason": "create_user",
                            "target": args.username,
                            "source_ip": None,
                            "request_id": request_id,
                            "role": args.role,
                            "user_id": user_id,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    utc_now_rfc3339(),
                ),
            )
    except sqlite3.IntegrityError:
        print(f"用户名已存在：{args.username}", file=sys.stderr)
        return 1
    finally:
        conn.close()

    print(f"user_id: {user_id}")
    print(f"role: {args.role}")
    return 0


def _admin_command(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="coglink-center admin", description="管理已创建的管理员账号。"
    )
    parser.add_argument("--config", type=Path, default=None, help=CONFIG_HELP)
    sub = parser.add_subparsers(dest="command", required=True)
    unlock = sub.add_parser("unlock", help="清除登录失败锁定（按用户名）")
    unlock.add_argument("username")
    unlock.add_argument("--config", type=Path, default=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    config = _load_config(resolve_config_path(args.config, DEFAULT_CONFIG_PATH))
    if config is None:
        return 2
    database = _admin_database(config)
    conn = database.connect()
    try:
        deleted = conn.execute(
            "DELETE FROM admin_login_lock WHERE username = ?", (args.username,)
        ).rowcount
    finally:
        conn.close()
    if deleted:
        print(f"已解锁：{args.username}")
    else:
        print(f"没有锁定记录：{args.username}")
    return 0


def _create_enroll_token(argv: list[str]) -> int:
    """`coglink-center create-enroll-token`：签发被控端内置注册令牌（按批次）。

    明文只在本次输出里出现一次；库里写 `fingerprint_secret()` 的 SHA-256 指纹
    （`edge_enroll_token.token_hash` 需要按值检索，不能用加盐哈希，见
    `common/credentials.py` 的分工说明）。
    """
    parser = argparse.ArgumentParser(
        prog="coglink-center create-enroll-token",
        description="签发被控端内置注册令牌：明文只显示一次，库里只存哈希。",
    )
    parser.add_argument("--config", type=Path, default=None, help=CONFIG_HELP)
    parser.add_argument("--batch", required=True, help="批次标签（打进设备包时用于对账）")
    parser.add_argument(
        "--max-uses",
        type=int,
        default=None,
        help="该批次最多可登记的设备数；不传表示不限（`max_uses IS NULL`）",
    )
    expires = parser.add_mutually_exclusive_group()
    expires.add_argument("--expires", default=None, help="到期时间（带时区的 RFC 3339）")
    expires.add_argument("--expires-days", type=int, default=None, help="从今天起多少天后到期")
    args = parser.parse_args(argv)

    if args.max_uses is not None and args.max_uses <= 0:
        parser.error("--max-uses 必须大于 0")
    if args.expires_days is not None and args.expires_days <= 0:
        parser.error("--expires-days 必须大于 0")

    expires_at: str | None = None
    if args.expires is not None:
        try:
            expires_at = to_rfc3339(parse_rfc3339(args.expires))
        except ValueError as exc:
            parser.error(f"--expires 必须是带时区的 RFC 3339：{exc}")
    elif args.expires_days is not None:
        expires_at = to_rfc3339(utc_now() + timedelta(days=args.expires_days))

    config = _load_config(resolve_config_path(args.config, DEFAULT_CONFIG_PATH))
    if config is None:
        return 2

    token = secrets.token_urlsafe(ENROLL_TOKEN_BYTES)
    enroll_id = new_ulid()
    database = _forward_database(config)
    conn = database.connect()
    try:
        conn.execute(
            "INSERT INTO edge_enroll_token (enroll_id, token_hash, batch_label, enabled,"
            " max_uses, used_count, expires_at, created_at)"
            " VALUES (?, ?, ?, 1, ?, 0, ?, ?)",
            (
                enroll_id,
                fingerprint_secret(token),
                args.batch,
                args.max_uses,
                expires_at,
                utc_now_rfc3339(),
            ),
        )
    except sqlite3.IntegrityError as exc:
        print(f"签发失败：{exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()

    print(f"enroll_id: {enroll_id}")
    print(f"batch: {args.batch}")
    print(f"max_uses: {'unlimited' if args.max_uses is None else args.max_uses}")
    print(f"expires_at: {'never' if expires_at is None else expires_at}")
    # 明文只在这一刻打印一次：不进日志、不落库、不回显。
    print(f"token: {token}")
    print(f"inject: COGLINK_EDGE_TOKEN={token}")
    print("注意：令牌明文只显示这一次，库里只保存哈希。", file=sys.stderr)
    return 0


def _backup_command(argv: list[str]) -> int:
    """`coglink-center backup <dir>`：三库在线备份 + `/etc/coglink` 归档。"""
    parser = argparse.ArgumentParser(
        prog="coglink-center backup",
        description="在线备份 admin/forward/knowledge 三库，并把 /etc/coglink 一并归档。",
    )
    parser.add_argument("target", nargs="?", type=Path, help="输出目录；也可显式给 .tar.gz 路径")
    parser.add_argument("--out", type=Path, default=None, help="同 target（`08` §九 的写法）")
    parser.add_argument("--config", type=Path, default=None, help=CONFIG_HELP)
    parser.add_argument(
        "--etc-dir",
        type=Path,
        default=None,
        help="要归档的配置目录，默认取 secret_key 所在目录",
    )
    args = parser.parse_args(argv)
    target = args.target if args.target is not None else args.out
    if target is None:
        parser.error("缺少输出目录")

    config = _load_config(resolve_config_path(args.config, DEFAULT_CONFIG_PATH))
    if config is None:
        return 2
    try:
        archive = create_backup(config, target, etc_dir=args.etc_dir)
    except BackupError as exc:
        print(f"备份失败：{exc}", file=sys.stderr)
        return 1
    print(f"备份完成：{archive}")
    return 0


def _restore_command(argv: list[str]) -> int:
    """`coglink-center restore <archive>`：解压 → 校验 → 原子替换。"""
    parser = argparse.ArgumentParser(
        prog="coglink-center restore",
        description="从备份归档恢复三库与 /etc/coglink；校验失败保留旧库。",
    )
    parser.add_argument("archive", type=Path, help="backup 生成的 .tar.gz")
    parser.add_argument(
        "--config", type=Path, default=None, help="目标机配置（给出时按其库路径恢复）"
    )
    parser.add_argument(
        "--etc-dir", type=Path, default=None, help="恢复配置目录，默认 /etc/coglink"
    )
    args = parser.parse_args(argv)

    config: CenterConfig | None = None
    config_path = resolve_config_path(args.config, DEFAULT_CONFIG_PATH)
    # 显式给了 --config 或 COGLINK_CONFIG 就按它加载；两者都没有时保持原有语义：
    # 默认路径存在才用，不存在则交给 backup 归档自带的配置。
    if (
        args.config is not None
        or os.environ.get(CONFIG_PATH_ENV, "").strip()
        or config_path.is_file()
    ):
        config = _load_config(config_path)
        if config is None:
            return 2

    try:
        manifest = restore_backup(args.archive, config=config, etc_dir=args.etc_dir)
    except BackupError as exc:
        print(f"恢复失败（旧库未替换）：{exc}", file=sys.stderr)
        return 1
    versions = ", ".join(
        f"{name}={entry.schema_version}" for name, entry in sorted(manifest.databases.items())
    )
    print(f"恢复完成：{args.archive}（{versions}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
