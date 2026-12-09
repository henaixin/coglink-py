from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from coglink.client import reap
from coglink.client.reap import _LOCK_NAME, _REAP_MARKER, claim_bundle, reap_stale_bundles

if sys.platform != "win32":
    import fcntl

_REAL_PLATFORM = sys.platform


@pytest.fixture(autouse=True)
def _windows_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    if _REAL_PLATFORM != "win32":
        # 在 Linux 上保留 Windows 清理入口，并用真实 flock 验证独立 fd 的锁竞争。
        def locking(fd: int, mode: int, length: int) -> None:
            assert mode == 1
            assert length == 1
            assert os.lseek(fd, 0, os.SEEK_CUR) == 0
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        monkeypatch.setattr(
            reap, "msvcrt", SimpleNamespace(locking=locking, LK_NBLCK=1), raising=False
        )
    monkeypatch.setattr(sys, "platform", "win32")


def _old(path: Path) -> None:
    old = time.time() - 7200
    os.utime(path, (old, old))


def test_reap_resumes_marked_bundle(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "_MEIabc"
    root.mkdir()
    (root / _REAP_MARKER).write_text("123", encoding="ascii")
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    assert reap_stale_bundles() == 1
    assert not root.exists()


def test_reap_skips_unowned_bundle(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "_MEIfake"
    root.mkdir()
    (root / _LOCK_NAME).write_bytes(b"\0")
    _old(root)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    assert reap_stale_bundles() == 0
    assert root.exists()


def test_reap_skips_new_bundle(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "_MEInew"
    (root / "coglink").mkdir(parents=True)
    (root / _LOCK_NAME).write_bytes(b"\0")
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    assert reap_stale_bundles() == 0
    assert root.exists()


def test_reap_skips_current_bundle(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "_MEIself"
    (root / "coglink").mkdir(parents=True)
    (root / _LOCK_NAME).write_bytes(b"\0")
    (root / _REAP_MARKER).write_text("123", encoding="ascii")
    _old(root)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(sys, "_MEIPASS", str(root), raising=False)
    assert reap_stale_bundles() == 0
    assert root.exists()


def test_reap_skips_non_mei_bundle(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "other-dir"
    (root / "coglink").mkdir(parents=True)
    (root / _LOCK_NAME).write_bytes(b"\0")
    _old(root)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    assert reap_stale_bundles() == 0
    assert root.exists()


def test_reap_skips_non_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "_MEIposix"
    (root / "coglink").mkdir(parents=True)
    (root / _LOCK_NAME).write_bytes(b"\0")
    _old(root)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(sys, "platform", "linux")
    assert reap_stale_bundles() == 0
    assert root.exists()


def test_reap_resumes_incomplete_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "_MEIbusy"
    (root / "coglink").mkdir(parents=True)
    (root / _LOCK_NAME).write_bytes(b"\0")
    _old(root)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))

    def leave_directory(path: Path, *, ignore_errors: bool) -> None:
        assert path == root
        assert ignore_errors
        assert (root / _REAP_MARKER).read_text(encoding="ascii") == str(os.getpid())

    with monkeypatch.context() as patch:
        patch.setattr(reap.shutil, "rmtree", leave_directory)
        assert reap_stale_bundles() == 0
    assert root.exists()
    assert (root / _REAP_MARKER).is_file()
    assert reap_stale_bundles() == 1
    assert not root.exists()


def test_reap_rewrites_marker_when_removal_ate_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """删到一半时标记可能先被删掉，必须补写，否则残骸再也匹配不上任何判据。"""
    root = tmp_path / "_MEIpartial"
    (root / "coglink").mkdir(parents=True)
    (root / _LOCK_NAME).write_bytes(b"\0")
    _old(root)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))

    def drop_marker_then_fail(path: Path, *, ignore_errors: bool) -> None:
        assert path == root
        (root / _REAP_MARKER).unlink()

    with monkeypatch.context() as patch:
        patch.setattr(reap.shutil, "rmtree", drop_marker_then_fail)
        assert reap_stale_bundles() == 0
    assert (root / _REAP_MARKER).is_file()
    assert reap_stale_bundles() == 1
    assert not root.exists()


def test_reap_skips_locked_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "_MEIlocked"
    (root / "coglink").mkdir(parents=True)
    lock = root / _LOCK_NAME
    lock.write_bytes(b"\0")
    _old(root)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    fd = os.open(lock, os.O_RDWR)
    try:
        if _REAL_PLATFORM == "win32":
            reap._lock_bundle(fd)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert reap_stale_bundles() == 0
        assert root.exists()
        assert not (root / _REAP_MARKER).exists()
    finally:
        os.close(fd)
    # 同一候选在持有者关闭 fd 后可删除，证明前面的跳过确实由独占锁导致。
    assert reap_stale_bundles() == 1
    assert not root.exists()


def test_reap_removes_unlocked_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "_MEIunlocked"
    (root / "coglink").mkdir(parents=True)
    (root / _LOCK_NAME).write_bytes(b"\0")
    _old(root)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    assert reap_stale_bundles() == 1
    assert not root.exists()


def test_reap_skips_missing_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "_MEIlegacy"
    (root / "coglink").mkdir(parents=True)
    _old(root)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    assert reap_stale_bundles() == 0
    assert root.exists()


def test_claim_bundle_holds_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", _REAL_PLATFORM)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    fd = claim_bundle()
    assert fd is not None
    try:
        assert (tmp_path / _LOCK_NAME).read_bytes() == b"\0"
        assert claim_bundle() is None
    finally:
        os.close(fd)
    fd = claim_bundle()
    assert fd is not None
    os.close(fd)


def test_claim_bundle_skips_non_frozen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert claim_bundle() is None
    assert not (tmp_path / _LOCK_NAME).exists()


def test_claim_bundle_skips_missing_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    assert claim_bundle() is None


def test_claim_bundle_handles_open_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "missing"), raising=False)
    assert claim_bundle() is None


