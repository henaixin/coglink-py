"""发现并探测 Windows edge 包内的 PuTTY 工具（plink / pscp / puttygen）。

Windows 上 SSH 执行默认走 `plink`（`specs/R28-windows-plink.md`），包内布局固定为
`<edge 根>/putty/{plink.exe,pscp.exe,puttygen.exe,LICENSE.txt}`。发现顺序刻意与
`ssh_resolve` 保持一致：显式覆盖 → 包内 → onefile 解包目录 → PATH，这样现场既能用
环境变量临时换二进制，也能在包里缺文件时退到系统安装的那一份。

本模块只做"找得到 + 能跑起来"的判断，不拼命令行、不碰口令；argv 由
`ssh_exec.PlinkEngine` 负责，便于单测直接断言。
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

from coglink.edge.process import CREATE_NO_WINDOW
from coglink.edge.process import IS_WINDOWS as IS_WINDOWS

PLINK_BINARY_ENV = "COGLINK_PLINK_BIN"
PSCP_BINARY_ENV = "COGLINK_PSCP_BIN"
PUTTYGEN_BINARY_ENV = "COGLINK_PUTTYGEN_BIN"
ENGINE_ENV = "COGLINK_SSH_ENGINE"
CONNECT_PROBE_ENV = "COGLINK_SSH_CONNECT_PROBE"

PUTTY_DIRNAME = "putty"
PLINK_NAME = "plink.exe"
PSCP_NAME = "pscp.exe"
PUTTYGEN_NAME = "puttygen.exe"
LICENCE_NAME = "LICENSE.txt"

#: `plink -V` 首行形如 `plink: Release 0.85`；`puttygen --version` 形如 `puttygen: Release 0.85`。
_RELEASE = re.compile(r"\bRelease\s+(\d+\.\d+)", re.IGNORECASE)

EngineChoice = Literal["plink", "openssh"]


@dataclass(frozen=True, slots=True)
class ToolProbe:
    """一次 `-V` 探测的结果；`raw` 保留首行，便于写进 `details` 排障。"""

    ok: bool
    version: str | None
    raw: str


@dataclass(frozen=True, slots=True)
class PuttyTool:
    path: Path
    source: str
    version: str | None = None


class PuttyError(RuntimeError):
    """PuTTY 工具缺失或转换失败；`reason` 直接进结果帧的 `details.reason`。"""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def exe_dir() -> Path:
    return Path(sys.executable).resolve().parent


def _dirs(program_dir: Path) -> Iterable[tuple[Path, str]]:
    """包内候选目录 → (目录, source)。v1 开发包把东西放在 `bin/` 下。"""
    yield program_dir / PUTTY_DIRNAME, "bundled"
    yield program_dir / "bin" / PUTTY_DIRNAME, "bundled"
    if getattr(sys, "frozen", False) and (meipass := getattr(sys, "_MEIPASS", None)):
        yield Path(meipass) / PUTTY_DIRNAME, "meipass"


def _find(
    name: str,
    *,
    env_var: str,
    program_dir: Path,
    which: Callable[[str], str | None],
) -> PuttyTool | None:
    if override := os.environ.get(env_var):
        candidate = Path(override)
        if candidate.is_file():
            return PuttyTool(candidate.absolute(), "env")
    for directory, source in _dirs(program_dir):
        candidate = directory / name
        try:
            if candidate.is_file():
                return PuttyTool(candidate.absolute(), source)
        except OSError:
            continue
    for needle in (name, name.removesuffix(".exe")):
        if found := which(needle):
            return PuttyTool(Path(found).absolute(), "path")
    return None


def _run_version(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(path), *args],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=5,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
        check=False,
    )


@lru_cache(maxsize=64)
def _probe_cached(
    path: Path,
    mtime_ns: int,
    size: int,
    run: Callable[[Path, str], subprocess.CompletedProcess[str]],
) -> ToolProbe:
    try:
        result = run(path, "-V")
    except (OSError, subprocess.SubprocessError):
        return ToolProbe(False, None, "")
    text = "\n".join(part for part in (result.stdout, result.stderr) if part).strip()
    first = text.splitlines()[0] if text else ""
    if result.returncode == 0 and (match := _RELEASE.search(text)):
        return ToolProbe(True, f"Release {match[1]}", first)
    return ToolProbe(False, None, first)


def probe(
    path: Path, *, run: Callable[[Path, str], subprocess.CompletedProcess[str]] = _run_version
) -> ToolProbe:
    """`plink -V`：既确认二进制可执行，也拿到版本串。结果按 (mtime, size) 缓存。"""
    try:
        info = path.stat()
    except OSError:
        return ToolProbe(False, None, "")
    return _probe_cached(path, info.st_mtime_ns, info.st_size, run)


def plink(
    *, program_dir: Path | None = None, which: Callable[[str], str | None] = shutil.which
) -> PuttyTool | None:
    """可用的 plink；找不到或跑不起来都返回 `None`（调用方据此回退 OpenSSH）。"""
    return plink_state(program_dir=program_dir, which=which)[0]


def plink_state(
    *, program_dir: Path | None = None, which: Callable[[str], str | None] = shutil.which
) -> tuple[PuttyTool | None, str]:
    """返回可用 plink 和失败分类，供诊断区分缺文件与 probe 不可执行。"""
    found = _find(
        PLINK_NAME,
        env_var=PLINK_BINARY_ENV,
        program_dir=program_dir or exe_dir(),
        which=which,
    )
    if found is None:
        return None, "plink_missing"
    usable = _usable(found)
    if usable is None:
        return None, "plink_unusable"
    return usable, ""


def pscp(
    *, program_dir: Path | None = None, which: Callable[[str], str | None] = shutil.which
) -> PuttyTool | None:
    """pscp 不参与 `ssh_exec`，只用于 doctor 报"包内有没有"以及文档口径。"""
    return _find(
        PSCP_NAME,
        env_var=PSCP_BINARY_ENV,
        program_dir=program_dir or exe_dir(),
        which=which,
    )


def puttygen(
    *, program_dir: Path | None = None, which: Callable[[str], str | None] = shutil.which
) -> PuttyTool | None:
    return _find(
        PUTTYGEN_NAME,
        env_var=PUTTYGEN_BINARY_ENV,
        program_dir=program_dir or exe_dir(),
        which=which,
    )


def _usable(tool: PuttyTool | None) -> PuttyTool | None:
    if tool is None:
        return None
    result = probe(tool.path)
    if not result.ok:
        return None
    return PuttyTool(tool.path, tool.source, result.version)


def engine_choice(*, windows: bool | None = None) -> EngineChoice:
    """`COGLINK_SSH_ENGINE` 只对 Windows 有意义；Linux 恒为 openssh。"""
    if not (IS_WINDOWS if windows is None else windows):
        return "openssh"
    raw = os.environ.get(ENGINE_ENV, "").strip().lower()
    if raw == "openssh":
        return "openssh"
    return "plink"


def connect_probe_enabled() -> bool:
    return os.environ.get(CONNECT_PROBE_ENV, "").strip().lower() not in {"off", "0", "false", "no"}


def host_key_fingerprint(path: Path, host: str, port: int = 22) -> str | None:
    """从 OpenSSH `known_hosts` 里算出该主机的 `SHA256:` 指纹，供 `plink -hostkey` 钉住。

    plink 不读 `known_hosts`。调用方既然给了这份文件，就说明它想钉住主机密钥，
    因此这里把公钥 blob 取出来算指纹（`SHA256:` + base64(sha256(blob))），而不是
    退化成"首连学习"。哈希过的条目（`|1|...`）无法反查主机名，直接跳过。
    """
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    wanted = {host, f"[{host}]:{port}"} if port != 22 else {host}
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("@"):
            continue
        fields = stripped.split()
        if len(fields) < 3:
            continue
        patterns, key_type, blob = fields[0], fields[1], fields[2]
        # 证书条目的 blob 是证书而不是主机密钥，指纹对不上 `-hostkey`，跳过。
        if "-cert-" in key_type or patterns.startswith("|"):
            continue
        if not any(pattern in wanted for pattern in patterns.split(",")):
            continue
        try:
            raw = base64.b64decode(blob, validate=True)
        except (ValueError, TypeError):
            continue
        digest = base64.b64encode(hashlib.sha256(raw).digest()).decode("ascii").rstrip("=")
        return f"SHA256:{digest}"
    return None


def convert_to_ppk(
    key: Path,
    *,
    tool: PuttyTool,
    cache_dir: Path,
    timeout: float = 20.0,
) -> tuple[Path, bool]:
    """把 OpenSSH 私钥转成 PPK 并缓存；返回 (ppk 路径, 本次是否新转换)。

    plink 的 `-i` 只吃 PuTTY 自己的 PPK 格式，而现场给的私钥几乎都是 OpenSSH
    格式。转换是一次性的：按私钥内容哈希命名，已有就复用。缓存目录与运行状态同
    级（`state/putty/ppk`），权限收到 0600。
    """
    try:
        digest = hashlib.sha256(key.read_bytes()).hexdigest()
    except OSError as exc:
        raise PuttyError("ppk_failed", f"无法读取私钥：{key}") from exc
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / f"{digest[:32]}.ppk"
    if target.is_file() and target.stat().st_size > 0:
        return target, False
    staging = cache_dir / f".{digest[:32]}.tmp.ppk"
    try:
        result = subprocess.run(
            [str(tool.path), str(key), "-o", str(staging), "-O", "private"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        staging.unlink(missing_ok=True)
        raise PuttyError("ppk_failed", f"puttygen 无法执行：{exc}") from exc
    if result.returncode != 0 or not staging.is_file() or staging.stat().st_size == 0:
        staging.unlink(missing_ok=True)
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        tail = detail[-1] if detail else f"exit {result.returncode}"
        raise PuttyError("ppk_failed", f"puttygen 转换私钥失败：{tail}")
    with contextlib.suppress(OSError):
        os.chmod(staging, 0o600)
    staging.replace(target)
    return target, True
