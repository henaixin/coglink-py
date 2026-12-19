"""Render the Edge build constant and package one executable per ZIP."""

from __future__ import annotations

import argparse
import base64
import hashlib
import marshal
import os
import re
import shutil
import ssl
import stat
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from types import CodeType
from typing import Any, Final
from urllib.parse import urlsplit

import yaml

from coglink.common.config import EDGE_TOKEN_PLACEHOLDER
from coglink.edge.bundled import EDGE_CONFIG_HOOK

ROOT: Final = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.build_center_info import (  # noqa: E402
    SCHEMA,
    CenterInfoError,
    _derived_server,
    _parse_public_url,
)

PLATFORM_LINUX: Final = "linux-x86_64"
PLATFORM_LINUX_ARM: Final = "linux-arm64"
PLATFORM_WINDOWS: Final = "windows-x86_64"
PLATFORMS: Final = (PLATFORM_LINUX, PLATFORM_LINUX_ARM, PLATFORM_WINDOWS)
WINDOWS_CONSOLE_BINARY: Final = "coglink-edge-console.exe"
PUTTY_FILES: Final = ("plink.exe", "pscp.exe", "puttygen.exe", "LICENSE.txt")

_ULID_RE: Final = re.compile(r"[0-7][0-9A-HJKMNP-TV-Z]{25}")
_VERSION_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
_EDGE_ENROLL_TOKEN_RE: Final = re.compile(r"edge_enroll-[0-9a-f]{32}")
_PEM_CERT_RE: Final = re.compile(
    r"-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+-----END CERTIFICATE-----",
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
    edge_ws_url: str
    edge_enroll_url: str
    ca_pem: str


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
    """校验内联 PEM CA；返回原值以保持与站点元数据逐字节一致。"""
    if _PEM_CERT_RE.search(value) is None:
        raise ExportError("站点元数据.tls.ca_pem 缺少 PEM CERTIFICATE 块")
    if any(marker in value for marker in _PRIVATE_KEY_MARKERS):
        raise ExportError("站点元数据.tls.ca_pem 不得包含私钥")
    return value


def _load_center_info(path: Path, version: str | None) -> CenterInfo:
    text = _read_text(path.expanduser(), "站点元数据")
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError:
        raise ExportError("无法解析站点元数据") from None
    data = _require_mapping(loaded, "站点元数据")

    if data.get("schema") != SCHEMA:
        raise ExportError(f"站点元数据.schema 必须是 {SCHEMA}")
    center_id = _require_text(data.get("center_id"), "站点元数据.center_id")
    if _ULID_RE.fullmatch(center_id.upper()) is None:
        raise ExportError("站点元数据.center_id 必须是 26 字符 ULID")
    info_version = _require_text(data.get("version"), "站点元数据.version")
    if version is not None and info_version != _validate_version(version):
        raise ExportError("站点元数据.version 与选定的 center 版本不一致")
    _require_text(data.get("api_version"), "站点元数据.api_version")

    server = _require_mapping(data.get("server"), "站点元数据.server")
    _validate_https_url(
        _require_text(server.get("public_url"), "server.public_url"), "server.public_url"
    )
    edge_ws_url = _validate_ws_url(
        _require_text(server.get("edge_ws_url"), "server.edge_ws_url"), "server.edge_ws_url"
    )
    edge_enroll_url = _validate_https_url(
        _require_text(server.get("edge_enroll_url"), "server.edge_enroll_url"),
        "server.edge_enroll_url",
    )

    tls = _require_mapping(data.get("tls"), "站点元数据.tls")
    if tls.get("verify") is not True:
        raise ExportError("站点元数据.tls.verify 必须为 true")
    raw_ca_pem = tls.get("ca_pem")
    if not isinstance(raw_ca_pem, str) or not raw_ca_pem.strip():
        raise ExportError("站点元数据.tls.ca_pem 必须是非空字符串")
    ca_pem = _validate_ca_pem(raw_ca_pem)

    return CenterInfo(
        center_id=center_id.upper(),
        edge_ws_url=edge_ws_url,
        edge_enroll_url=edge_enroll_url,
        ca_pem=ca_pem,
    )


def load_site_from_env(center_version: str | None) -> CenterInfo:
    """Derive the Edge configuration from the selected release environment."""
    config = os.environ.get("CONFIG", "")
    ca_pem = os.environ.get("CA_CRT", "").strip().replace("\r\n", "\n").replace("\r", "\n")
    if not config.strip() or not ca_pem:
        raise ExportError("CONFIG and CA_CRT are required")
    if center_version is None:
        raise ExportError("--edge-center-version is required with --edge-center-from-env")
    _validate_version(center_version)
    center_id = os.environ.get("CENTER_ID", "").upper()
    if _ULID_RE.fullmatch(center_id) is None:
        raise ExportError("CENTER_ID must be a valid Center ULID")

    try:
        data = _require_mapping(yaml.safe_load(config), "CONFIG")
    except yaml.YAMLError:
        raise ExportError("CONFIG must be valid YAML") from None
    site_id = data.get("center_id")
    if not isinstance(site_id, str) or site_id.upper() != center_id:
        raise ExportError("CONFIG center_id does not match CENTER_ID")
    server = _require_mapping(data.get("server"), "CONFIG.server")
    public_url = _require_text(server.get("public_url"), "CONFIG.server.public_url")
    try:
        urls = _derived_server(_parse_public_url(public_url))
    except CenterInfoError as exc:
        raise ExportError(str(exc)) from None

    if _PEM_CERT_RE.fullmatch(ca_pem) is None:
        raise ExportError("CA_CRT must contain a single PEM certificate")
    ca_pem += "\n"
    try:
        fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(ca_pem)).hexdigest()
    except ValueError:
        raise ExportError("CA_CRT must be a valid PEM certificate") from None
    expected_ca = os.environ.get("CA_SHA256", "").replace(":", "").lower()
    if expected_ca and fingerprint != expected_ca:
        raise ExportError("Site CA fingerprint does not match the dispatch")
    return CenterInfo(center_id, urls["edge_ws_url"], urls["edge_enroll_url"], ca_pem)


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


