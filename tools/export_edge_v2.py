#!/usr/bin/env python3
"""Export a v2 Edge package for one center and one platform.

Contract: `docs/delivery/package-contract-v2.md` §2, §3.2, §5.3, §6, §7, §10.

The tool takes prebuilt onefile binaries. The returned package contains exactly:

    CogLink-Edge-<version>-<platform>.zip
    └── CogLink-Edge-<version>-<platform>/
        ├── coglink-edge[.exe]
        ├── coglink-edge-console.exe (legacy Windows export)
        ├── putty/ (Windows with --putty-dir)
        ├── manifest.json
        └── SHA256SUMS

With --windows-variant, the GUI ZIP contains only coglink-edge.exe as the main
executable, and the -console ZIP contains only coglink-edge-console.exe.

The rendered embedded config may be written via `--edge-config-out` for debug /
inspection. It is never added to the zip.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

import yaml

from coglink.common.config import EDGE_TOKEN_PLACEHOLDER
from coglink.common.time import utc_now_rfc3339
from coglink.edge.bundled import EDGE_TOKEN_FILENAME

ROOT: Final = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.build_center_info import (  # noqa: E402
    TEMPLATE_FILENAME,
    TOKEN_TEMPLATE,
    CenterInfoError,
    package_template,
)

PACKAGE_SCHEMA: Final = "coglink.package/v2"
CENTER_INFO_SCHEMA: Final = "coglink.center-info/v1"
PLATFORM_LINUX: Final = "linux-x86_64"
PLATFORM_LINUX_ARM: Final = "linux-arm64"
PLATFORM_WINDOWS: Final = "windows-x86_64"
PLATFORMS: Final = (PLATFORM_LINUX, PLATFORM_LINUX_ARM, PLATFORM_WINDOWS)
WINDOWS_CONSOLE_BINARY: Final = "coglink-edge-console.exe"
#: Windows edge 包内置的 PuTTY 组件（`specs/R28-windows-plink.md`）。
#: 不再内置 OpenSSH，也不再需要 askpass。
_PUTTY_FILES: Final = ("plink.exe", "pscp.exe", "puttygen.exe", "LICENSE.txt")
_PUTTY_EXECUTABLES: Final = {"putty/plink.exe", "putty/pscp.exe", "putty/puttygen.exe"}

#: 2.1.0 起 edge 二进制**不内嵌任何配置**；包内这份 `edge.yaml` 是唯一可编辑的配置。
EDGE_CONFIG_FILENAME: Final = "edge.yaml"
START_SCRIPT_SH: Final = "start-edge.sh"
START_SCRIPT_CMD: Final = "start-edge.cmd"

_ULID_RE: Final = re.compile(r"[0-7][0-9A-HJKMNP-TV-Z]{25}")
_VERSION_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
_EDGE_ENROLL_TOKEN_RE: Final = re.compile(r"edge_enroll-[0-9a-f]{32}")
_PEM_CERT_RE: Final = re.compile(
    r"-----BEGIN CERTIFICATE-----\s*(?P<body>.+?)\s*-----END CERTIFICATE-----",
    re.DOTALL,
)
_PRIVATE_KEY_MARKERS: Final = (
    "-----BEGIN PRIVATE KEY-----",
    "-----BEGIN RSA PRIVATE KEY-----",
    "-----BEGIN EC PRIVATE KEY-----",
)

#: 2.1.0 起所有产物只写**程序目录**（`./state`、`./logs`、`./releases`），
#: 不再使用 `/var/lib`、`/opt`、`C:\ProgramData` 等全局目录。
_LINUX_SETTINGS: Final = {
    "binary": "coglink-edge",
    "state_dir": "state",
    "releases_dir": "releases",
    "current_link": "current",
    "previous_link": "previous",
    "logs_dir": "logs",
    "serial_allow": ["/dev/ttyUSB*", "/dev/ttyACM*"],
}

_PLATFORM_SETTINGS: Final = {
    PLATFORM_LINUX: _LINUX_SETTINGS,
    PLATFORM_LINUX_ARM: _LINUX_SETTINGS,
    PLATFORM_WINDOWS: {
        "binary": "coglink-edge.exe",
        "state_dir": "state",
        "releases_dir": "releases",
        "current_link": "current",
        "previous_link": "previous",
        "logs_dir": "logs",
        "serial_allow": [],
    },
}


class ExportError(RuntimeError):
    """An input or resulting package violates the v2 edge contract."""


@dataclass(frozen=True)
class CenterInfo:
    center_id: str
    version: str
    api_version: str
    template: str | None
    public_url: str
    edge_ws_url: str
    edge_enroll_url: str
    ca_pem: str
    edge_enroll_token: str


class _BlockDumper(yaml.SafeDumper):
    """Render multiline strings (the CA PEM) as literal blocks."""


def _represent_text(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
    style = "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_BlockDumper.add_representer(str, _represent_text)


def _read_text(path: Path, label: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ExportError(f"缺少{label}：{path}") from None
    except UnicodeDecodeError:
        raise ExportError(f"{label}不是 UTF-8 文本：{path}") from None
    except OSError as exc:
        raise ExportError(f"无法读取{label}：{path}（{exc.strerror or exc}）") from None


def _require_mapping(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ExportError(f"{label}必须是映射")
    return value


def _require_text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ExportError(f"{label}必须是非空字符串")
    return value.strip()


def _validate_version(value: str) -> str:
    version = value.strip()
    if not version or _VERSION_RE.fullmatch(version) is None or ".." in version:
        raise ExportError(f"版本号不合法：{value!r}")
    return version


def _validate_https_url(value: str, label: str) -> str:
    url = value.strip()
    if not url or any(char.isspace() for char in url):
        raise ExportError(f"{label} 必须是非空绝对 https URL")
    try:
        split = urlsplit(url)
        _ = split.port
    except ValueError:
        raise ExportError(f"{label} 端口无效") from None
    if split.scheme != "https" or not split.netloc:
        raise ExportError(f"{label} 必须是绝对 https URL")
    if split.username is not None or split.password is not None:
        raise ExportError(f"{label} 不得包含用户名或密码")
    if split.query or split.fragment:
        raise ExportError(f"{label} 不得包含 query 或 fragment")
    return url


def _validate_ws_url(value: str, label: str) -> str:
    url = value.strip()
    if not url or any(char.isspace() for char in url):
        raise ExportError(f"{label} 必须是非空绝对 wss URL")
    try:
        split = urlsplit(url)
        _ = split.port
    except ValueError:
        raise ExportError(f"{label} 端口无效") from None
    if split.scheme != "wss" or not split.netloc:
        raise ExportError(f"{label} 必须是绝对 wss URL")
    return url


def _validate_ca_pem(value: str) -> str:
    """校验内联 PEM CA；返回原值以保持与 center-info 逐字节一致。"""
    if _PEM_CERT_RE.search(value) is None:
        raise ExportError("center-info.tls.ca_pem 缺少 PEM CERTIFICATE 块")
    if any(marker in value for marker in _PRIVATE_KEY_MARKERS):
        raise ExportError("center-info.tls.ca_pem 不得包含私钥")
    return value


def _load_center_info(
    path: Path, version: str, *, edge_token_placeholder: bool = False,
    require_token_free: bool = False,
) -> CenterInfo:
    if require_token_free and not edge_token_placeholder:
        raise ExportError("--require-token-free 必须与 --edge-token-placeholder 一起使用")
    text = _read_text(path.expanduser(), "center-info.yaml")
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError:
        raise ExportError(f"center-info.yaml 解析失败：{path}") from None
    data = _require_mapping(loaded, TEMPLATE_FILENAME)
    template = package_template(data) if data.get("tokens") == TOKEN_TEMPLATE else None
    if require_token_free:
        tokens = data.get("tokens")
        if template is None and (not isinstance(tokens, dict) or tokens.keys() != {"client_id"}):
            raise ExportError(
                "CENTER_INFO_PUBLIC_B64 解码后的 center-info.tokens 必须使用占位符模板"
                "或仅包含旧版 client_id；"
                "请在部署时通过可执行文件旁的 edge.yaml 提供注册令牌"
            )

    if data.get("schema") != CENTER_INFO_SCHEMA:
        raise ExportError(f"center-info.schema 必须是 {CENTER_INFO_SCHEMA}")
    center_id = _require_text(data.get("center_id"), "center-info.center_id")
    if _ULID_RE.fullmatch(center_id.upper()) is None:
        raise ExportError("center-info.center_id 必须是 26 字符 ULID")
    info_version = _require_text(data.get("version"), "center-info.version")
    if info_version != version:
        raise ExportError("center-info.version 与选定的 center 版本不一致")
    api_version = _require_text(data.get("api_version"), "center-info.api_version")

    server = _require_mapping(data.get("server"), "center-info.server")
    public_url = _validate_https_url(
        _require_text(server.get("public_url"), "server.public_url"), "server.public_url"
    )
    edge_ws_url = _validate_ws_url(
        _require_text(server.get("edge_ws_url"), "server.edge_ws_url"), "server.edge_ws_url"
    )
    edge_enroll_url = _validate_https_url(
        _require_text(server.get("edge_enroll_url"), "server.edge_enroll_url"),
        "server.edge_enroll_url",
    )

    tls = _require_mapping(data.get("tls"), "center-info.tls")
    if tls.get("verify") is not True:
        raise ExportError("center-info.tls.verify 必须为 true")
    raw_ca_pem = tls.get("ca_pem")
    if not isinstance(raw_ca_pem, str) or not raw_ca_pem.strip():
        raise ExportError("center-info.tls.ca_pem 必须是非空字符串")
    ca_pem = _validate_ca_pem(raw_ca_pem)

    # 2.1.0（CORE-59）：包内 `edge.yaml` 恒为占位符，真令牌只存在于 center 侧；
    # 若 center-info 里仍带真令牌，只做格式校验，绝不写进产物。
    tokens = data.get("tokens")
    if isinstance(tokens, dict) and "edge_enroll_token" in tokens:
        real_token = _require_text(
            tokens.get("edge_enroll_token"), "center-info.tokens.edge_enroll_token"
        )
        if _EDGE_ENROLL_TOKEN_RE.fullmatch(real_token) is None:
            raise ExportError(
                "center-info.tokens.edge_enroll_token 必须是 edge_enroll-<32 位小写十六进制>"
            )
    edge_enroll_token = EDGE_TOKEN_PLACEHOLDER
    return CenterInfo(
        center_id=center_id,
        version=info_version,
        api_version=api_version,
        template=template,
        public_url=public_url,
        edge_ws_url=edge_ws_url,
        edge_enroll_url=edge_enroll_url,
        ca_pem=ca_pem,
        edge_enroll_token=edge_enroll_token,
    )


def _validate_binary(binary: Path, platform: str) -> None:
    path = binary.expanduser()
    if not path.is_file():
        raise ExportError(f"Edge 二进制不存在：{path}")
    if path.stat().st_size == 0:
        raise ExportError(f"Edge 二进制为空：{path}")
    try:
        with path.open("rb") as handle:
            magic = handle.read(4)
    except OSError as exc:
        raise ExportError(f"无法读取 Edge 二进制：{path}（{exc.strerror or exc}）") from None
    if platform in (PLATFORM_LINUX, PLATFORM_LINUX_ARM) and magic != b"\x7fELF":
        raise ExportError(f"{platform} 包需要 ELF 二进制")
    if platform == PLATFORM_WINDOWS and magic[:2] != b"MZ":
        raise ExportError("windows-x86_64 包需要 PE/MZ 二进制")


def _render_edge_config(info: CenterInfo, *, edge_name: str, platform: str) -> str:
    settings = _PLATFORM_SETTINGS[platform]
    payload: dict[str, object] = {
        "version": 1,
        "agent": {"name": edge_name, "state_dir": settings["state_dir"]},
        "center": {
            "ws_url": info.edge_ws_url,
            "enroll_url": info.edge_enroll_url,
            "tls_verify": True,
            "ca_pem": info.ca_pem,
            "reconnect_min_ms": 1000,
            "reconnect_max_ms": 60000,
            "register_timeout_seconds": 60,
        },
        "tokens": {"edge_token": info.edge_enroll_token},
        "runtime": {
            "fast_lane": 8,
            "slow_lane": 2,
            "queue_size": 32,
            "max_output_bytes": 1048576,
            "heartbeat_interval_ms": 30000,
            "default_deadline_ms": 1800000,
        },
        "serial": {
            "allow": list(settings["serial_allow"]),
            "max_read_bytes": 65536,
        },
        "upgrade": {
            "enabled": True,
            "releases_dir": settings["releases_dir"],
            "current_link": settings["current_link"],
            "previous_link": settings["previous_link"],
            "self_check_seconds": 60,
        },
        "logging": {"level": "info", "dir": settings["logs_dir"]},
    }
    return yaml.dump(
        payload,
        Dumper=_BlockDumper,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )


def _render_start_script_sh() -> str:
    """Linux 启动器：校验令牌 → 后台拉起 edge → 自己立即退出（ASCII only）。"""
    template = """#!/usr/bin/env bash
