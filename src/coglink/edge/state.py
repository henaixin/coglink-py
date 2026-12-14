"""edge 的本地身份文件与运行状态（`12` §4.5.1）。

三个文件都落在 `<state_dir>`：

| 文件 | 内容 | 权限 |
|---|---|---|
| `install_id` | 本机 UUIDv4，`enroll` 的幂等键 | 0600 |
| `device.json` | 身份与本地密码（`device_secret` / `local_password` 均 0600） | 0600 |
| `runtime.json` | `{connection, last_error, updated_at}`，供 `status` 读 | 0600 |

**`device_secret` 与 `local_password` 仅写入身份文件及其显式替换时的私有备份**。
本模块的 `DeviceIdentity` 把它们都包成 `Secret`（`repr` 打码），写文件走
`tmp` → `rename`，不进日志、不进回执、不出现在 `status` / `doctor` 的任何字段里。
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import errno
import hashlib
import hmac
import json
import os
import secrets
import stat
import sys
import tempfile
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from coglink.common.credentials import Secret
from coglink.common.log import get_logger
from coglink.common.time import utc_now_rfc3339

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

__all__ = [
    "DEVICE_FILENAME",
    "INSTALL_ID_FILENAME",
    "RUNTIME_FILENAME",
    "PENDING_DEVICE_FILENAME",
    "STATE_FILE_MODE",
    "DeviceIdentity",
    "RuntimeState",
    "StateError",
    "backup_device",
    "file_mode",
    "generate_local_password",
    "load_or_create_install_id",
    "mask_device_code",
    "read_device",
    "read_runtime",
    "write_device",
    "write_runtime",
]

DEVICE_FILENAME = "device.json"
INSTALL_ID_FILENAME = "install_id"
RUNTIME_FILENAME = "runtime.json"
PENDING_DEVICE_FILENAME = "device.json.pending"
#: `12` §4.5.1：身份文件与 install_id 都必须是 0600。
STATE_FILE_MODE = 0o600
#: state_dir 本身收窄到 0700（新建时生效；既有目录不改权）。
STATE_DIR_MODE = 0o700
DEVICE_FILE_MAGIC: Final = b"COGLINK-DEV1:"
_KCV_SIZE: Final = 8
_NONCE_SIZE: Final = 12
_TAG_SIZE: Final = 16
_device_key: bytes | None = None
logger = get_logger(__name__)


class StateError(Exception):
    """本地身份文件缺失、不可读或结构不对。启动期错误，不套统一错误对象。"""


class DeviceFileDamaged(StateError):
    """设备文件的加密格式或认证标签无效。"""


class DeviceKeyMismatch(StateError):
    """设备文件的密钥校验值与当前内嵌令牌不符。"""


def derive_device_key(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


def set_device_key(key: bytes | None) -> None:
    global _device_key
    _device_key = key


class EnrollmentInProgress(StateError):
    """另一进程正在初始化身份。"""


@contextlib.contextmanager
def lock_enrollment(state_dir: Path) -> Iterator[None]:
    """同一状态目录只有一个登记者；进程退出时操作系统释放锁。"""
    state_dir.mkdir(parents=True, exist_ok=True, mode=STATE_DIR_MODE)
    # 保留锁文件，避免删除后另一个进程锁上不同的 inode。
    with _lock_enrollment_file(state_dir / ".enroll.lock", create=True):
        yield


def _initialization_lock_path(state_dir: Path) -> Path:
    return state_dir.parent / f".{state_dir.name}.init.lock"


@contextlib.contextmanager
def lock_initialization(state_dir: Path) -> Iterator[None]:
    """在创建状态目录前锁定同级文件，并保留锁文件供后续进程使用。"""
    state_dir.parent.mkdir(parents=True, exist_ok=True)
    with _lock_enrollment_file(_initialization_lock_path(state_dir), create=True):
        yield


def initialization_in_progress(state_dir: Path) -> bool:
    """探测已有的初始化锁，不创建目录或文件。"""
    try:
        with _lock_enrollment_file(_initialization_lock_path(state_dir), create=False):
            return False
    except EnrollmentInProgress:
        return True
    except OSError:
        return False


@contextlib.contextmanager
def _lock_enrollment_file(path: Path, *, create: bool) -> Iterator[None]:
    flags = os.O_RDWR | os.O_CREAT if create else os.O_RDWR
    fd = os.open(path, flags, STATE_FILE_MODE)
    try:
        try:
            if sys.platform == "win32":
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise EnrollmentInProgress(
                    "该状态目录已有登记操作，请等待其完成后查看 status"
                ) from exc
            raise
        yield
    finally:
        os.close(fd)


@dataclass(frozen=True, slots=True)
class DeviceIdentity:
    """`device.json` 的内容。两个凭据都用 `Secret` 承载，避免被顺手 `print` 出去。

    `local_password` 可为 `None`：旧版 `device.json` 没有这个字段，读取时保持兼容，
    连接校验也随之退化为「接受任意密码」。
    """

    device_id: str
    device_code: str
    device_secret: Secret
    center_url: str | None
    enrolled_at: str | None
    local_password: Secret | None = None


@dataclass(frozen=True, slots=True)
class RuntimeState:
    """`runtime.json` 的内容：`status` 的「连接状态 / 最近一次错误」。"""

    connection: str
    last_error: str | None
    updated_at: str | None


def mask_device_code(code: str) -> str:
    """`12` §4.5.1：只露前 4 位，形如 `7K2M-****-****`。"""
    head = code.split("-", 1)[0][:4]
    return f"{head}-****-****" if head else "****-****-****"


def generate_local_password() -> Secret:
    """生成设备本地密码：6 位十进制数字，允许前导零。

    用 `secrets` 而不是 `random`：这是连接鉴权凭据，不能被可预测的种子决定。
    """
    return Secret(f"{secrets.randbelow(1_000_000):06d}")


def file_mode(path: Path) -> int | None:
    """文件权限位；不存在返回 `None`（不抛，调用方要区分「没有」与「权限不对」）。"""
    try:
        return stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return None


def read_device(
    state_dir: Path, *, filename: str = DEVICE_FILENAME, migrate: bool = False
) -> DeviceIdentity:
    """读并校验身份。指定 migrate 时，调用方必须已持有登记锁。"""
    path = state_dir / filename
    raw = _read_bytes(path, label=filename)
    if raw.startswith(DEVICE_FILE_MAGIC):
        return _device_identity(_parse_object(_decrypt_device(raw, label=filename), label=filename))
    device = _device_identity(_parse_object(raw, label=filename))
    key = _device_key
    if migrate and key is not None:
        _migrate_plaintext_device(path, raw, key)
    return device


def _device_identity(payload: dict[str, object]) -> DeviceIdentity:
    return DeviceIdentity(
        device_id=_required_text(payload, "device_id"),
        # `device_code` 只用于展示（掩码后进 status/回执），缺失不影响注册；
        # 老夹具只写 device_id + device_secret，仍应能连上。
        device_code=_optional_text(payload, "device_code") or "",
        device_secret=Secret(_required_text(payload, "device_secret")),
        center_url=_optional_text(payload, "center_url"),
        enrolled_at=_optional_text(payload, "enrolled_at"),
        local_password=_optional_secret(payload, "local_password"),
    )


def write_device(
    state_dir: Path,
    *,
    device_id: str,
    device_code: str,
    device_secret: Secret,
    local_password: Secret,
    center_url: str,
    enrolled_at: str,
    filename: str = DEVICE_FILENAME,
) -> Path:
    """原子写 `device.json`（0600）。两个凭据都只在这里落盘一次。"""
    path = state_dir / filename
    raw = _serialize_object(
        {
            "device_id": device_id,
            "device_code": device_code,
            "device_secret": device_secret.reveal(),
            "local_password": local_password.reveal(),
            "center_url": center_url,
            "enrolled_at": enrolled_at,
        }
    )
    key = _device_key
    if key is None:
        logger.warning("缺少内嵌注册令牌，设备身份以明文保存", event="device_file_plaintext")
    else:
        raw = _encrypt_device(raw, key)
    _write_private(path, raw)
    return path


def migrate_device_file(state_dir: Path) -> bool:
    """仅迁移通过身份校验的旧明文，保留原始字段，和登记替换使用同一把锁。"""
    key = _device_key
    path = state_dir / DEVICE_FILENAME
    if _plaintext_device(path) is None:
        return False
    if key is None:
        logger.warning("缺少内嵌注册令牌，继续使用明文设备身份", event="device_file_plaintext")
        return False
    try:
        with lock_enrollment(state_dir):
            raw = _plaintext_device(path)
            if raw is None:
                return False
            _migrate_plaintext_device(path, raw, key)
    except EnrollmentInProgress:
        raise StateError("device.json 加密迁移失败：另一进程正在登记或迁移，请稍后重试。") from None
    except OSError:
        raise StateError("device.json 加密迁移失败：请检查状态目录的写权限后重试。") from None
    return True


def _migrate_plaintext_device(path: Path, raw: bytes, key: bytes) -> None:
    _write_private(path, _encrypt_device(raw, key))
    logger.info("旧设备身份文件已加密", event="device_file_encrypted", state_file=path.name)


def _plaintext_device(path: Path) -> bytes | None:
    try:
        raw = _read_bytes(path, label=path.name)
        if raw.startswith(DEVICE_FILE_MAGIC):
            return None
        _device_identity(_parse_object(raw, label=path.name))
    except StateError:
        return None
    return raw


def backup_device(state_dir: Path) -> None:
    """将旧身份以私有权限备份，完成后再替换已有备份。"""
    path = state_dir / DEVICE_FILENAME
    if not stat.S_ISREG(path.lstat().st_mode):
        raise StateError("device.json 必须为普通文件才能替换")
    contents = path.read_bytes()
    descriptor, name = tempfile.mkstemp(prefix=".device.json.bak-", dir=state_dir)
    backup = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(contents)
            handle.flush()
            os.fsync(handle.fileno())
        backup.replace(path.with_suffix(".json.bak"))
    finally:
        backup.unlink(missing_ok=True)


def load_or_create_install_id(state_dir: Path) -> str:
    """读 `<state_dir>/install_id`；没有就生成 UUIDv4 并原子落盘（0600）。"""
    path = state_dir / INSTALL_ID_FILENAME
    if path.is_file():
        value = path.read_text(encoding="utf-8").strip()
        if not value:
            raise StateError(f"{path} 为空：先重命名为 .bak 备份，再重新 enroll")
        return value
    value = str(uuid.uuid4())
    state_dir.mkdir(parents=True, exist_ok=True, mode=STATE_DIR_MODE)
    _write_text_private(path, value)
    return value


def read_runtime(state_dir: Path) -> RuntimeState | None:
    """读 `runtime.json`；不存在返回 `None`（从未运行过）。"""
    path = state_dir / RUNTIME_FILENAME
    if not path.is_file():
        return None
    payload = _read_object(path, label=RUNTIME_FILENAME)
    return RuntimeState(
        connection=_optional_text(payload, "connection") or "unknown",
        last_error=_optional_text(payload, "last_error"),
        updated_at=_optional_text(payload, "updated_at"),
    )


def write_runtime(state_dir: Path, *, connection: str, last_error: str | None) -> None:
    """写运行状态；只含连接结论与错误文案，永远不含凭据。"""
    raw = _serialize_object(
        {
            "connection": connection,
            "last_error": last_error,
            "updated_at": utc_now_rfc3339(),
        }
    )
    _write_private(state_dir / RUNTIME_FILENAME, raw)


# ------------------------------------------------------------------ 内部


def _read_object(path: Path, *, label: str) -> dict[str, object]:
    return _parse_object(_read_bytes(path, label=label), label=label)


def _read_bytes(path: Path, *, label: str) -> bytes:
    try:
        return path.read_bytes()
    except FileNotFoundError as exc:
        raise StateError(f"{path} 不存在") from exc
    except OSError as exc:
        raise StateError(f"{label} 不可读：{exc}") from exc


def _parse_object(raw: bytes, *, label: str) -> dict[str, object]:
    try:
        parsed: object = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise StateError(f"{label} 不是合法 UTF-8") from exc
    except ValueError as exc:
        raise StateError(f"{label} 不是合法 JSON：{exc}") from exc
    if not isinstance(parsed, dict):
        raise StateError(f"{label} 必须是 JSON 对象")
    return {str(key): value for key, value in parsed.items()}


def _required_text(payload: dict[str, object], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        raise StateError(f"device.json 缺少有效字段 {key}")
    return value


def _optional_text(payload: dict[str, object], key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) and value else None


def _optional_secret(payload: dict[str, object], key: str) -> Secret | None:
    value = _optional_text(payload, key)
    return Secret(value) if value is not None else None


def _serialize_object(payload: dict[str, object]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")


def _key_check_value(key: bytes) -> bytes:
    return hashlib.sha256(b"coglink.device.kcv" + key).digest()[:_KCV_SIZE]


def _encrypt_device(raw: bytes, key: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    kcv = _key_check_value(key)
    nonce = secrets.token_bytes(_NONCE_SIZE)
    ciphertext = AESGCM(key).encrypt(nonce, raw, DEVICE_FILE_MAGIC + kcv)
    return DEVICE_FILE_MAGIC + base64.urlsafe_b64encode(kcv + nonce + ciphertext)


def _decrypt_device(raw: bytes, *, label: str) -> bytes:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    damage_message = f"{label} 设备文件损坏，无法解密。"
    encoded = raw[len(DEVICE_FILE_MAGIC) :]
    try:
        blob = base64.b64decode(encoded, altchars=b"-_", validate=True)
    except binascii.Error:
        raise DeviceFileDamaged(damage_message) from None
    nonce_end = _KCV_SIZE + _NONCE_SIZE
    if len(blob) <= nonce_end + _TAG_SIZE or base64.urlsafe_b64encode(blob) != encoded:
        raise DeviceFileDamaged(damage_message)
    key = _device_key
    if key is None:
        raise DeviceKeyMismatch(f"{label} 无法解密：缺少原内嵌注册令牌，请使用原交付包。")
    expected_kcv = _key_check_value(key)
    kcv_matches = hmac.compare_digest(blob[:_KCV_SIZE], expected_kcv)
    nonce = blob[_KCV_SIZE:nonce_end]
    try:
        plaintext = AESGCM(key).decrypt(nonce, blob[nonce_end:], DEVICE_FILE_MAGIC + expected_kcv)
    except InvalidTag:
        if not kcv_matches:
            raise DeviceKeyMismatch(
                f"{label} 无法解密：设备文件可能已损坏，或内嵌注册令牌可能已变更。"
                "请先备份状态目录，再核对原交付包及其内嵌注册令牌。"
            ) from None
        raise DeviceFileDamaged(damage_message) from None
    if not kcv_matches:
        raise DeviceFileDamaged(damage_message)
    return plaintext


def _write_private(path: Path, raw: bytes) -> None:
    state_dir = path.parent
    state_dir.mkdir(parents=True, exist_ok=True, mode=STATE_DIR_MODE)
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=state_dir)
    tmp = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        # 在发布前完成权限设置；发布后一条可失败的写操作也没有。
        tmp.chmod(STATE_FILE_MODE)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


def _write_text_private(path: Path, value: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, STATE_FILE_MODE)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(value)
    path.chmod(STATE_FILE_MODE)
