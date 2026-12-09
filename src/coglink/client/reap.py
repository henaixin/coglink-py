"""清理历史遗留的 PyInstaller onefile 解包目录。"""

from __future__ import annotations

import contextlib
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

_MIN_AGE_S = 600.0
_OWNER_MARKER = "coglink"
#: 每个 client 进程在自己解包根上持有的锁文件名。存在且能被加锁 = 无人持有。
_LOCK_NAME = "coglink-client.lock"
#: 清理开始前写入候选目录的标记。存在即“已被认领”，用于崩溃后续删。
_REAP_MARKER = ".coglink-reaping"


def _lock_bundle(fd: int) -> None:
    """从文件开头非阻塞获取独占锁，失败时抛出 OSError。"""
    os.lseek(fd, 0, os.SEEK_SET)
    if sys.platform == "win32":
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def claim_bundle() -> int | None:
    """在当前进程的解包根上取独占锁，返回 fd；非 frozen 或失败返回 None。

    调用方持有 fd 至进程退出，由内核关闭 fd 并释放锁。
    """
    root = getattr(sys, "_MEIPASS", None)
    if not getattr(sys, "frozen", False) or not root:
        return None
    try:
        bundle = Path(root).resolve()
        if Path(tempfile.gettempdir()).resolve() not in bundle.parents:
            return None
        lock = bundle / _LOCK_NAME
        created = False
        try:
            fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
        except FileExistsError:
            fd = os.open(lock, os.O_RDWR)
    except OSError:
        return None
    try:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
    except OSError:
        os.close(fd)
        if created:
            with contextlib.suppress(OSError):
                os.unlink(lock)
        return None
    try:
        _lock_bundle(fd)
    except OSError:
        os.close(fd)
        # 锁文件是我们自己建的却没能锁上：留着它，后续 reaper 会把它当"无人使用"的
        # 陈旧目录处理，把仍在运行的解包目录删掉。
        if created:
            with contextlib.suppress(OSError):
                os.unlink(lock)
        return None
    return fd


def reap_stale_bundles() -> int:
    """在 Windows 上清理本产品的旧解包目录，返回删除个数。

    每个 client 进程持有解包根内的独占锁，抢不到锁表示仍有活进程。
    抢到锁后写入清理标记，关闭 fd 再就地删除；已有标记用于崩溃后续删。
    未标记且缺少锁文件的目录保留。
    """
    if sys.platform != "win32":
        # 仅在 Windows 上执行启动清理，其它平台交给系统处理临时目录。
        return 0

    own = getattr(sys, "_MEIPASS", None)
    own_name = Path(own).name if own else None
    temp = Path(tempfile.gettempdir())
    cutoff = time.time() - _MIN_AGE_S
    removed = 0

    try:
        entries = list(temp.glob("_MEI*"))
    except OSError:
        return 0

    for entry in entries:
        try:
            if not entry.is_dir() or entry.name == own_name:
                continue
            if (entry / _REAP_MARKER).is_file():
                shutil.rmtree(entry, ignore_errors=True)
                if not entry.exists():
                    removed += 1
                else:
                    _rewrite_marker(entry)
                continue
            if not (entry / _OWNER_MARKER).is_dir():
                continue
            if entry.stat().st_mtime > cutoff:
                continue
            fd = os.open(entry / _LOCK_NAME, os.O_RDWR)
        except OSError:
            continue
        try:
            _lock_bundle(fd)
            (entry / _REAP_MARKER).write_text(str(os.getpid()), encoding="ascii")
        except OSError:
            continue
        finally:
            os.close(fd)
        shutil.rmtree(entry, ignore_errors=True)
        if not entry.exists():
            removed += 1
        else:
            _rewrite_marker(entry)
    return removed


def _rewrite_marker(entry: Path) -> None:
    """删到一半时补写标记。

    ``rmtree`` 不保证删除顺序，可能先把标记文件删掉再失败。标记一旦丢失，
    剩余残骸既没有 ``coglink/`` 也可能没有锁文件，之后再也匹配不上任何判据。
    """
    with contextlib.suppress(OSError):
        (entry / _REAP_MARKER).write_text(str(os.getpid()), encoding="ascii")