# CogLink Edge launcher: verify tokens.edge_token, start edge in the background,
# then exit immediately. ASCII only.
set -u
cd "$(dirname "$0")" || exit 1

CONFIG=./edge.yaml
if [ ! -f "$CONFIG" ]; then
  echo "xx missing $CONFIG: copy tokens.edge_enroll from center.yaml into tokens.edge_token" >&2
  exit 1
fi

TOKEN=$(sed -n 's/^[[:space:]]*edge_token[[:space:]]*:[[:space:]]*//p' \
  "$CONFIG" | head -n 1 | cut -d'#' -f1)
TOKEN=$(printf '%s' "$TOKEN" | tr -d '"' | tr -d "'" | tr -d '[:space:]')
if [ -z "$TOKEN" ] || [ "$TOKEN" = "__EDGE_TOKEN_PLACEHOLDER__" ]; then
  echo "xx edge_token is still the placeholder: use tokens.edge_enroll" >&2
  exit 1
fi

BIN=./coglink-edge
[ -x "$BIN" ] || chmod +x "$BIN" 2>/dev/null
mkdir -p state logs
if [ -f state/edge.pid ] && kill -0 "$(cat state/edge.pid)" 2>/dev/null; then
  echo "edge already running (pid $(cat state/edge.pid))"
  exit 0
