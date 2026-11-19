"""凭据存储与 secret 哈希校验（`11` §2.1、§一「密钥」；`05` §3.1）。

两条不可让步的规则：

1. **不存明文**：center 侧只存 `secret_hash`（`11` §一）；客户端把 token 放系统钥匙串或
   0600 文件，`inline` 只在临时排障时用。
2. **恒定时间比较**：`verify_secret` 走 argon2 的校验路径，错误一律返回 `False`，
   不区分「哈希不存在」与「密码不对」，避免把校验函数变成身份枚举工具。

`keyring` 条目名在 `11` §2.1 里是一个整体（`coglink/client-token`），而 `keyring` 库需要
`(service, user)` 两段，故按第一个 `/` 切分；没有 `/` 时整串当 service。这条映射文档未定义，
属 09 §九.2 的最简实现。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import stat
import warnings
from abc import ABC, abstractmethod
from pathlib import Path

import keyring
import keyring.errors
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from argon2.low_level import Type

from coglink.common.config import ClientCredentials

__all__ = [
    "CredentialError",
    "FileTokenStore",
    "InlineTokenStore",
    "KeyringTokenStore",
    "MemoryTokenStore",
    "PasswordPolicyError",
    "Secret",
    "TokenStore",
    "fingerprint_secret",
    "generate_secret",
    "hash_secret",
    "load_client_token",
    "open_token_store",
    "validate_admin_password",
    "verify_secret",
]

#: `11` §2.1：`file` 模式的固定文件名。
TOKEN_FILENAME = "client.token"
#: 凭据文件必须是 0600（`11` §2.1）。
TOKEN_FILE_MODE = 0o600
#: `05` §3.1.1：`device_secret` 是 32 字节随机数。
SECRET_BYTES = 32
#: `11` §2.1 的条目名没有 user 段时的兜底。
_DEFAULT_KEYRING_USER = "client-token"
#: 管理员口令最小长度（复用同一处规则，避免 CLI/API 各自造校验）。
MIN_ADMIN_PASSWORD_LENGTH = 8


class CredentialError(Exception):
    """凭据缺失、不可读或存储不可用。启动期错误，不套 `03` 的统一错误对象。"""

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(f"{message}；{hint}" if hint else message)
        self.message = message
        self.hint = hint


class PasswordPolicyError(ValueError):
    """管理员口令不满足强度规则。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def validate_admin_password(password: str) -> None:
    """校验管理员口令强度；不满足时抛出 `PasswordPolicyError`。"""
    if len(password) < MIN_ADMIN_PASSWORD_LENGTH:
        raise PasswordPolicyError(f"密码长度至少 {MIN_ADMIN_PASSWORD_LENGTH} 位")


class Secret:
    """明文 secret 的包装。

    `repr` / `str` / `format` 一律打码——日志、异常链、调试器里都不会漏出明文，
    要取明文必须显式调 `reveal()`，便于全局搜出所有使用点。
    """

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not value:
            raise ValueError("secret 不能为空")
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(***)"

    def __str__(self) -> str:
        return "***"

    def __format__(self, format_spec: str) -> str:
        return format("***", format_spec)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Secret):
            return NotImplemented
        # 用 bytes 比较，避免 compare_digest 对非 ASCII str 抛 TypeError。
        return hmac.compare_digest(self._value.encode(), other._value.encode())

    # 定了 __eq__ 就必须显式关掉哈希：Secret 不该被当作 dict key 或放进 set。
    __hash__ = None  # type: ignore[assignment]


def generate_secret(nbytes: int = SECRET_BYTES) -> Secret:
    """生成 `device_secret`（32 字节随机数的 base64url，无填充）。"""
    return Secret(secrets.token_urlsafe(nbytes))


# argon2id 参数显式写死：默认值随库版本变化时，老哈希仍能被校验（参数存在哈希串里），
# 但新哈希的强度不应随依赖升级而漂移。
_HASHER = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=4,
    hash_len=32,
    salt_len=16,
    type=Type.ID,
)


def hash_secret(secret: Secret | str) -> str:
    """把 secret 编成 argon2id 哈希串，用于 `principal.secret_hash`。"""
    return _HASHER.hash(secret.reveal() if isinstance(secret, Secret) else secret)