@pytest.mark.parametrize("existing", [False, True])
def test_claim_bundle_handles_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path.parent))
    lock = tmp_path / _LOCK_NAME
    if existing:
        lock.touch()

    def fail_write(fd: int, data: bytes) -> int:
        raise OSError("write failed")

    monkeypatch.setattr(os, "write", fail_write)
    assert claim_bundle() is None
    assert lock.exists() == existing


def test_claim_bundle_win32_lock_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path.parent))
    positions: list[tuple[int, int]] = []
    original_locking = reap.msvcrt.locking

    def record_locking(fd: int, mode: int, length: int) -> None:
        positions.append((os.lseek(fd, 0, os.SEEK_CUR), length))
        original_locking(fd, mode, length)

    monkeypatch.setattr(reap.msvcrt, "locking", record_locking)
    fd = claim_bundle()
    assert fd is not None
    try:
        assert positions == [(0, 1)]
    finally:
        os.close(fd)


def test_claim_bundle_skips_onedir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    temp = tmp_path / "temp"
    temp.mkdir()
    root = tmp_path / "install" / "_internal"
    root.mkdir(parents=True)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(temp))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(root), raising=False)
    assert claim_bundle() is None
    assert not (root / _LOCK_NAME).exists()


def test_claim_bundle_removes_own_lock_when_lock_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """自己建了锁文件却没锁上：必须删掉。

    留着它，后续 reaper 会把它读成"无人使用"的陈旧目录，把仍在运行的解包根删掉。
    """
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path.parent))

    def fail_lock(fd: int) -> None:
        raise OSError("lock failed")

    monkeypatch.setattr(reap, "_lock_bundle", fail_lock)
    assert claim_bundle() is None
    assert not (tmp_path / _LOCK_NAME).exists()


def test_claim_bundle_keeps_foreign_lock_when_lock_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """锁文件不是我们建的：它可能正被别的进程持有，删掉等于替对方解锁。"""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path.parent))
    (tmp_path / _LOCK_NAME).write_bytes(b"\0")

    def fail_lock(fd: int) -> None:
        raise OSError("lock failed")

    monkeypatch.setattr(reap, "_lock_bundle", fail_lock)
    assert claim_bundle() is None
    assert (tmp_path / _LOCK_NAME).read_bytes() == b"\0"
