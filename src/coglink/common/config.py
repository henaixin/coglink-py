"""三端配置模型、启动时校验与三层加载（P0-03 + P1-05）。

字段与默认值逐条对应 `11` §2.1 / §2.2 / §2.3；三份样例在 `ops/examples/`。
校验规则：
- `extra=forbid`：未知字段、未知段一律启动失败，不静默忽略（CFG-003）；
- 必填项缺失或类型不符 → `ConfigError` 指出字段路径，且校验先于任何 DB / 文件系统访问（CFG-001）；
- 分层**默认值 < 文件 < 环境变量**（`07` P1-05）：模型默认值兜底，`COGLINK__SECTION__KEY`
  逐键覆盖文件（CFG-002）。哪一层的值最终生效由 `ConfigOrigins` 记录，不用猜；
- secret 只以 `SecretStr` 承载，`public_view()` 与加载日志一律掩码（CFG-002）；
- edge 配置出现 `device_id` / `device_secret` / `secret_ref` 即启动失败（CFG-005）。
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Final, Generic, Literal, Self, TypeVar, get_args
from urllib.parse import urlsplit

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from coglink.common.certs import validate_ca_pem
from coglink.common.log import get_logger
from coglink.common.redact import MASK as _REDACT_MASK

__all__ = [
    "CONFIG_PATH_ENV",
    "LAYER_ORDER",
    "ClientConfig",
    "ConfigError",
    "ConfigOrigins",
    "ConfigSource",
    "CenterConfig",
    "EdgeConfig",
    "LoadedConfig",
    "field_paths",
    "load_center_config",
    "load_center_layers",
    "load_client_config",
    "load_client_layers",
    "load_edge_config",
    "load_edge_layers",
    "resolve_config_path",
]

#: 掩码常量在 `common.redact` 里定义（日志与错误 `details` 共用同一份实现）。
MASK = _REDACT_MASK

logger = get_logger(__name__)

ENV_PREFIX = "COGLINK"
ENV_SEPARATOR = "__"

#: 入口层「配置文件在哪」的环境变量。安装器把它写进 MCP 条目的 `env`，三个入口
#: 都必须认它：装到非默认路径时，MCP 客户端拉起 `coglink-client mcp` 不带
#: `--config` 也要能找到同一个文件。
CONFIG_PATH_ENV = "COGLINK_CONFIG"

#: `11` §2 要求「secret 不允许写入日志或 config show 输出」。键名精确匹配，
#: 因为 `client_token_ref` 只是凭据引用（keyring 条目名），不是 secret 本体。
SENSITIVE_KEYS = frozenset(
    {
        "token",
        "secret",
        "device_secret",
        "client_secret",
        "secret_hash",
        "password",
        "admin_password",
        "connection_password",
    }
)

_HTTP_SCHEMES = frozenset({"http", "https"})
_WS_SCHEMES = frozenset({"ws", "wss"})

#: 旧字段 / 不允许由配置承载的键。`11` §2.1 与 §2.3 各有一条硬门禁：
#: 被控端身份只在 `<state_dir>/device.json`；控制端的四个旧凭据字段已合并为 `client_token`。
#: 两者都必须**定向报错**，不能只落到 `extra=forbid` 的「未知字段」上——那样用户看到的是
#: 「拼写错了」，而真正的原因是「这套配置的语义已经变了」。
_FORBIDDEN_KEYS: dict[str, tuple[frozenset[str], str]] = {
    "client": (
        frozenset({"client_secret_ref", "node_token_ref", "manage_token_ref", "management_token"}),
        "控制端已合并为单一 `client_token`，请重新执行 `coglink-client init --token-file`",
    ),
    "edge": (
        frozenset({"device_id", "device_secret", "secret_ref"}),
        "被控端身份只在 <state_dir>/device.json，不得由配置覆盖",
    ),
}


class ConfigError(Exception):
    """启动期配置错误：带字段路径与原因，供运维直接定位。"""

    def __init__(self, errors: Sequence[tuple[str, str]], *, source: str = "") -> None:
        if not errors:
            raise ValueError("ConfigError 至少需要一条错误")
        self.errors: tuple[tuple[str, str], ...] = tuple(errors)
        self.source = source
        self.field = self.errors[0][0]
        super().__init__(self._render())

    def _render(self) -> str:
        head = f"配置启动校验失败（{self.source}）：" if self.source else "配置启动校验失败："
        return head + "；".join(f"{field} — {message}" for field, message in self.errors)


def _validate_url(value: str, schemes: frozenset[str], *, field: str) -> str:
    parsed = urlsplit(value)
    allowed = " | ".join(sorted(schemes))
    if parsed.scheme not in schemes:
        raise ValueError(f"{field} 的 scheme 必须是 {allowed}，实际是 {value!r}")
    if not parsed.netloc:
        raise ValueError(f"{field} 缺少主机名：{value!r}")
    return value


def _optional_ca_pem(value: str | None) -> str | None:
    """`center.ca_pem` 的共享校验：缺省保持系统信任，出现则必须是合法 PEM。"""
    if value is None:
        return None
    return validate_ca_pem(value)


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# ------------------------------------------------------------------ local-client


class ClientIdentity(_Section):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)


class ClientCenter(_Section):
    ws_url: str
    api_url: str
    tls_verify: bool = True
    ca_pem: str | None = None
    connect_timeout_ms: int = Field(default=10000, gt=0)
    reconnect_min_ms: int = Field(default=1000, gt=0)
    reconnect_max_ms: int = Field(default=60000, gt=0)

    @field_validator("ws_url")
    @classmethod
    def _check_ws_url(cls, value: str) -> str:
        return _validate_url(value, _WS_SCHEMES, field="center.ws_url")

    @field_validator("api_url")
    @classmethod
    def _check_api_url(cls, value: str) -> str:
        return _validate_url(value, _HTTP_SCHEMES, field="center.api_url")

    @field_validator("ca_pem")
    @classmethod
    def _check_ca_pem(cls, value: str | None) -> str | None:
        return _optional_ca_pem(value)

    @model_validator(mode="after")
    def _check_reconnect_window(self) -> Self:
        if self.reconnect_min_ms > self.reconnect_max_ms:
            raise ValueError("center.reconnect_min_ms 不得大于 reconnect_max_ms")
        return self


class ClientCredentials(_Section):
    """控制端唯一凭据的三处存放（`11` §2.1 表）。"""

    token_store: Literal["keyring", "file", "inline"] = "keyring"
    client_token_ref: str | None = None
    token: SecretStr | None = None

    @model_validator(mode="after")
    def _check_source_matches_store(self) -> Self:
        if self.token_store == "keyring" and not self.client_token_ref:
            raise ValueError(
                "credentials.token_store=keyring 时必须给出 client_token_ref（keyring 条目名）"
            )
        if self.token_store == "inline" and self.token is None:
            raise ValueError("credentials.token_store=inline 时必须在配置中给出 token")
        return self


class ClientKnowledge(_Section):
    node_id: str = Field(min_length=1)
    workspace: str = "~/.local/state/coglink/workspace"
    state_dir: str = "~/.local/state/coglink"
    ignore_file: str = ".coglinkignore"
    version_check_timeout_ms: int = Field(default=5000, gt=0)
    download_timeout_ms: int = Field(default=60000, gt=0)
    max_bundle_mb: int = Field(default=200, gt=0)
    max_file_mb: int = Field(default=5, gt=0)


class ClientTasks(_Section):
    heartbeat_interval_ms: int = Field(default=30000, gt=0)
    deadline_ms: int = Field(default=1800000, gt=0)
    stale_ttl_ms: int = Field(default=65000, gt=0)


class ClientLogging(_Section):
    level: Literal["debug", "info", "warning", "error"] = "info"
    file: str = Field(min_length=1)


class _Config(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1] = 1

    def public_view(self) -> dict[str, object]:
        """可安全落日志 / 输出的形态：敏感键按名字掩码，secret 本体永不出现在结果里。"""
        dumped = self.model_dump(mode="python")
        return {str(key): _mask(value, key=str(key)) for key, value in dumped.items()}


def _mask(value: object, *, key: str) -> object:
    if key in SENSITIVE_KEYS:
        return MASK
    if isinstance(value, Mapping):
        return {
            str(k): (
                MASK if key == "tokens" and k in {"admin", "client", "edge_enroll"}
                else _mask(v, key=str(k))
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_mask(item, key=key) for item in value]
    if isinstance(value, SecretStr):
        return MASK
    return value


class SerialSetting(_Section):
    """`12` §1.4：串口白名单。默认拒绝；`"*"` 是配置错误，不是放行。"""

    allow: list[str] = Field(default_factory=list)
    max_read_bytes: int = Field(default=65536, gt=0, le=65536)

    @field_validator("allow")
    @classmethod
    def _no_wildcard(cls, value: list[str]) -> list[str]:
        if "*" in value:
            raise ValueError("serial.allow 不允许 '*'（必须逐条列出）")
        return value


class ClientConfig(_Config):
    client: ClientIdentity
    center: ClientCenter
    credentials: ClientCredentials
    knowledge: ClientKnowledge
    tasks: ClientTasks = ClientTasks()
    serial: SerialSetting = Field(default_factory=SerialSetting)
    logging: ClientLogging

    @field_validator("knowledge")
    @classmethod
    def _check_node_id_matches_client(
        cls, value: ClientKnowledge, info: ValidationInfo[object]
    ) -> ClientKnowledge:
        """`knowledge.node_id` 必须等于 `client.id`。

        两者写的是同一个 `principal(role='client').entity_id`：WS 注册用 `client.id`，
        而 `/api/v1/kb/nodes/{node_id}/...` 与 `POST /api/v1/kb/submissions` 用
        `knowledge.node_id` 反查同一条身份。不一致时 node-scoped 端点必然 401，
        `sync_get_submission` 也会因为作用域对不上而 403——所以在加载配置时就拒绝，
        而不是留到运行时变成「token 看起来有效、端点却全挂」。
        """
        identity = info.data.get("client")
        if isinstance(identity, ClientIdentity) and value.node_id != identity.id:
            raise ValueError(
                "knowledge.node_id 必须等于 client.id（两者是同一个"
                " principal(role=client).entity_id）："
                f"client.id={identity.id!r}，knowledge.node_id={value.node_id!r}"
            )
        return value


# ------------------------------------------------------------------------ center


class CenterServer(_Section):
    host: str = "127.0.0.1"
    port: int = Field(default=8080, ge=1, le=65535)
    public_url: str
    trust_proxy: bool = True
    max_body_mb: int = Field(default=32, gt=0)

    @field_validator("public_url")
    @classmethod
    def _check_public_url(cls, value: str) -> str:
        return _validate_url(value, _HTTP_SCHEMES, field="server.public_url")


class CenterStorage(_Section):
    admin_db: str = Field(min_length=1)
    forward_db: str = Field(min_length=1)
    knowledge_db: str = Field(min_length=1)
    blob_dir: str = Field(min_length=1)

    @model_validator(mode="after")
    def _check_three_distinct_dbs(self) -> Self:
        paths = [self.admin_db, self.forward_db, self.knowledge_db]
        if len(set(paths)) != 3:
            raise ValueError("storage 的三个数据库必须是三个不同的文件")
        return self


class CenterSecurity(_Section):
    session_hours: int = Field(default=12, gt=0)
    admin_token_ttl_days: int = Field(default=90, gt=0)
    csrf_header: str = Field(default="X-CSRF-Token", min_length=1)
    max_login_attempts: int = Field(default=5, gt=0)
    login_window_seconds: int = Field(default=300, gt=0)
    #: `08` §三：安装时生成的会话签名密钥。缺失即启动失败（specs/R4-P4.md 注 11）。
    #: 测试与容器部署可覆盖；生产默认路径固定。
    secret_key_file: str = Field(default="/etc/coglink/secret_key", min_length=1)


class CenterEdge(_Section):
    max_devices: int = Field(default=0, ge=0)
    eviction: Literal["evict_oldest", "reject"] = "evict_oldest"
    eviction_grace_hours: int = Field(default=24, ge=0)
    eviction_cooldown_hours: int = Field(default=24, ge=0)
    purge_batch_limit: int = Field(default=200, gt=0)


class CenterTasks(_Section):
    watchdog_interval_seconds: int = Field(default=5, gt=0)
    output_head_bytes: int = Field(default=32768, gt=0)
    output_tail_bytes: int = Field(default=32768, gt=0)
    output_retention_hours: int = Field(default=72, gt=0)
    task_metadata_retention_days: int = Field(default=30, gt=0)


class CenterKnowledge(_Section):
    max_file_mb: int = Field(default=5, gt=0)
    max_files: int = Field(default=20000, gt=0)
    max_bundle_mb: int = Field(default=200, gt=0)
    max_submission_files: int = Field(default=200, gt=0)
    allow_markdown_only: bool = True
    #: 过渡开关：旧客户端（1.3.x/1.4.0/1.4.1）不带 `X-CogLink-Node-Id`。
    #: 打开后按 token 逐个比对所有启用 client（最多 64 个），让多 client 现场在
    #: 升级客户端之前继续可用；代价是失败请求最多 64 次 argon2，**升级完应关闭**。
    compat_client_scan: bool = False


class CenterLogging(_Section):
    level: Literal["debug", "info", "warning", "error"] = "info"
    dir: str = Field(min_length=1)


class CenterTokens(_Section):
    """Center 启动时同步的登记与管理 API 令牌。

    `edge_enroll` 与 `admin` 的格式固定为 `<purpose>-<32 hex>`。

    R20：`client_id` 让部署脚本能签发**随机身份**的控制端——它同时是
    `principal.role='client'.entity_id` 与 `kb_node.node_id`。不写则沿用旧行为
    （固定 `config-client`），存量配置无需改动。
    """

    edge_enroll: str
    admin: str | None = Field(default=None, repr=False)
    #: 客户端令牌；center 启动时同步进库。不限前缀，兼容存量 43 字符 base64url。
    client: str | None = None
    #: 该令牌对应的控制端身份；为空时用 `config-client`。
    client_id: str | None = None

    @field_validator("edge_enroll")
    @classmethod
    def _check_edge_enroll(cls, value: str) -> str:
        if not re.fullmatch(r"edge_enroll-[0-9a-f]{32}", value):
            raise ValueError("tokens.edge_enroll 必须是 edge_enroll-<32 位小写十六进制>")
        return value

    @field_validator("admin")
    @classmethod
    def _check_admin(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"admin-[0-9a-f]{32}", value):
            raise ValueError("tokens.admin 必须是 admin-<32 位小写十六进制>")
        return value

    @field_validator("client")
    @classmethod
    def _check_client(cls, value: str | None) -> str | None:
        if value == "":
            return None
        if value is not None and len(value) < 20:
            raise ValueError("tokens.client 长度至少 20 个字符")
        return value

    @field_validator("client_id")
    @classmethod
    def _check_client_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not 1 <= len(value) <= 64:
            raise ValueError("tokens.client_id 长度必须在 1~64 之间")
        if re.search(r"\s", value):
            raise ValueError("tokens.client_id 不能含空白字符")
        return value


class CenterAdmin(_Section):
    username: str = Field(default="admin", min_length=1)
    password: SecretStr


class CenterConfig(_Config):
    server: CenterServer
    storage: CenterStorage
    security: CenterSecurity = CenterSecurity()
    edge: CenterEdge = CenterEdge()
    tasks: CenterTasks = CenterTasks()
    knowledge: CenterKnowledge = CenterKnowledge()
    logging: CenterLogging
    #: 没有内嵌令牌的存量配置仍可加载；生成器总会写出该段。
    tokens: CenterTokens | None = None
    admin: CenterAdmin | None = None


# -------------------------------------------------------------------- edge-agent


class EdgeAgent(_Section):
    name: str = Field(min_length=1)
    state_dir: str = Field(min_length=1)


class EdgeCenter(_Section):
    ws_url: str
    enroll_url: str
    tls_verify: bool = True
    ca_pem: str | None = None
    reconnect_min_ms: int = Field(default=1000, gt=0)
    reconnect_max_ms: int = Field(default=60000, gt=0)
    register_timeout_seconds: int = Field(default=60, gt=0)

    @field_validator("ws_url")
    @classmethod
    def _check_ws_url(cls, value: str) -> str:
        return _validate_url(value, _WS_SCHEMES, field="center.ws_url")

    @field_validator("enroll_url")
    @classmethod
    def _check_enroll_url(cls, value: str) -> str:
        return _validate_url(value, _HTTP_SCHEMES, field="center.enroll_url")

    @field_validator("ca_pem")
    @classmethod
    def _check_ca_pem(cls, value: str | None) -> str | None:
        return _optional_ca_pem(value)

    @model_validator(mode="after")
    def _check_reconnect_window(self) -> Self:
        if self.reconnect_min_ms > self.reconnect_max_ms:
            raise ValueError("center.reconnect_min_ms 不得大于 reconnect_max_ms")
        return self


class EdgeRuntime(_Section):
    fast_lane: int = Field(default=8, gt=0)
    slow_lane: int = Field(default=2, gt=0)
    queue_size: int = Field(default=32, gt=0)
    max_output_bytes: int = Field(default=1048576, gt=0)
    heartbeat_interval_ms: int = Field(default=30000, gt=0)
    default_deadline_ms: int = Field(default=1800000, gt=0)


class EdgeUpgrade(_Section):
    enabled: bool = True
    releases_dir: str = Field(default="/opt/coglink-agent/releases", min_length=1)
    current_link: str = Field(default="/opt/coglink-agent/current", min_length=1)
    previous_link: str = Field(default="/opt/coglink-agent/previous", min_length=1)
    self_check_seconds: int = Field(default=60, gt=0)


class EdgeLogging(_Section):
    level: Literal["debug", "info", "warning", "error"] = "info"
    dir: str = Field(min_length=1)


ADMIN_TOKEN_PLACEHOLDER: Final = "admin-" + "0" * 32


EDGE_TOKEN_PLACEHOLDER: Final = "edge_enroll-" + "0" * 32


class EdgeTokens(_Section):
    """外部或内嵌 edge 配置的注册令牌（`tokens.edge_token`）。

    与 center 的 `tokens.edge_enroll` 同形：`edge_enroll-<32 位小写十六进制>`。
    只用于首启登记，设备身份仍落在 `device.json`。
    """

    edge_token: SecretStr

    @field_validator("edge_token")
    @classmethod
    def _check_edge_token(cls, value: SecretStr) -> SecretStr:
        if not re.fullmatch(r"edge_enroll-[0-9a-f]{32}", value.get_secret_value()):
            raise ValueError("tokens.edge_token 必须是 edge_enroll-<32 位小写十六进制>")
        return value


class EdgeConfig(_Config):
    agent: EdgeAgent
    center: EdgeCenter
    runtime: EdgeRuntime = EdgeRuntime()
    serial: SerialSetting = Field(default_factory=SerialSetting)
    upgrade: EdgeUpgrade = EdgeUpgrade()
    logging: EdgeLogging
    #: 存量配置可没有该段；构建期 `edge.yaml` 总会写出。
    tokens: EdgeTokens | None = None


# ------------------------------------------------------------------------ loading

_ConfigT = TypeVar("_ConfigT", bound=_Config)


def _render_validation_error(exc: ValidationError) -> list[tuple[str, str]]:
    rendered: list[tuple[str, str]] = []
    for error in exc.errors():
        field = ".".join(str(part) for part in error["loc"]) or "<root>"
        kind = error["type"]
        if kind == "missing":
            rendered.append((field, "缺少必填项"))
        elif kind == "extra_forbidden":
            rendered.append((field, "未知字段（配置模型 extra=forbid，不接受未定义字段）"))
        else:
            rendered.append((field, error["msg"]))
    return rendered


def _read_raw(path: Path) -> dict[str, object]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError([("path", f"无法读取配置文件 {path}：{exc}")], source=str(path)) from exc
    except UnicodeDecodeError:
        raise ConfigError([("path", f"{path} 必须使用 UTF-8 编码")], source=str(path)) from None
    return _parse_yaml(text, str(path))


def _parse_yaml(text: str, path: str) -> dict[str, object]:
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        # PyYAML 的异常文本会包含原始行，其中可能有明文凭据。
        mark = exc.problem_mark if isinstance(exc, yaml.MarkedYAMLError) else None
        location = f"（第 {mark.line + 1} 行、第 {mark.column + 1} 列）" if mark else ""
        raise ConfigError([("path", f"{path} 不是合法 YAML{location}")], source=str(path)) from None
    if loaded is None:
        raise ConfigError([("path", f"{path} 是空配置")], source=str(path))
    if not isinstance(loaded, dict):
        raise ConfigError(
            [("path", f"{path} 的顶层必须是对象（mapping），实际是 {type(loaded).__name__}")],
            source=str(path),
        )
    return {str(key): value for key, value in loaded.items()}


def _environ(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def resolve_config_path(
    explicit: str | Path | None,
    default: str | Path | Callable[[], Path],
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """解析配置文件路径：显式 `--config` > `COGLINK_CONFIG` > 默认路径。

    `default` 允许传一个工厂：edge 的默认落点带「旧路径存在就提示迁移」的副作用，
    只有真正需要默认值时才该触发它，不能因为解析函数而提前执行。

    显式参数永远优先——两者都给且不同时以 `--config` 为准。环境变量只补
    「没有显式参数」的位置，不改变「文件内容」的三层加载顺序（`07` P1-05）。
    """
    if explicit is not None:
        return Path(explicit).expanduser()
    override = _environ(env).get(CONFIG_PATH_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    if isinstance(default, (str, Path)):
        return Path(default).expanduser()
    return default().expanduser()


def _split_env_name(name: str) -> tuple[str, str]:
    parts = name.split(ENV_SEPARATOR)
    if len(parts) != 3 or not parts[1] or not parts[2]:
        raise ConfigError(
            [
                (
                    name,
                    "覆盖名不合法：应为 COGLINK__SECTION__KEY（大写、双下划线分隔），"
                    "如 COGLINK__CENTER__WS_URL",
                )
            ]
        )
    return parts[1].lower(), parts[2].lower()


def _apply_env(
    raw: Mapping[str, object], env: Mapping[str, str]
) -> tuple[dict[str, object], frozenset[str]]:
    """把环境变量层叠到文件层之上，同时记下**被覆盖的字段路径**（用于 `origins`）。

    环境变量天生是字符串，这里不做类型转换：`pydantic` 的 lax 模式会按字段注解把它
    变成 `int` / `bool` / `Literal`，转换失败就是启动失败——这是想要的，手写一套
    `int()` / `bool("false")` 只会让「false 变成 True」这种坑重新出场。
    """
    merged = dict(raw)
    overridden: set[str] = set()
    for name in sorted(env):
        if not name.startswith(f"{ENV_PREFIX}{ENV_SEPARATOR}"):
            continue
        section, key = _split_env_name(name)
        node = merged.get(section)
        if node is None:
            node = {}
        if not isinstance(node, dict):
            raise ConfigError([(section, f"{section} 在配置文件里不是对象，无法被环境变量覆盖")])
        child = dict(node)
        child[key] = _coerce_env_list(section, key, env[name])
        merged[section] = child
        overridden.add(f"{section}.{key}")
    return merged, frozenset(overridden)


def _coerce_env_list(section: str, key: str, value: str) -> object:
    """`serial.allow` 在环境变量里是逗号分隔串，转成列表再交给 pydantic。

    其余字段保持原样：pydantic 的 lax 模式负责 `int` / `bool` / `Literal`，
    手写转换只会把 `"false"` 变成真值这类坑重新引进来。
    """
    if section == "serial" and key == "allow":
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


def _scan_forbidden(raw: Mapping[str, object], target: str) -> list[tuple[str, str]]:
    """在原始文件里逐层找禁用键（不依赖模型，先于 `extra=forbid` 给出定向提示）。"""
    entry = _FORBIDDEN_KEYS.get(target)
    if entry is None:
        return []
    forbidden, hint = entry
    found: list[tuple[str, str]] = []

    def walk(node: object, prefix: str) -> None:
        if isinstance(node, Mapping):
            for key, value in node.items():
                path = f"{prefix}{key}"
                if str(key) in forbidden:
                    found.append((path, f"{key} 不允许出现在配置中：{hint}"))
                walk(value, f"{path}.")
        elif isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, f"{prefix}{index}.")

    walk(raw, "")
    return found


# ------------------------------------------------------------------- 配置分层


class ConfigSource(StrEnum):
    """一个值最终来自哪一层。三层之外没有第四层（`07` P1-05）。"""

    DEFAULT = "default"
    FILE = "file"
    ENV = "env"


#: 从弱到强的覆盖顺序。`07` P1-05 的标题就是这三层的排列，不是随手写的常量。
LAYER_ORDER: Final[tuple[ConfigSource, ...]] = (
    ConfigSource.DEFAULT,
    ConfigSource.FILE,
    ConfigSource.ENV,
)


def _stronger(left: ConfigSource | None, right: ConfigSource) -> ConfigSource:
    """两层都给同一个字段赋值时谁生效：由 `LAYER_ORDER` 决定，而不是赋值先后。

    把「谁更强」交给常量，`LAYER_ORDER` 才不是一句注释：改动层序会同时改行为与来源记录。
    """
    if left is None:
        return right
    return left if LAYER_ORDER.index(left) > LAYER_ORDER.index(right) else right


@lru_cache(maxsize=8)
def field_paths(model: type[BaseModel]) -> frozenset[str]:
    """枚举模型的全部叶子字段路径（`edge.max_devices` 这种）。

    用途是让 `origin()` 能区分「字段存在但用了默认值」与「路径写错了」——
    两者都拿不到覆盖记录，混在一起会让 `config show --origins` 输出误导性的默认值。
    """
    collected: set[str] = set()

    def walk(current: type[BaseModel], prefix: str) -> None:
        for name, info in current.model_fields.items():
            path = f"{prefix}{name}"
            section = _section_type(info.annotation)
            if section is not None:
                walk(section, f"{path}.")
            else:
                collected.add(path)

    walk(model, "")
    return frozenset(collected)


def _section_type(annotation: object) -> type[BaseModel] | None:
    """取注解里的段模型；`Foo | None` 这类可选段也要展开成 `section.key`。

    `tokens` 对存量配置可选（没有内嵌令牌时整段不写），但它的键仍是真实字段，
    `config show --origins` 必须能单独查到 `tokens.edge_enroll`。
    """
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    for argument in get_args(annotation):
        if isinstance(argument, type) and issubclass(argument, BaseModel):
            return argument
    return None


def _leaves(node: object, prefix: str = "") -> Iterator[str]:
    """把原始 YAML 摊平成叶子路径列表，用来标记「文件层写过哪些字段」。"""
    if isinstance(node, Mapping):
        for key, value in node.items():
            yield from _leaves(value, f"{prefix}{key}.")
        return
    if isinstance(node, list):
        # R1 的三端配置里没有列表字段；将来有了也只是整段由某一层提供，按整体记一条。
        yield prefix.rstrip(".")
        return
    path = prefix.rstrip(".")
    if path:
        yield path


class ConfigOrigins:
    """字段路径 → 生效层级。没有记录的字段即 `default`（模型默认值）。"""

    __slots__ = ("_fields", "_origins")

    def __init__(self, origins: Mapping[str, ConfigSource], *, model: type[BaseModel]) -> None:
        self._origins: dict[str, ConfigSource] = dict(origins)
        self._fields: frozenset[str] = field_paths(model)

    def origin(self, path: str) -> ConfigSource:
        """`path` 必须是一个真实字段路径；未知路径抛 `KeyError`，不静默当成默认值。"""
        if path not in self._fields:
            raise KeyError(f"{path} 不是已知配置字段路径（拼写错误？见 field_paths()）")
        return self._origins.get(path, ConfigSource.DEFAULT)

    def as_dict(self) -> dict[str, ConfigSource]:
        """只返回**被覆盖**的字段（默认值占绝大多数，全列出来反而看不清）。"""
        return dict(self._origins)


@dataclass(frozen=True, slots=True)
class LoadedConfig(Generic[_ConfigT]):
    """三层叠加后的结果：配置本体 + 文件路径 + 每个字段的来源。"""

    config: _ConfigT
    path: Path
    origins: ConfigOrigins


def _validate(
    model: type[_ConfigT], raw: Mapping[str, object], *, source: str, target: str
) -> _ConfigT:
    forbidden = _scan_forbidden(raw, target)
    if forbidden:
        raise ConfigError(forbidden, source=source)
    try:
        config = model.model_validate(dict(raw))
    except ValidationError as exc:
        raise ConfigError(_render_validation_error(exc), source=source) from exc
    logger.info(
        "配置已加载",
        source=source,
        model=model.__name__,
        config=config.public_view(),
    )
    return config


def _load_layers(
    model: type[_ConfigT],
    path: str | Path,
    *,
    env: Mapping[str, str] | None,
    target: str,
) -> LoadedConfig[_ConfigT]:
    """默认值 < 文件 < env 的三层加载。参数 `target` 只用于禁用键扫描与定位。"""
    file_path = Path(path)
    raw = _read_raw(file_path)
    merged, env_paths = _apply_env(raw, _environ(env))

    origins: dict[str, ConfigSource] = {}
    for leaf in _leaves(raw):
        origins[leaf] = _stronger(origins.get(leaf), ConfigSource.FILE)
    for leaf in env_paths:
        origins[leaf] = _stronger(origins.get(leaf), ConfigSource.ENV)

    config = _validate(model, merged, source=str(path), target=target)
    logger.debug(
        "配置分层完成",
        source=str(path),
        env_overrides=sorted(env_paths),
    )
    return LoadedConfig(config=config, path=file_path, origins=ConfigOrigins(origins, model=model))


def load_client_config(path: str | Path, *, env: Mapping[str, str] | None = None) -> ClientConfig:
    """读取并校验 `client.yaml`；失败抛 `ConfigError`，不留下任何副作用。"""
    return load_client_layers(path, env=env).config


def load_center_config(path: str | Path, *, env: Mapping[str, str] | None = None) -> CenterConfig:
    """读取并校验 `center.yaml`；校验先于任何数据库访问（CFG-001）。"""
    return load_center_layers(path, env=env).config


def load_edge_config(path: str | Path, *, env: Mapping[str, str] | None = None) -> EdgeConfig:
    """读取并校验 `agent.yaml`；出现 `device_id` / `device_secret` / `secret_ref` 即失败。"""
    return load_edge_layers(path, env=env).config


def load_embedded_edge_config(payload: bytes, executable: Path) -> EdgeConfig:
    source = "内嵌 Edge 配置"
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigError([("path", "内嵌配置必须使用 UTF-8 编码")], source=source) from None
    config = _validate(EdgeConfig, _parse_yaml(text, source), source=source, target="edge")
    return _resolve_edge_paths(config, executable)


def load_client_layers(
    path: str | Path, *, env: Mapping[str, str] | None = None
) -> LoadedConfig[ClientConfig]:
    """同 `load_client_config`，另外带上每层来源（`config show --origins` 用）。"""
    loaded = _load_layers(ClientConfig, path, env=env, target="client")
    return LoadedConfig(
        config=_resolve_client_paths(loaded.config, loaded.path),
        path=loaded.path,
        origins=loaded.origins,
    )


def load_center_layers(
    path: str | Path, *, env: Mapping[str, str] | None = None
) -> LoadedConfig[CenterConfig]:
    file_only = {
        ("tokens", "edge_enroll"),
        ("tokens", "admin"),
        ("admin", "username"),
        ("admin", "password"),
    }
    overrides = {
        name: value
        for name, value in _environ(env).items()
        if not name.startswith(f"{ENV_PREFIX}{ENV_SEPARATOR}")
        or tuple(name.lower().split(ENV_SEPARATOR)[1:]) not in file_only
    }
    return _load_layers(CenterConfig, path, env=overrides, target="center")


def load_edge_layers(
    path: str | Path, *, env: Mapping[str, str] | None = None
) -> LoadedConfig[EdgeConfig]:
    loaded = _load_layers(EdgeConfig, path, env=env, target="edge")
    return LoadedConfig(
        config=_resolve_edge_paths(loaded.config, loaded.path),
        path=loaded.path,
        origins=loaded.origins,
    )


def _config_base_dir(path: Path) -> Path:
    """配置里相对路径的基准：配置文件所在目录（不是进程 CWD）。"""
    return path.expanduser().resolve().parent


def _expand_against(base: Path, value: str) -> str:
    """`~` 先展开；相对路径接到配置目录下，绝对路径原样保留。"""
    candidate = Path(value).expanduser()
    return str(candidate if candidate.is_absolute() else base / candidate)


def _resolve_client_paths(config: ClientConfig, path: Path) -> ClientConfig:
    """`knowledge.workspace` / `state_dir`、`logging.file` 按配置文件目录展开。

    现场缺陷：Agent 的工作目录不固定，`workspace: "workspace"` 按 CWD 解析会指向
    一个不存在的目录，安装时建好的工作区反而用不上。
    """
    base = _config_base_dir(path)
    knowledge = config.knowledge.model_copy(
        update={
            "workspace": _expand_against(base, config.knowledge.workspace),
            "state_dir": _expand_against(base, config.knowledge.state_dir),
        }
    )
    logging = config.logging.model_copy(update={"file": _expand_against(base, config.logging.file)})
    return config.model_copy(update={"knowledge": knowledge, "logging": logging})


def _posix_system_path(value: str) -> bool:
    """`/var/lib/...` / `/var/log/...` 这类 Linux 绝对路径。

    Windows 上 `Path("/var/lib").is_absolute()` 是 **False**：它会被当成“当前盘根目录”，
    再经 `_expand_against` 接到 onefile 的 `_MEIPASS` 临时目录下——device.json 与日志
    随进程退出一起消失，于是每次启动都重新注册，窗口永远停在“等待注册/重连”。
    """
    return value.startswith("/") and not value.startswith("//")


def _platform_edge_paths(
    state_dir: str,
    log_dir: str,
    *,
    platform: str,
    local_app_data: str | None,
) -> tuple[str, str]:
    """Windows 兜底：把 Linux 路径改到用户可写目录（`%LOCALAPPDATA%\\CogLink\\edge`）。"""
    if platform != "win32":
        return state_dir, log_dir
    root = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
    if _posix_system_path(state_dir):
        state_dir = str(root / "CogLink" / "edge" / "state")
    if _posix_system_path(log_dir):
        log_dir = str(root / "CogLink" / "edge" / "logs")
    return state_dir, log_dir


def _resolve_edge_paths(config: EdgeConfig, path: Path) -> EdgeConfig:
    """`agent.state_dir` 与 `logging.dir` 按 edge.yaml 所在目录展开。"""
    base = _config_base_dir(path)
    state_dir, log_dir = _platform_edge_paths(
        config.agent.state_dir,
        config.logging.dir,
        platform=sys.platform,
        local_app_data=os.environ.get("LOCALAPPDATA"),
    )
    agent = config.agent.model_copy(update={"state_dir": _expand_against(base, state_dir)})
    logging = config.logging.model_copy(update={"dir": _expand_against(base, log_dir)})
    return config.model_copy(update={"agent": agent, "logging": logging})