def fingerprint_secret(secret: Secret | str) -> str:
    """把「要按值查找」的高熵令牌编成可检索的指纹（SHA-256 hex）。

    与 `hash_secret` 的分工是**由查询方式决定的**：

    - `principal.secret_hash`（`11` §3.2）先按 `(role, entity_id)` 定位到行、再校验，所以可以用
      带盐的 argon2id——盐让同一个密码每次哈希都不同，不可检索正是我们要的。
    - `edge_enroll_token.token_hash` 相反：请求只带令牌明文，必须**先按哈希查到批次行**。
      带盐哈希在这条路径上根本定位不到行，所以这里用无盐 SHA-256。

    无盐不构成暴力破解风险：令牌是 32 字节随机数（`05` §3.1 的内置 `edge_token`），
    不是人选的口令，也没有可枚举的口令空间。落库值仍是哈希，明文不落库（S20）。
    """
    raw = secret.reveal() if isinstance(secret, Secret) else secret
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def verify_secret(stored_hash: str, candidate: Secret | str) -> bool:
    """恒定时间校验；任何异常都归为 `False`（不区分「没这条记录」与「密码不对」）。"""
    value = candidate.reveal() if isinstance(candidate, Secret) else candidate
    if not value:
        return False
    if len(stored_hash) == 64:
        try:
            int(stored_hash, 16)
        except ValueError:
            pass
        else:
            return hmac.compare_digest(stored_hash, fingerprint_secret(value))
    try:
        return _HASHER.verify(stored_hash, value)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


class TokenStore(ABC):
    """`client_token` 的存放位置抽象（`11` §2.1 的三选一）。"""

    #: 与配置里的 `token_store` 取值一致。
    name: str

    @abstractmethod
    def load(self, ref: str) -> Secret | None:
        """取 token；不存在返回 `None`，存储不可用抛 `CredentialError`。"""

    @abstractmethod
    def save(self, ref: str, secret: Secret) -> None:
        """写入 token（`coglink-client init` 用）。"""

    @abstractmethod
    def delete(self, ref: str) -> None:
        """删除 token；不存在视为成功。"""


class FileTokenStore(TokenStore):
    """`file` 模式：配置文件同目录的 `client.token`，权限 0600。"""

    name = "file"

    def __init__(self, config_dir: Path) -> None:
        self._path = Path(config_dir) / TOKEN_FILENAME

    def __repr__(self) -> str:
        return f"FileTokenStore({self._path})"

    def load(self, ref: str) -> Secret | None:
        if not self._path.exists():
            return None
        mode = stat.S_IMODE(self._path.stat().st_mode)
        if mode != TOKEN_FILE_MODE:
            raise CredentialError(
                f"{self._path} 的权限是 {mode:04o}，必须是 0600",
                hint=f"执行 chmod 600 {self._path}",
            )
        value = self._path.read_text(encoding="utf-8").strip()
        if not value:
            raise CredentialError(f"{self._path} 为空", hint="重新执行 coglink-client init")
        return Secret(value)

    def save(self, ref: str, secret: Secret) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, TOKEN_FILE_MODE)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(secret.reveal())
        # umask 可能削掉位，落盘后再确权一次。
        self._path.chmod(TOKEN_FILE_MODE)

    def delete(self, ref: str) -> None:
        self._path.unlink(missing_ok=True)


class InlineTokenStore(TokenStore):
    """`inline` 模式：token 直接写在配置文件里，只建议临时排障（`11` §2.1）。"""

    name = "inline"

    def __init__(self, token: Secret | None) -> None:
        self._token = token

    def __repr__(self) -> str:
        return "InlineTokenStore(<inline>)"

    def load(self, ref: str) -> Secret | None:
        return self._token

    def save(self, ref: str, secret: Secret) -> None:
        raise CredentialError(
            "token_store=inline 不支持运行期写入",
            hint="改用 keyring 或 file 模式，或直接编辑 client.yaml",
        )

    def delete(self, ref: str) -> None:
        raise CredentialError(
            "token_store=inline 不支持运行期删除",
            hint="直接编辑 client.yaml 去掉 credentials.token",
        )