fi
nohup "$BIN" run --config "$CONFIG" >> logs/edge.log 2>&1 &
echo $! > state/edge.pid
echo "edge started in background (pid $(cat state/edge.pid)); log: logs/edge.log"
exit 0
"""
    # 占位符由常量渲染，避免脚本与 `edge.yaml` 各写一份字面量而失配。
    return template.replace("__EDGE_TOKEN_PLACEHOLDER__", EDGE_TOKEN_PLACEHOLDER)


def _render_start_script_cmd() -> str:
    """Windows 启动器：校验令牌 → 后台拉起 edge → 自己立即退出（CRLF 落盘）。"""
    template = """@echo off
setlocal
cd /d "%~dp0"
title CogLink Edge
if not exist edge.yaml (
  echo xx missing edge.yaml: copy tokens.edge_enroll from center.yaml into tokens.edge_token
  exit /b 1
)
set "TOKEN="
for /f "tokens=2 delims=:" %%%%A in ('findstr edge_token edge.yaml') do set "TOKEN=%%%%A"
set "TOKEN=%%TOKEN: =%%"
set "TOKEN=%%TOKEN:"=%%"
if not defined TOKEN (
  echo xx tokens.edge_token is missing in edge.yaml
  exit /b 1
)
if "%%TOKEN%%"=="__EDGE_TOKEN_PLACEHOLDER__" (
  echo xx edge_token is still the placeholder: use tokens.edge_enroll
  exit /b 1
)
if not exist logs mkdir logs
if not exist state mkdir state
start "" /min cmd /c "coglink-edge.exe run --config edge.yaml >> logs\\edge.log 2>&1"
echo edge started in background; log: logs\\edge.log
exit /b 0
"""
    return template.replace("__EDGE_TOKEN_PLACEHOLDER__", EDGE_TOKEN_PLACEHOLDER)


def _write_private(path: Path, text: str) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        os.chmod(temporary, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _write_export_config(path: Path, text: str) -> None:
    target = path.expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    _write_private(target, text)


def _write_text(path: Path, text: str, mode: int) -> None:
    path.write_text(text, encoding="utf-8", newline="\n")
    path.chmod(mode)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _commit() -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return result.stdout.strip() or "unknown"


def _files_under(root: Path) -> list[Path]:
    return sorted(
        (path for path in root.rglob("*") if path.is_file()),
        key=lambda path: path.relative_to(root).as_posix(),
    )


def _binary_names(platform: str) -> tuple[str, ...]:
    primary = _PLATFORM_SETTINGS[platform]["binary"]
    return (primary, WINDOWS_CONSOLE_BINARY) if platform == PLATFORM_WINDOWS else (primary,)


def _package_mode(relative: str, platform: str) -> int:
    """Contract modes independent of host filesystem chmod semantics."""
    if relative == TEMPLATE_FILENAME:
        return 0o600
    if relative in _binary_names(platform) or (
        platform == PLATFORM_WINDOWS and relative in _PUTTY_EXECUTABLES
    ):
        return 0o755
    if platform in (PLATFORM_LINUX, PLATFORM_LINUX_ARM) and relative == START_SCRIPT_SH:
        return 0o755
    return 0o644


def _manifest_files(package: Path, platform: str) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    for path in _files_under(package):
        if path.name in {"manifest.json", "SHA256SUMS"}:
            continue
        relative = path.relative_to(package).as_posix()
        entries.append(
            {
                "path": relative,
                "size": path.stat().st_size,
                "sha256": _sha256(path),
                "mode": f"{_package_mode(relative, platform):04o}",
            }
        )
    return entries


def _write_manifest(
    package: Path, *, info: CenterInfo, version: str, platform: str
) -> None:
    payload = {
        "schema": PACKAGE_SCHEMA,
        "component": "edge",
        "version": version,
        "center_id": info.center_id,
        "api_version": info.api_version,
        "platform": platform,
        "built_at": utc_now_rfc3339(),
        "commit": _commit(),
        "reproducible": False,
        "secrets": {"embedded": False, "rotation": "edit-yaml"},
        "files": _manifest_files(package, platform),
    }
    _write_text(
        package / "manifest.json",
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        0o644,
    )


def _write_checksums(package: Path) -> None:
    lines = [
        f"{_sha256(path)}  {path.relative_to(package).as_posix()}"
        for path in _files_under(package)
        if path.name != "SHA256SUMS"
    ]
    _write_text(package / "SHA256SUMS", "\n".join(lines) + "\n", 0o644)


def _assert_exact_tree(package: Path, expected: set[str]) -> None:
    actual = {path.relative_to(package).as_posix() for path in _files_under(package)}
    if actual != expected:
        raise ExportError(
            f"包文件集不符合 v2 契约：多 {sorted(actual - expected)}，"
            f"缺 {sorted(expected - actual)}"
        )


def _assert_no_forbidden_contents(package: Path) -> None:
    for path in _files_under(package):
        relative = path.relative_to(package)
        if path.suffix.lower() in {".yaml", ".yml", ".json", ".txt", ".crt", ".pem", ".sh"}:
            text = path.read_text(encoding="utf-8", errors="replace")
            if any(marker in text for marker in _PRIVATE_KEY_MARKERS):
                raise ExportError(f"包内不得包含私钥：{relative.as_posix()}")


def _require_token_free_binary(binary: Path) -> None:
    """2.1.0 起 edge 二进制**零令牌**（P-PKG：不得内嵌 `edge.yaml` 与令牌）。

    先做字节扫描（对任何可执行文件都成立，测试里的假二进制同样受管），
    再尽量用 PyInstaller 归档表确认没有把 `edge.yaml` 打进 onefile。
    """
    from PyInstaller.archive.readers import ArchiveReadError, CArchiveReader

    payload = binary.read_bytes()
    if b"edge_enroll-" in payload:
        raise ExportError(f"{binary.name} 含真实注册令牌或令牌标记：edge 二进制不得携带令牌")
    if EDGE_TOKEN_FILENAME.encode() in payload:
        raise ExportError(f"{binary.name} 内嵌了 {EDGE_TOKEN_FILENAME}：edge 二进制不得携带令牌")
    try:
        reader = CArchiveReader(str(binary))
    except (ArchiveReadError, OSError):
        # 未打包成 onefile 的普通二进制：字节扫描已覆盖，无需再判归档表。
        return
    try:
        tokens = list(reader.toc)
    finally:
        closer = getattr(reader, "close", None)
        if callable(closer):
            closer()
    if any(Path(name).name == EDGE_CONFIG_FILENAME for name in tokens):
        raise ExportError(
            f"{binary.name} 内嵌了 {EDGE_CONFIG_FILENAME}：2.1.0 起 edge 只从程序目录读取配置，"
            "请去掉构建命令里的 --edge-config 后重新编译"
        )


def _build_package(
    package: Path,
    *,
    info: CenterInfo,
    platform: str,
    binaries: dict[str, Path],
    putty_files: dict[str, Path],
    version: str,
    edge_name: str,
) -> None:
    """2.1.0 起包内自带含占位符的 `edge.yaml` 与两个启动脚本，二进制零内嵌。"""
    package.mkdir(parents=True)
    for name, source in binaries.items():
        target = package / name
        shutil.copyfile(source, target)
        target.chmod(0o755)
        _require_token_free_binary(target)

    if putty_files:
        (package / "putty").mkdir()
        for relative, source in putty_files.items():
            target = package / relative
            shutil.copyfile(source, target)
            target.chmod(_package_mode(relative, platform))

    _write_text(
        package / EDGE_CONFIG_FILENAME,
        _render_edge_config(info, edge_name=edge_name, platform=platform),
        _package_mode(EDGE_CONFIG_FILENAME, platform),
    )
    _write_text(
        package / START_SCRIPT_SH,
        _render_start_script_sh(),
        _package_mode(START_SCRIPT_SH, platform),
    )
    _write_text(
        package / START_SCRIPT_CMD,
        _render_start_script_cmd().replace("\n", "\r\n"),
        _package_mode(START_SCRIPT_CMD, platform),
    )

    expected = {
        *binaries,
        *putty_files,
        EDGE_CONFIG_FILENAME,
        START_SCRIPT_SH,
        START_SCRIPT_CMD,
        "manifest.json",
        "SHA256SUMS",
    }
    if info.template is not None and info.version == version:
        _write_text(package / TEMPLATE_FILENAME, info.template, 0o600)
        expected.add(TEMPLATE_FILENAME)
    _assert_no_forbidden_contents(package)
    _write_manifest(package, info=info, version=version, platform=platform)
    _write_checksums(package)
    _assert_exact_tree(package, expected)


def _remove_existing(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _zip_package(package: Path, archive: Path, platform: str) -> Path:
    """Write a deterministic zip whose single top-level dir is the zip stem."""
    temporary = archive.with_name(archive.name + ".tmp")
    prefix = f"{package.name}/"
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as bundle:
            for path in _files_under(package):
                relative = path.relative_to(package).as_posix()
                entry = zipfile.ZipInfo(f"{prefix}{relative}", date_time=(1980, 1, 1, 0, 0, 0))
                entry.compress_type = zipfile.ZIP_DEFLATED
                entry.create_system = 3
                entry.external_attr = (stat.S_IFREG | _package_mode(relative, platform)) << 16
                with path.open("rb") as source, bundle.open(entry, "w") as destination:
                    shutil.copyfileobj(source, destination, 1024 * 1024)
        with zipfile.ZipFile(temporary) as bundle:
            names = bundle.namelist()
        if any(not name.startswith(prefix) for name in names):
            raise ExportError(f"zip 顶层目录不符合包名：{archive}")
        if len(names) != len(set(names)):
            raise ExportError(f"zip 含重复条目：{archive}")
        if names.count(f"{prefix}manifest.json") != 1:
            raise ExportError(f"zip 必须恰好包含一次 manifest.json：{archive}")
        if names.count(f"{prefix}SHA256SUMS") != 1:
            raise ExportError(f"zip 必须恰好包含一次 SHA256SUMS：{archive}")
        os.replace(temporary, archive)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    archive.chmod(0o644)
    return archive


def export_edge(
    *,
    center_info: Path,
    version: str,
    center_version: str | None = None,
    platform: str,
    binary: Path,
    out: Path,
    edge_name: str = "edge",
    edge_config_out: Path | None = None,
    edge_token_placeholder: bool = False,
    require_token_free: bool = False,
    putty_dir: Path | None = None,
    force: bool = False,
    windows_variant: str | None = None,
) -> Path:
    """Build one edge zip archive and return its path."""
    version = _validate_version(version)
    if platform not in PLATFORMS:
        raise ExportError(f"不支持的平台：{platform}")
    name = edge_name.strip()
    if not name:
        raise ExportError("--edge-name 必须是非空字符串")
    info = _load_center_info(
        center_info,
        version if center_version is None else _validate_version(center_version),
        edge_token_placeholder=edge_token_placeholder,
        require_token_free=require_token_free,
    )
    binary = binary.expanduser()
    if windows_variant is not None and (
        platform != PLATFORM_WINDOWS or windows_variant not in {"gui", "console"}
    ):
        raise ExportError("--windows-variant 仅支持 Windows 的 gui 或 console")
    primary, *companions = _binary_names(platform)
    if windows_variant is not None:
        primary = WINDOWS_CONSOLE_BINARY if windows_variant == "console" else primary
        companions = []
    binaries = {primary: binary, **{name: binary.with_name(name) for name in companions}}
    for source in binaries.values():
        _validate_binary(source, platform)

    putty_files: dict[str, Path] = {}
    if platform == PLATFORM_WINDOWS and putty_dir is not None:
        putty_dir = putty_dir.expanduser()
        missing = [name for name in _PUTTY_FILES if not (putty_dir / name).is_file()]
        if missing:
            raise ExportError(f"--putty-dir 缺少文件：{', '.join(missing)}")
        for name in _PUTTY_FILES:
            if name.endswith(".exe"):
                _validate_binary(putty_dir / name, platform)
        putty_files = {f"putty/{name}": putty_dir / name for name in _PUTTY_FILES}

    destination_root = out.expanduser()
    destination_root.mkdir(parents=True, exist_ok=True)
    stem = f"CogLink-Edge-{version}-{platform}"
    if windows_variant == "console":
        stem += "-console"
    final = destination_root / f"{stem}.zip"
    if edge_config_out is not None:
        config_target = edge_config_out.expanduser()
        if config_target.resolve() == final.resolve():
            raise ExportError("--edge-config-out 不能与输出 zip 相同")
    if (final.exists() or final.is_symlink()) and not force:
        raise ExportError(f"输出文件已存在；如需覆盖请加 --force：{final}")

    with tempfile.TemporaryDirectory(prefix=".coglink-edge-", dir=destination_root) as temp:
        staging = Path(temp)
        package = staging / stem
        _build_package(
            package,
            info=info,
            version=version,
            platform=platform,
            binaries=binaries,
            putty_files=putty_files,
            edge_name=name,
        )
        archive = _zip_package(package, staging / final.name, platform)
        if edge_config_out is not None:
            _write_export_config(
                edge_config_out,
                _render_edge_config(info, edge_name=name, platform=platform),
            )
        if final.exists() or final.is_symlink():
            _remove_existing(final)
        shutil.move(str(archive), str(final))
    return final


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导出 v2 Edge 包")
    parser.add_argument("--center-info", type=Path, required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--center-version", help="选定的已部署 center 版本，默认与 --version 相同")
    parser.add_argument("--platform", choices=PLATFORMS, required=True)
    parser.add_argument("--binary", type=Path, help="预编译的 edge 可执行文件")
    parser.add_argument("--out", type=Path, help="zip 输出目录")
    parser.add_argument("--edge-name", default="edge")
    parser.add_argument(
        "--putty-dir",
        type=Path,
        help="Windows 内置 PuTTY 目录（plink.exe/pscp.exe/puttygen.exe/LICENSE.txt）",
    )
    parser.add_argument(
        "--edge-config-out",
        type=Path,
        default=None,
        help="将内嵌配置写入 0600 文件；省略 --binary 和 --out 时只渲染配置",
    )
    parser.add_argument("--windows-variant", choices=("gui", "console"))
    parser.add_argument(
        "--edge-token-placeholder",
        action="store_true",
        help="渲染全零注册令牌；导出 zip 时校验二进制已内嵌占位符",
    )
    parser.add_argument(
        "--require-token-free",
        action="store_true",
        help="要求 center-info.tokens 使用占位符模板或仅包含旧版 client_id；"
        "须与 --edge-token-placeholder 一起使用",
    )
    parser.add_argument("--force", action="store_true", help="允许覆盖已有输出文件")
    args = parser.parse_args(argv)

    config_only = args.edge_config_out is not None and args.binary is None and args.out is None
    if not config_only and (args.binary is None or args.out is None):
        parser.error("导出 zip 需要同时提供 --binary 和 --out")

    try:
        # Windows 发布流程在编译 edge 前用 client 占位，只取渲染后的配置。
        if config_only or (
            args.platform == PLATFORM_WINDOWS
            and args.edge_config_out is not None
            and args.binary.name == "coglink-client.exe"
        ):
            info = _load_center_info(
                args.center_info,
                _validate_version(
                    args.version if args.center_version is None else args.center_version
                ),
                edge_token_placeholder=args.edge_token_placeholder,
                require_token_free=args.require_token_free,
            )
            name = args.edge_name.strip()
            if not name:
                raise ExportError("--edge-name 必须是非空字符串")
            if args.binary is not None:
                _validate_binary(args.binary, args.platform)
            _write_export_config(
                args.edge_config_out,
                _render_edge_config(info, edge_name=name, platform=args.platform),
            )
            print(f"edge config: {args.edge_config_out}")
            return 0
        archive = export_edge(
            center_info=args.center_info,
            version=args.version,
            center_version=args.center_version,
            platform=args.platform,
            binary=args.binary,
            out=args.out,
            edge_name=args.edge_name,
            edge_config_out=args.edge_config_out,
            edge_token_placeholder=args.edge_token_placeholder,
            require_token_free=args.require_token_free,
            putty_dir=args.putty_dir,
            force=args.force,
            windows_variant=args.windows_variant,
        )
    except (ExportError, CenterInfoError) as exc:
        print(f"xx {exc}", file=sys.stderr)
        return 1
    print(f"edge: {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
