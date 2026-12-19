"""Resolve OpenSSH and its independent Windows askpass helper."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

from coglink.edge.process import CREATE_NO_WINDOW
from coglink.edge.process import IS_WINDOWS as IS_WINDOWS
from coglink.edge.ssh_fetch import CACHE_NAME

SSH_BINARY_ENV = "COGLINK_SSH_BIN"
SSHPASS_BINARY_ENV = "COGLINK_SSHPASS_BIN"
_VERSION = re.compile(r"\bOpenSSH_(?:for_Windows_)?(\d+)\.(\d+)(?:p\d+)?(?=\s|,|$)")


@dataclass(frozen=True)
class Candidate:
    path: Path
    source: str
    version: str | None = None


@dataclass(frozen=True)
class SshProbe:
    ok: bool
    version: tuple[int, int] | None
    raw: str


def exe_dir() -> Path:
    return Path(sys.executable).resolve().parent


def _default_exe_dir() -> Path:
    return exe_dir()


def cache_root_for(state_dir: str) -> Path:
    return Path(state_dir).parent / "ssh"


def fix_command() -> str:
    executable = f'"{sys.executable}"' if getattr(sys, "frozen", False) else "coglink-edge"
    return f"{executable} doctor --fix-ssh"


def candidates(
    *,
    cache_root: Path | None,
    exe_dir: Path | None = None,
    which: Callable[[str], str | None] = shutil.which,
    windows: bool | None = None,
) -> list[Candidate]:
    windows = IS_WINDOWS if windows is None else windows
    program_dir = exe_dir if exe_dir is not None else _default_exe_dir()
    result = []
    seen: set[Path] = set()
    for path, source in _locations(cache_root, program_dir, which, windows=windows):
        try:
            if not path.is_file():
                continue
            path = path.absolute()
        except (OSError, ValueError):
            continue
        if path not in seen:
            result.append(Candidate(path, source))
            seen.add(path)
    return result


def _locations(
    cache_root: Path | None, program_dir: Path, which: Callable[[str], str | None], *, windows: bool
) -> Iterator[tuple[Path, str]]:
    if override := os.environ.get(SSH_BINARY_ENV):
        yield Path(override), "env"
    yield program_dir / "ssh" / ("ssh.exe" if windows else "ssh"), "bundled"
    if getattr(sys, "frozen", False) and (meipass := getattr(sys, "_MEIPASS", None)):
        yield Path(meipass) / "ssh" / "ssh.exe", "meipass"
    for name in ("ssh", "ssh.exe") if windows else ("ssh",):
        if found := which(name):
            yield Path(found), "path"
    if cache_root is not None:
        yield cache_root / CACHE_NAME / "ssh.exe", "cache"


def _run_version(path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(path), "-V"],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=3,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
        check=False,
    )


@lru_cache(maxsize=128)
def _probe_cached(
    path: Path, mtime_ns: int, size: int, run: Callable[[Path], subprocess.CompletedProcess[str]]
) -> SshProbe:
    try:
        result = run(path)
    except (OSError, subprocess.SubprocessError):
        return SshProbe(False, None, "")
    lines = (result.stderr or result.stdout or "").splitlines()
    raw = lines[0] if lines else ""
    if result.returncode == 0 and (match := _VERSION.search(raw)):
        return SshProbe(True, (int(match[1]), int(match[2])), raw)
    return SshProbe(False, None, raw)


def probe(
    path: Path, *, run: Callable[[Path], subprocess.CompletedProcess[str]] = _run_version
) -> SshProbe:
    try:
        info = path.stat()
    except OSError:
        return SshProbe(False, None, "")
    return _probe_cached(path, info.st_mtime_ns, info.st_size, run)


def usable(options: list[Candidate]) -> Iterator[tuple[Candidate, tuple[int, int]]]:
    for candidate in options:
        result = probe(candidate.path)
        if result.ok and result.version is not None:
            match = _VERSION.search(result.raw)
            yield replace(candidate, version=match[0] if match else result.raw), result.version


def askpass_for(
    exe_dir: Path, cache_root: Path | None, *, windows: bool | None = None
) -> Path | None:
    if not (IS_WINDOWS if windows is None else windows):
        return None
    roots = [exe_dir / "ssh"]
    if cache_root is not None:
        roots.append(cache_root / CACHE_NAME)
    for root in roots:
        helper = root / "coglink-askpass.exe"
        if helper.is_file():
            return helper.absolute()
    return None


def legacy_profile(version: tuple[int, int]) -> tuple[str, ...]:
    if version >= (8, 8):
        return ("HostKeyAlgorithms=+ssh-rsa", "PubkeyAcceptedAlgorithms=+ssh-rsa")
    return ()


# sshpass 靠伪终端把口令"敲"给 ssh，所以必须有 /dev/ptmx。容器里这个设备经常
# 不存在（CogLink 自己的开发容器就没有），此时 sshpass 必然以 3 退出。
_PTY_DEVICE = Path("/dev/ptmx")


def sshpass_found(*, which: Callable[[str], str | None] = shutil.which) -> Path | None:
    """发现 sshpass 二进制，独立于运行它所需的伪终端设备。"""
    if override := os.environ.get(SSHPASS_BINARY_ENV):
        candidate = Path(override)
        return candidate if candidate.is_file() else None
    found = which("sshpass")
    return Path(found) if found else None


def sshpass_usable(*, pty_device: Path | None = None) -> bool:
    """sshpass 只有同时存在 /dev/ptmx 才能启动口令输入伪终端。"""
    return (pty_device or _PTY_DEVICE).exists()


def sshpass_binary(
    *, which: Callable[[str], str | None] = shutil.which, pty_device: Path | None = None
) -> Path | None:
    """发现可运行的 sshpass；路径发现与伪终端可用性可分别查询。"""
    found = sshpass_found(which=which)
    return found if found is not None and sshpass_usable(pty_device=pty_device) else None