def _split_entry(ref: str) -> tuple[str, str]:
    name = ref[len("keyring:") :] if ref.startswith("keyring:") else ref
    service, _, user = name.partition("/")
    return (service, user or _DEFAULT_KEYRING_USER)


class KeyringTokenStore(TokenStore):
    """`keyring` 模式：条目名取自 `client_token_ref`。"""

    name = "keyring"

    def __repr__(self) -> str:
        return "KeyringTokenStore()"

    def load(self, ref: str) -> Secret | None:
        service, user = _split_entry(ref)
        try:
            value = keyring.get_password(service, user)
        except keyring.errors.KeyringError as exc:
            raise CredentialError(
                "无法读取系统钥匙串",
                hint=f"检查钥匙串后端是否可用，或改用 token_store=file（{exc}）",
            ) from exc
        return Secret(value) if value else None

    def save(self, ref: str, secret: Secret) -> None:
        service, user = _split_entry(ref)
        try:
            keyring.set_password(service, user, secret.reveal())
        except keyring.errors.KeyringError as exc:
            raise CredentialError("无法写入系统钥匙串", hint=str(exc)) from exc

    def delete(self, ref: str) -> None:
        service, user = _split_entry(ref)
        try:
            keyring.delete_password(service, user)
        except keyring.errors.PasswordDeleteError:
            return  # 条目本来就不存在，删除是幂等操作
        except keyring.errors.KeyringError as exc:
            raise CredentialError("无法删除钥匙串条目", hint=str(exc)) from exc


class MemoryTokenStore(TokenStore):
    """钥匙串不可用时的进程内回退：能启动，但进程退出即失效。"""

    name = "memory"

    def __init__(self) -> None:
        self._items: dict[str, Secret] = {}

    def __repr__(self) -> str:
        return "MemoryTokenStore()"

    def load(self, ref: str) -> Secret | None:
        return self._items.get(ref)

    def save(self, ref: str, secret: Secret) -> None:
        self._items[ref] = secret

    def delete(self, ref: str) -> None:
        self._items.pop(ref, None)


def _keyring_usable() -> tuple[bool, str]:
    try:
        backend = keyring.get_keyring()
    except Exception as exc:  # noqa: BLE001 - 后端初始化失败的方式取决于平台与插件
        return False, f"钥匙串后端初始化失败：{exc}"
    if isinstance(backend, keyring.backends.fail.Keyring):
        return False, "系统没有可用的钥匙串后端"
    return True, ""


def open_token_store(credentials: ClientCredentials, *, config_dir: Path) -> TokenStore:
    """按 `token_store` 选实现；`keyring` 不可用时降级为内存并告警。"""
    if credentials.token_store == "file":
        return FileTokenStore(config_dir)

    if credentials.token_store == "inline":
        raw = credentials.token
        warnings.warn(
            "token_store=inline：明文 token 写在配置文件里，仅建议临时排障",
            UserWarning,
            stacklevel=2,
        )
        return InlineTokenStore(Secret(raw.get_secret_value()) if raw is not None else None)

    usable, reason = _keyring_usable()
    if usable:
        return KeyringTokenStore()
    warnings.warn(
        f"{reason}，client_token 退回进程内存储（重启后需要重新提供）",
        UserWarning,
        stacklevel=2,
    )
    return MemoryTokenStore()


def _missing_hint(credentials: ClientCredentials, config_dir: Path) -> str:
    if credentials.token_store == "file":
        return (
            f"把 token 写入 {Path(config_dir) / TOKEN_FILENAME}（权限 0600），"
            "或执行 coglink-client init --token-file"
        )
    if credentials.token_store == "inline":
        return "在 client.yaml 的 credentials.token 填入 token（文件须 0600）"
    return (
        f"检查 client_token_ref={credentials.client_token_ref!r} 指向的钥匙串条目，"
        "或执行 coglink-client init --token-file"
    )


def load_client_token(credentials: ClientCredentials, *, config_dir: Path) -> Secret:
    """取控制端的唯一凭据 `client_token`（`11` §2.1）。"""
    store = open_token_store(credentials, config_dir=config_dir)
    secret = store.load(credentials.client_token_ref or "")
    if secret is None:
        raise CredentialError(
            f"没有找到 client_token（token_store={credentials.token_store}）",
            hint=_missing_hint(credentials, config_dir),
        )
    return secret
