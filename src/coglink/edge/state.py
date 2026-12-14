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

import contextlib
import errno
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

from coglink.common.credentials import Secret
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


class StateError(Exception):
    """本地身份文件缺失、不可读或结构不对。启动期错误，不套统一错误对象。"""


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


def read_device(state_dir: Path, *, filename: str = DEVICE_FILENAME) -> DeviceIdentity:
    """读并校验 `device.json`；任何结构问题都抛 `StateError`（带可读原因）。"""
    payload = _read_object(state_dir / filename, label=filename)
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
    _write_private(
        path,
        {
            "device_id": device_id,
            "device_code": device_code,
            "device_secret": device_secret.reveal(),
            "local_password": local_password.reveal(),
            "center_url": center_url,
            "enrolled_at": enrolled_at,
        },
    )
    return path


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
    _write_private(
        state_dir / RUNTIME_FILENAME,
        {
            "connection": connection,
            "last_error": last_error,
            "updated_at": utc_now_rfc3339(),
        },
    )


# ------------------------------------------------------------------ 内部


def _read_object(path: Path, *, label: str) -> dict[str, object]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise StateError(f"{path} 不存在") from exc
    except UnicodeDecodeError as exc:
        raise StateError(f"{label} 不是合法 UTF-8") from exc
    except OSError as exc:
        raise StateError(f"{label} 不可读：{exc}") from exc
    try:
        parsed: object = json.loads(text)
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


def _write_private(path: Path, payload: dict[str, object]) -> None:
    state_dir = path.parent
    state_dir.mkdir(parents=True, exist_ok=True, mode=STATE_DIR_MODE)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, STATE_FILE_MODE)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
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