def _render_edge_config(
    info: CenterInfo, *, edge_name: str, platform: str, token: str
) -> str:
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
        "tokens": {"edge_token": token},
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


def build_constant(
    center_info: Path | None,
    *,
    center_version: str | None,
    from_env: bool = False,
    platform: str,
    version: str,
    variant: str,
    edge_name: str,
) -> tuple[str, str, str, str, str]:
    """Build the hook's immutable metadata and base64 YAML without writing YAML to disk."""
    token = os.environ.get("EDGE_ENROLL", "")
    if not token:
        raise ExportError("EDGE_ENROLL is required to build Edge")
    if _EDGE_ENROLL_TOKEN_RE.fullmatch(token) is None or token == EDGE_TOKEN_PLACEHOLDER:
        raise ExportError("EDGE_ENROLL must be a valid non-placeholder Edge enrollment token")
    if from_env:
        info = load_site_from_env(center_version)
    elif center_info is None:
        # Explicit CI-only mode, using the public example address and certificate.
        info = CenterInfo(
            center_id="01ARZ3NDEKTSV4RRFFQ69G5FAV",
            edge_ws_url="wss://center.example.com/ws/v1/edge",
            edge_enroll_url="https://center.example.com/api/v1/edge/enroll",
            ca_pem=(ROOT / "ops/packaging/certs/coglink-center-ca.crt").read_text(encoding="utf-8"),
        )
    else:
        info = _load_center_info(center_info, center_version)
    name = edge_name.strip()
    if not name:
        raise ExportError("--edge-name 必须是非空字符串")
    config = _render_edge_config(info, edge_name=name, platform=platform, token=token)
    return (info.center_id, platform, version, variant, base64.b64encode(config.encode()).decode())


