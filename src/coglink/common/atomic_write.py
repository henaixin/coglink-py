"""原子写小文件：同目录临时文件、fsync、`os.replace`。

凭据与生成配置一旦被截断，现场往往无法自行恢复；这里统一把“写文件”做成
要么保留旧内容、要么看到完整新内容，不暴露半个文件。
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path

__all__ = ["atomic_write_bytes", "atomic_write_text"]


def _preserve_owner(descriptor: int, existing: os.stat_result) -> None:
    """尽力保留属主/属组；跨用户且无权限时由调用方看到替换后的属主变化。"""

    with contextlib.suppress(AttributeError, OSError):
        os.fchown(descriptor, existing.st_uid, existing.st_gid)


def _fsync_directory(path: Path) -> None:
    """目录项也要落盘；Windows 不支持打开目录，忽略即可。"""

    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def atomic_write_text(path: Path, text: str, *, mode: int) -> None:
    """原子写入 UTF-8 文本，并强制目标权限为 `mode`。"""

    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def atomic_write_bytes(path: Path, content: bytes, *, mode: int) -> None:
    """原子写入字节，并强制目标权限为 `mode`。"""

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        existing: os.stat_result | None = path.stat()
    except FileNotFoundError:
        existing = None

    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=".coglink-write-")
    temporary = Path(name)
    try:
        if existing is not None:
            _preserve_owner(descriptor, existing)
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = -1
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(mode)
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)
