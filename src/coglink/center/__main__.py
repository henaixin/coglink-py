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
import re
import secrets
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Final

import uvicorn
from pydantic import ValidationError

from coglink import __version__
from coglink.center.app import create_app
from coglink.center.backup import BackupError, create_backup, restore_backup
from coglink.center.tokens_sync import validate_startup_credentials
from coglink.common.atomic_write import atomic_write_text
from coglink.common.config import (
    CONFIG_PATH_ENV,
    CenterConfig,
    CenterServer,
    ConfigError,
    load_center_config,
    resolve_config_path,
)
from coglink.common.credentials import (
    CredentialError,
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
#: P5-R15：签发控制端 client_token（`08` §四）。
CLIENT_TOKEN_COMMANDS: Final = frozenset({"create-client-token"})
#: R21：签发一次性客户端登记码。
CLIENT_ENROLLMENT_COMMANDS: Final = frozenset({"create-client-enrollment"})
#: P5-R17：签发管理端 Bearer token，供 admin 安装包内置（安装即用）。
ADMIN_TOKEN_COMMANDS: Final = frozenset({"create-admin-token"})
#: 内置 `edge_token` 与 `device_secret` 同口径：32 字节随机数（`05` §3.1）。
ENROLL_TOKEN_BYTES: Final = 32
#: P14 C-1：生成一份看得全的 `center.yaml`。
INIT_CONFIG_COMMANDS: Final = frozenset({"init-config"})

#: 生成器的完整模板：每个键上一行注释，段名也不落下。
_CENTER_CONFIG_TEMPLATE: Final = """\
# CogLink center 配置（由 `coglink-center init-config` 生成）
# 每个键上方一行注释；改完后用 `coglink-center run --config <本文件>` 启动。
version: 1

# 服务监听与对外地址
server:
  # 监听地址：前置反向代理时保持 127.0.0.1，不要把端口直接暴露到公网
  host: "127.0.0.1"
  # 监听端口
  port: 8080
  # 对外访问地址：写进设备登记与客户端配置，必须是 http(s) 绝对 URL
  public_url: "{public_url}"
  # 是否信任反向代理传来的 X-Forwarded-* 头（部署在 Nginx 后面时设 true）
  trust_proxy: true
  # 请求体上限（MiB），超过返回 413
  max_body_mb: 32

# 三个 SQLite 库与知识库二进制目录
storage:
  # admin 库：管理员、会话、审计与幂等记录
  admin_db: "/var/lib/coglink/admin.db"
  # forward 库：设备登记与转发面状态
  forward_db: "/var/lib/coglink/forward.db"
  # knowledge 库：知识库发布事务
  knowledge_db: "/var/lib/coglink/knowledge.db"
  # 知识库二进制对象目录
  blob_dir: "/var/lib/coglink/blobs"

# 会话、CSRF 与登录策略
security:
  # 管理页会话有效期（小时）
  session_hours: 12
  # 管理 API token 默认有效期（天）
  admin_token_ttl_days: 90
  # CSRF 头名：写请求必须回带同名头
  csrf_header: "X-CSRF-Token"
  # 登录失败在窗口内允许的次数
  max_login_attempts: 5
  # 登录失败计数窗口（秒）
  login_window_seconds: 300
  # 会话签名密钥文件；不存在时服务拒绝启动（需现场生成）
  secret_key_file: "/etc/coglink/secret_key"

# 被控端登记配额与淘汰策略
edge:
  # 被控端身份总量上限；0 表示不限制
  max_devices: 0
  # 超限动作：evict_oldest 淘汰最久未活动，reject 直接拒绝登记
  eviction: "evict_oldest"
  # 淘汰宽限期（小时）：最近活动过的设备不参与淘汰
  eviction_grace_hours: 24
  # 淘汰冷却期（小时）：被淘汰设备在此期间重新登记会被拒绝
  eviction_cooldown_hours: 24
  # 单次 purge 最多处理的设备数
  purge_batch_limit: 200

# 任务面超时与输出保留
tasks:
  # watchdog 扫描间隔（秒）
  watchdog_interval_seconds: 5
  # 任务输出保留的头部字节数
  output_head_bytes: 32768
  # 任务输出保留的尾部字节数
  output_tail_bytes: 32768
  # 任务输出保留时长（小时）
  output_retention_hours: 72
  # 任务元数据保留天数
  task_metadata_retention_days: 30

# 知识库限额
knowledge:
  # 单文件上限（MiB）
  max_file_mb: 5
  # 单节点文件数上限
  max_files: 20000
  # 单次 bundle 上限（MiB）
  max_bundle_mb: 200
  # 单次提交文件数上限
  max_submission_files: 200
  # 是否只接受 Markdown
  allow_markdown_only: true

# 日志
logging:
  # 日志级别：debug / info / warning / error
  level: "info"
  # 日志目录
  dir: "/var/log/coglink"

# 令牌（只有 center 有这一段）
tokens:
  # 客户端令牌，长度 >= 20；center 启动时同步进库，改这里重启即生效
  client: "{client}"
  # 被控端内置注册令牌，格式 edge_enroll-<32 位十六进制>；只写进 edge 构建配置
  edge_enroll: "{edge_enroll}"
"""


def render_center_config(*, public_url: str, client: str, edge_enroll: str) -> str:
    """渲染完整 `center.yaml`；令牌由调用方生成，便于测试固定格式。"""
    return _CENTER_CONFIG_TEMPLATE.format(
        public_url=public_url, client=client, edge_enroll=edge_enroll
    )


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
    if args_list and args_list[0] in CLIENT_TOKEN_COMMANDS:
        return _create_client_token(args_list[1:])
    if args_list and args_list[0] in CLIENT_ENROLLMENT_COMMANDS:
        return _create_client_enrollment(args_list[1:])
    if args_list and args_list[0] in ADMIN_TOKEN_COMMANDS:
        return _create_admin_token(args_list[1:])
    if args_list and args_list[0] in ENROLL_TOKEN_COMMANDS:
        return _create_enroll_token(args_list[1:])
    if args_list and args_list[0] in INIT_CONFIG_COMMANDS:
        return _init_config(args_list[1:])

    if args_list and args_list[0] == "check-config":
        return _check_config(args_list[1:])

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
    except (CredentialError, SecretKeyError) as exc:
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


def _check_config(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="coglink-center check-config", description="校验 Center 配置和启动凭据。"
    )
    parser.add_argument("--config", type=Path, help=CONFIG_HELP)
    args = parser.parse_args(argv)
    config = _load_config(resolve_config_path(args.config, DEFAULT_CONFIG_PATH))
    if config is None:
        return 2
    try:
        validate_startup_credentials(config)
    except CredentialError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print("Center 配置校验通过")
    return 0


def _init_config(argv: list[str]) -> int:
    """`coglink-center init-config`：写出一份带注释的完整 `center.yaml`（P14 C-1）。

    已存在且没有 `--force` 时退出码 2 且一个字节都不动；`--public-url` 先过
    `CenterServer` 的同一套校验，避免把非法地址写进文件。
    """
    parser = argparse.ArgumentParser(
        prog="coglink-center init-config",
        description="生成带注释的完整 center.yaml。",
    )
    parser.add_argument("--out", type=Path, required=True, help="输出路径")
    parser.add_argument("--public-url", required=True, help="对外访问地址（http/https）")
    parser.add_argument("--force", action="store_true", help="覆盖已存在的文件")
    args = parser.parse_args(argv)

    out = args.out.expanduser()
    if out.exists() and not args.force:
        print(f"配置文件已存在：{out}（未覆盖；确认覆盖请加 --force）", file=sys.stderr)
        return 2
    try:
        CenterServer(public_url=args.public_url)
    except ValidationError as exc:
        print(f"--public-url 不合法：{exc.errors()[0]['msg']}", file=sys.stderr)
        return 2

    atomic_write_text(
        out,
        render_center_config(
            public_url=args.public_url,
            client=f"client-{secrets.token_hex(16)}",
            edge_enroll=f"edge_enroll-{secrets.token_hex(16)}",
        ),
        mode=0o600,
    )
    print(f"已生成：{out}")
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
        try:
            validate_admin_password(password)
        except PasswordPolicyError as exc:
            print(f"密码强度不足：{exc.message}", file=sys.stderr)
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
    passwd = sub.add_parser("passwd", help="修改管理员口令（从 stdin 读取，不接收命令行明文）")
    passwd.add_argument("--username", required=True)
    passwd.add_argument("--config", type=Path, default=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.command == "passwd":
        return _admin_passwd(args.username, args.config)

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


def _admin_passwd(username: str, config_path: Path | None) -> int:
    config = _load_config(resolve_config_path(config_path, DEFAULT_CONFIG_PATH))
    if config is None:
        return 2

    password = _read_password()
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
    request_id = new_request_id()
    try:
        row = conn.execute(
            "SELECT user_id FROM admin_user WHERE username = ?", (username,)
        ).fetchone()
        if row is None:
            print(f"管理员不存在：{username}", file=sys.stderr)
            return 1
        user_id = str(row["user_id"])
        with conn:
            conn.execute(
                "UPDATE admin_user SET password_hash = ? WHERE user_id = ?",
                (hash_secret(password), user_id),
            )
            conn.execute(
                "INSERT INTO admin_audit"
                " (audit_id, actor_type, actor_id, action, resource_type, resource_id,"
                " request_id, ip, result, error_code, detail_json, created_at)"
                " VALUES (?, 'system', 'coglink-center', 'admin.user.passwd', 'admin_user',"
                " ?, ?, NULL, 'ok', NULL, ?, ?)",
                (
                    new_ulid(),
                    username,
                    request_id,
                    json.dumps(
                        {
                            "reason": "password_change",
                            "target": username,
                            "source_ip": None,
                            "request_id": request_id,
                            "user_id": user_id,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    utc_now_rfc3339(),
                ),
            )
    finally:
        conn.close()

    print(f"口令已更新：{username}")
    return 0


def _require_db(path: Path) -> bool:
    """CLI 不自动建库：库缺失说明这台机器还没 init/启动过，直接说清楚。"""
    if path.is_file():
        return True
    print(f"数据库不存在：{path}", file=sys.stderr)
    print(
        "请先运行 coglink-center init-config 生成配置，并启动一次 coglink-center 完成建库。",
        file=sys.stderr,
    )
    return False


def _create_client_token(argv: list[str]) -> int:
    """`coglink-center create-client-token`：签发控制端 client_token。

    一次生成一套新的 `principal(role=client)` + `kb_node`，两处 id 同值；
    明文只在本次输出里出现一次，库里只存 argon2id 哈希。
    """
    parser = argparse.ArgumentParser(
        prog="coglink-center create-client-token",
        description="签发控制端 client_token：明文只显示一次，库里只存哈希。",
    )
    parser.add_argument("--config", type=Path, default=None, help=CONFIG_HELP)
    parser.add_argument("--node-name", default=None, help="节点显示名；缺省用 principal_id")
    parser.add_argument("--json", action="store_true", help="只输出 JSON")
    args = parser.parse_args(argv)

    config = _load_config(resolve_config_path(args.config, DEFAULT_CONFIG_PATH))
    if config is None:
        return 2
    forward_path = Path(config.storage.forward_db)
    knowledge_path = Path(config.storage.knowledge_db)
    if not _require_db(forward_path) or not _require_db(knowledge_path):
        return 2

    principal_id = new_ulid()
    node_id = principal_id
    name = args.node_name or f"client-{principal_id}"
    token = secrets.token_urlsafe(32)
    created_at = utc_now_rfc3339()

    forward = Database(path=forward_path, migrations_dir=default_migrations_dir("center_forward"))
    knowledge = Database(
        path=knowledge_path, migrations_dir=default_migrations_dir("center_knowledge")
    )
    forward.migrate()
    knowledge.migrate()

    fconn = forward.connect()
    try:
        with fconn:
            fconn.execute(
                "INSERT INTO principal"
                " (principal_id, role, entity_id, name, secret_hash, enabled, created_at)"
                " VALUES (?, 'client', ?, ?, ?, 1, ?)",
                (principal_id, principal_id, name, hash_secret(token), created_at),
            )
        kconn = knowledge.connect()
        try:
            with kconn:
                kconn.execute(
                    "INSERT INTO kb_node (node_id, name, enabled, created_at) VALUES (?, ?, 1, ?)",
                    (node_id, name, created_at),
                )
        except sqlite3.Error:
            # 两个库没有跨库事务；节点写失败时撤回 principal，避免留下半套身份。
            with fconn:
                fconn.execute("DELETE FROM principal WHERE principal_id = ?", (principal_id,))
            raise
        finally:
            kconn.close()
    except sqlite3.Error as exc:
        print(f"签发失败：{exc}", file=sys.stderr)
        return 1
    finally:
        fconn.close()

    if args.json:
        print(
            json.dumps(
                {"client_token": token, "principal_id": principal_id, "node_id": node_id},
                ensure_ascii=False,
            )
        )
        return 0
    print(f"principal_id: {principal_id}")
    print(f"node_id: {node_id}")
    print(f"client_token: {token}")
    print("注意：明文只显示这一次，库里只保存哈希。", file=sys.stderr)
    return 0


def _create_client_enrollment(argv: list[str]) -> int:
    """`coglink-center create-client-enrollment`：签发一次性客户端登记码。"""
    parser = argparse.ArgumentParser(
        prog="coglink-center create-client-enrollment",
        description="签发一次性客户端登记码：明文只显示一次，库里只存 argon2id 哈希。",
    )
    parser.add_argument("--config", type=Path, default=None, help=CONFIG_HELP)
    parser.add_argument("--name", required=True, help="登记后的客户端/节点显示名")
    parser.add_argument(
        "--ttl-hours",
        type=int,
        default=24,
        help="登记码有效期（小时，1..168，默认 24）",
    )
    parser.add_argument("--json", action="store_true", help="只输出 JSON")
    args = parser.parse_args(argv)

    if not 1 <= args.ttl_hours <= 168:
        parser.error("--ttl-hours 必须在 1..168 之间")
    name = args.name.strip()
    if not name:
        parser.error("--name 不能为空")

    config = _load_config(resolve_config_path(args.config, DEFAULT_CONFIG_PATH))
    if config is None:
        return 2

    code = f"client_enroll-{secrets.token_hex(16)}"
    enroll_id = new_ulid()
    created_at = utc_now_rfc3339()
    expires_at = to_rfc3339(utc_now() + timedelta(hours=args.ttl_hours))
    database = Database(
        path=Path(config.storage.forward_db),
        migrations_dir=default_migrations_dir("center_forward"),
    )
    database.migrate()
    conn = database.connect()
    try:
        conn.execute(
            "INSERT INTO client_enroll_token"
            " (enroll_id, name, token_hash, created_at, expires_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (enroll_id, name, hash_secret(code), created_at, expires_at),
        )
        conn.commit()
    except sqlite3.Error:
        print("签发失败：数据库写入失败", file=sys.stderr)
        return 1
    finally:
        conn.close()

    if args.json:
        print(
            json.dumps(
                {"code": code, "name": name, "expires_at": expires_at},
                ensure_ascii=False,
            )
        )
        return 0
    print(f"name: {name}")
    print(f"expires_at: {expires_at}")
    print(f"code: {code}")
    print("注意：登记码明文只显示这一次，库里只保存哈希，且只能兑换一次。", file=sys.stderr)
    return 0


def _create_admin_token(argv: list[str]) -> int:
    """`coglink-center create-admin-token`：签发管理端 Bearer token（P5-R17）。

    随机签发只打印一次，存 argon2id 哈希；预置令牌从 stdin 导入，存 SHA-256 指纹。
    """
    parser = argparse.ArgumentParser(
        prog="coglink-center create-admin-token",
        description="签发管理端 Bearer token：明文只显示一次，库里只存哈希。",
    )
    parser.add_argument("--config", type=Path, default=None, help=CONFIG_HELP)
    parser.add_argument(
        "--role",
        default="admin",
        choices=("viewer", "operator", "admin"),
        help="令牌角色（默认 admin）",
    )
    parser.add_argument("--expires-days", type=int, default=90, help="有效期天数（默认 90）")
    parser.add_argument("--json", action="store_true", help="只输出 JSON")
    parser.add_argument(
        "--from-stdin", action="store_true", help="从标准输入导入预置令牌，只输出元数据"
    )
    args = parser.parse_args(argv)

    if args.expires_days <= 0:
        print("--expires-days 必须为正整数", file=sys.stderr)
        return 2

    config = _load_config(resolve_config_path(args.config, DEFAULT_CONFIG_PATH))
    if config is None:
        return 2
    admin_path = Path(config.storage.admin_db)
    if not _require_db(admin_path):
        return 2

    if args.from_stdin:
        lines = [line for line in sys.stdin.read().split("\n") if line.strip()]
        if len(lines) != 1 or not re.fullmatch(r"[A-Za-z0-9._~+/=\-]{20,}", lines[0]):
            print("预置 admin token 必须是单行合法的 Bearer 令牌", file=sys.stderr)
            return 2
        token = lines[0]
    else:
        token = secrets.token_urlsafe(32)

    token_id = new_ulid()
    name = "admin-install-preset" if args.from_stdin else f"admin-cli-{token_id}"
    token_hash = fingerprint_secret(token) if args.from_stdin else hash_secret(token)
    created_at = utc_now_rfc3339()
    expires_at = to_rfc3339(utc_now() + timedelta(days=args.expires_days))

    database = Database(path=admin_path, migrations_dir=default_migrations_dir("center_admin"))
    conn = database.connect()
    try:
        with conn:
            existing: list[sqlite3.Row] = []
            if args.from_stdin:
                # name 没有 UNIQUE 约束，串行化查询和插入以避免并发重复导入。
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT token_id, token_hash, role, enabled, prefix, revoked_at, expires_at"
                    " FROM admin_token WHERE name = ?",
                    (name,),
                ).fetchall()
            if existing:
                row = existing[0]
                if (
                    len(existing) != 1
                    or not secrets.compare_digest(str(row["token_hash"]), token_hash)
                    or row["role"] != args.role
                    or not row["enabled"]
                    or row["prefix"] != token[:8]
                    or row["revoked_at"] is not None
                    or (row["expires_at"] is not None and row["expires_at"] <= created_at)
                ):
                    print("已存在冲突或不可用的预置 admin token，保留原记录", file=sys.stderr)
                    return 1
                token_id = str(row["token_id"])
            else:
                conn.execute(
                    "INSERT INTO admin_token"
                    " (token_id, name, token_hash, role, enabled, created_at,"
                    "  prefix, expires_at)"
                    " VALUES (?, ?, ?, ?, 1, ?, ?, ?)",
                    (token_id, name, token_hash, args.role, created_at, token[:8], expires_at),
                )
    except sqlite3.Error as exc:
        print(f"签发失败：{exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()

    if args.from_stdin:
        if args.json:
            print(json.dumps({"token_id": token_id}, ensure_ascii=False))
        else:
            print(f"token_id: {token_id}")
        return 0
    if args.json:
        print(json.dumps({"token": token, "token_id": token_id}, ensure_ascii=False))
        return 0
    print(f"token_id: {token_id}")
    print(f"role: {args.role}")
    print(f"expires_at: {expires_at}")
    print(f"token: {token}")
    print("注意：明文只显示这一次，库里只保存哈希；令牌等同管理员权限，不得外传。", file=sys.stderr)
    return 0


def _create_enroll_token(argv: list[str]) -> int:
    """`coglink-center create-enroll-token`：签发被控端内置注册令牌（按批次）。

    明文只在本次输出里出现一次；库里写 SHA-256 指纹（enroll 必须按值检索，
    不能用带盐哈希，见 `common/credentials.py` 的分工说明）。
    """
    parser = argparse.ArgumentParser(
        prog="coglink-center create-enroll-token",
        description="签发被控端内置注册令牌：明文只显示一次，库里只存哈希。",
    )
    parser.add_argument("--config", type=Path, default=None, help=CONFIG_HELP)
    parser.add_argument("--batch", required=True, help="批次标签（打进设备包时用于对账）")
    parser.add_argument("--max-uses", type=int, required=True, help="该批次最多可登记的设备数")
    expires = parser.add_mutually_exclusive_group(required=True)
    expires.add_argument("--expires", default=None, help="到期日期 YYYY-MM-DD")
    expires.add_argument("--expires-days", type=int, default=None, help="从今天起多少天后到期")
    parser.add_argument("--json", action="store_true", help="只输出 JSON")
    args = parser.parse_args(argv)

    if args.max_uses < 1:
        parser.error("--max-uses 必须大于等于 1")
    if args.expires_days is not None and args.expires_days < 1:
        parser.error("--expires-days 必须大于 0")

    if args.expires is not None:
        try:
            parsed = parse_rfc3339(args.expires)
        except ValueError:
            try:
                day = date.fromisoformat(args.expires)
            except ValueError:
                parser.error("--expires 必须是 YYYY-MM-DD 或带时区的 RFC 3339")
            if day <= date.today():
                parser.error("--expires 必须是未来日期")
            expires_at = f"{day.isoformat()}T23:59:59+00:00"
        else:
            expires_at = to_rfc3339(parsed)
    else:
        expires_at = to_rfc3339(utc_now() + timedelta(days=args.expires_days))

    config = _load_config(resolve_config_path(args.config, DEFAULT_CONFIG_PATH))
    if config is None:
        return 2
    forward_path = Path(config.storage.forward_db)

    # `12`/`11` 约定：令牌值形如 `<purpose>-<32 hex>`，便于从日志认出用途。
    token = f"edge_enroll-{secrets.token_hex(16)}"
    enroll_id = new_ulid()
    database = Database(path=forward_path, migrations_dir=default_migrations_dir("center_forward"))
    database.migrate()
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
        conn.commit()
    except sqlite3.IntegrityError as exc:
        print(f"签发失败：{exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()

    if args.json:
        print(
            json.dumps(
                {
                    "edge_enroll_token": token,
                    "token": token,
                    "enroll_id": enroll_id,
                    "batch": args.batch,
                    "max_uses": args.max_uses,
                    "expires_at": expires_at,
                },
                ensure_ascii=False,
            )
        )
        return 0
    print(f"enroll_id: {enroll_id}")
    print(f"batch: {args.batch}")
    print(f"max_uses: {args.max_uses}")
    print(f"expires_at: {expires_at}")
    # 明文只在这一刻打印一次：不进日志、不落库、不回显。
    print(f"token: {token}")
    print(f"COGLINK_EDGE_TOKEN={token}")
    print("把该值写入 ops/packaging/edge.yaml 的 tokens.edge_token 后重新构建 coglink-edge")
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