def read_embedded_config(
    binary: Path, *, platform: str, version: str, variant: str,
    center_id: str | None = None, require_putty: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Inspect the packaged constant without running the target executable."""
    from PyInstaller.archive.readers import ArchiveReadError, CArchiveReader

    _validate_binary(binary, platform)
    if b"edge_enroll-" in binary.read_bytes():
        raise ExportError("Edge 二进制包含明文注册令牌前缀")
    try:
        archive = CArchiveReader(str(binary))
        code = marshal.loads(archive.extract(EDGE_CONFIG_HOOK))
        if not isinstance(code, CodeType):
            raise ValueError
        [metadata] = [
            value for value in code.co_consts
            if isinstance(value, tuple) and len(value) == 5
            and all(isinstance(item, str) for item in value)
        ]
        embedded_id, target, built_version, built_variant, encoded = metadata
        config = yaml.safe_load(base64.b64decode(encoded, validate=True).decode())
    except (ArchiveReadError, KeyError, OSError, ValueError, TypeError, EOFError, yaml.YAMLError):
        raise ExportError("Edge 二进制缺少有效的内嵌配置常量") from None

    if (target, built_version, built_variant) != (platform, version, variant):
        raise ExportError("Edge 内嵌平台、版本或入口类型与交付要求不符")
    if _ULID_RE.fullmatch(embedded_id) is None or (
        center_id is not None and embedded_id != center_id.upper()
    ):
        raise ExportError("Edge 内嵌站点 ID 与目标站点不符")
    if any(name.replace("\\", "/").rsplit("/", 1)[-1] == "edge.yaml" for name in archive.toc):
        raise ExportError("Edge 归档不得内嵌独立的 edge.yaml 文件")
    if require_putty and not {f"putty/{name}" for name in PUTTY_FILES} <= {
        name.replace("\\", "/") for name in archive.toc
    }:
        raise ExportError("Windows Edge 二进制缺少 PuTTY 或许可证")
    document = _require_mapping(config, "Edge 内嵌配置")
    tokens = _require_mapping(document.get("tokens"), "Edge 内嵌配置 tokens")
    token = tokens.get("edge_token")
    if not isinstance(token, str) or (
        _EDGE_ENROLL_TOKEN_RE.fullmatch(token) is None or token == EDGE_TOKEN_PLACEHOLDER
    ):
        raise ExportError("Edge 内嵌配置缺少有效注册令牌")
    return embedded_id, _require_mapping(document.get("center"), "Edge 内嵌配置 center")


def export_edge(
    *, version: str, platform: str, binary: Path, out: Path,
    center_id: str | None = None, force: bool = False, windows_variant: str | None = None,
) -> Path:
    """Validate the onefile and write a ZIP containing only that executable."""
    version = _validate_version(version)
    if platform not in PLATFORMS:
        raise ExportError(f"不支持的平台：{platform}")
    if windows_variant is not None and (
        platform != PLATFORM_WINDOWS or windows_variant not in {"gui", "console"}
    ):
        raise ExportError("--windows-variant 仅支持 Windows 的 gui 或 console")
    variant = windows_variant or ("gui" if platform == PLATFORM_WINDOWS else "")
    binary = binary.expanduser()
    read_embedded_config(
        binary, platform=platform, version=version, variant=variant,
        center_id=center_id, require_putty=platform == PLATFORM_WINDOWS,
    )
    name = (
        WINDOWS_CONSOLE_BINARY
        if variant == "console"
        else _PLATFORM_SETTINGS[platform]["binary"]
    )
    stem = f"CogLink-Edge-{version}-{platform}"
    if variant == "console":
        stem += "-console"
    out = out.expanduser()
    out.mkdir(parents=True, exist_ok=True)
    final = out / f"{stem}.zip"
    with tempfile.TemporaryDirectory(prefix=".coglink-edge-", dir=out) as temporary:
        archive = Path(temporary) / final.name
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
            entry = zipfile.ZipInfo(f"{stem}/{name}")
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.create_system = 3
            entry.external_attr = (stat.S_IFREG | 0o755) << 16
            with binary.open("rb") as source, bundle.open(entry, "w") as destination:
                shutil.copyfileobj(source, destination)
        if force:
            archive.replace(final)
        else:
            try:
                os.link(archive, final)
            except FileExistsError:
                raise ExportError(f"输出文件已存在；如需覆盖请加 --force：{final}") from None
    return final


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导出 v2 Edge 单文件包")
    parser.add_argument("--version", required=True)
    parser.add_argument("--platform", choices=PLATFORMS, required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--center-id")
    parser.add_argument("--windows-variant", choices=("gui", "console"))
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    try:
        archive = export_edge(**vars(args))
    except (ExportError, OSError) as exc:
        print(f"xx {exc}", file=sys.stderr)
        return 1
    print(f"edge: {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
