#!/usr/bin/env python3
"""Export a v2 Client MCP package for one center and one platform.

Contract: `docs/delivery/package-contract-v2.md` §2, §3.3, §5.1, §6, §7, §10.

The tool takes a prebuilt client binary; it never builds or cross-compiles one.
It renders `config/client.yaml` from `center-info.yaml` and writes:

    CogLink-Client-MCP-<version>-<platform>.zip
    └── CogLink-Client-MCP-<version>-<platform>/
        ├── bin/coglink-client[.exe]
        ├── config/client.yaml
        ├── certs/coglink-center-ca.crt
        ├── manifest.json
        └── SHA256SUMS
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

from coglink.common.time import utc_now_rfc3339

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
PLATFORM_WINDOWS: Final = "windows-x86_64"
PLATFORMS: Final = (PLATFORM_LINUX, PLATFORM_WINDOWS)
ENROLL_PLACEHOLDER: Final = "__enroll__"

_ULID_RE: Final = re.compile(r"[0-7][0-9A-HJKMNP-TV-Z]{25}")
_VERSION_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
_PEM_CERT_RE: Final = re.compile(
    r"-----BEGIN CERTIFICATE-----\s*(?P<body>.+?)\s*-----END CERTIFICATE-----",
    re.DOTALL,
)
_PRIVATE_KEY_MARKERS: Final = (
    "-----BEGIN PRIVATE KEY-----",
    "-----BEGIN RSA PRIVATE KEY-----",
    "-----BEGIN EC PRIVATE KEY-----",
)
_SECRET_PATTERN: Final = re.compile(
    rb"edge_enroll-|admin-[0-9a-f]{32}|client(?:_enroll)?-[0-9a-f]{32}|client_token|"
    rb"-----BEGIN [^\r\n]*PRIVATE KEY-----"
)

_PLATFORM_PATHS: Final = {
    PLATFORM_LINUX: {
        "binary": "bin/coglink-client",
        "workspace": "~/.local/state/coglink/workspace",
        "state_dir": "~/.local/state/coglink",
        "log": "~/.local/state/coglink/logs/client.log",
    },
    PLATFORM_WINDOWS: {
        "binary": "bin/coglink-client.exe",
        "workspace": "~/AppData/Local/CogLink/workspace",
        "state_dir": "~/AppData/Local/CogLink",
        "log": "~/AppData/Local/CogLink/logs/client.log",
    },
}


class ExportError(RuntimeError):
    """An input or resulting package violates the v2 client MCP contract."""


@dataclass(frozen=True)
class CenterInfo:
    center_id: str
    version: str
    api_version: str
    template: str | None
    public_url: str
    client_ws_url: str
    api_url: str
    ca_pem: str
    client_id: str
    client_token: str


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


def _validate_ws_url(value: str) -> str:
    url = value.strip()
    if not url or any(char.isspace() for char in url):
        raise ExportError("center-info.server.client_ws_url 必须是非空绝对 wss URL")
    try:
        split = urlsplit(url)
        _ = split.port
    except ValueError:
        raise ExportError("center-info.server.client_ws_url 端口无效") from None
    if split.scheme != "wss" or not split.netloc:
        raise ExportError("center-info.server.client_ws_url 必须是绝对 wss URL")
    return url


def _canonical_pem(value: str) -> str:
    if _PEM_CERT_RE.search(value) is None:
        raise ExportError("center-info.tls.ca_pem 缺少 PEM CERTIFICATE 块")
    if any(marker in value for marker in _PRIVATE_KEY_MARKERS):
        raise ExportError("center-info.tls.ca_pem 不得包含私钥")
    return value.rstrip("\n") + "\n"


def _load_center_info(
    path: Path, version: str, *, enrollment_template: bool, require_token_free: bool = False
) -> CenterInfo:
    text = _read_text(path.expanduser(), "center-info.yaml")
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError:
        raise ExportError(f"center-info.yaml 解析失败：{path}") from None
    data = _require_mapping(loaded, TEMPLATE_FILENAME)
    template = package_template(data) if data.get("tokens") == TOKEN_TEMPLATE else None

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
    client_ws_url = _validate_ws_url(
        _require_text(server.get("client_ws_url"), "server.client_ws_url")
    )
    api_url = _validate_https_url(
        _require_text(server.get("api_url"), "server.api_url"), "server.api_url"
    )

    tls = _require_mapping(data.get("tls"), "center-info.tls")
    if tls.get("verify") is not True:
        raise ExportError("center-info.tls.verify 必须为 true")
    ca_pem = _canonical_pem(_require_text(tls.get("ca_pem"), "center-info.tls.ca_pem"))

    tokens = _require_mapping(data.get("tokens"), "center-info.tokens")
    if require_token_free and template is None and tokens.keys() != {"client_id"}:
        raise ExportError(
            "center-info.tokens 必须只包含 client_id；"
            "请改用 CENTER_INFO_PUBLIC_B64（client）与 EDGE_ENROLL_B64（edge）"
        )
    client_id = (
        ENROLL_PLACEHOLDER if enrollment_template and template is not None
        else _require_text(tokens.get("client_id"), "center-info.tokens.client_id")
    )
    client_token = ""
    if not enrollment_template:
        client_token = _require_text(tokens.get("client_token"), "center-info.tokens.client_token")
    return CenterInfo(
        center_id=center_id,
        version=info_version,
        api_version=api_version,
        template=template,
        public_url=public_url,
        client_ws_url=client_ws_url,
        api_url=api_url,
        ca_pem=ca_pem,
        client_id=client_id,
        client_token=client_token,
    )


def _validate_binary(binary: Path, platform: str) -> None:
    path = binary.expanduser()
    if not path.is_file():
        raise ExportError(f"Client MCP 二进制不存在：{path}")
    if path.stat().st_size == 0:
        raise ExportError(f"Client MCP 二进制为空：{path}")
    try:
        with path.open("rb") as handle:
            magic = handle.read(4)
    except OSError as exc:
        raise ExportError(f"无法读取 Client MCP 二进制：{path}（{exc.strerror or exc}）") from None
    if platform == PLATFORM_LINUX and magic[:4] != b"\x7fELF":
        raise ExportError("linux-x86_64 包需要 ELF 二进制")
    if platform == PLATFORM_WINDOWS and magic[:2] != b"MZ":
        raise ExportError("windows-x86_64 包需要 PE/MZ 二进制")


def _render_client_yaml(
    info: CenterInfo,
    *,
    client_name: str,
    platform: str,
    enrollment_template: bool,
) -> str:
    paths = _PLATFORM_PATHS[platform]
    if enrollment_template:
        client = {"id": ENROLL_PLACEHOLDER, "name": ENROLL_PLACEHOLDER}
        node_id = ENROLL_PLACEHOLDER
        credentials = {"token_store": "inline", "token": ""}
    else:
        client = {"id": info.client_id, "name": client_name}
        node_id = info.client_id
        credentials = {"token_store": "inline", "token": info.client_token}
    payload: dict[str, object] = {
        "version": 1,
        "client": client,
        "center": {
            "ws_url": info.client_ws_url,
            "api_url": info.api_url,
            "tls_verify": True,
            "ca_pem": info.ca_pem,
            "connect_timeout_ms": 10000,
            "reconnect_min_ms": 1000,
            "reconnect_max_ms": 60000,
        },
        "credentials": credentials,
        "knowledge": {
            "node_id": node_id,
            "workspace": paths["workspace"],
            "state_dir": paths["state_dir"],
            "ignore_file": ".coglinkignore",
            "version_check_timeout_ms": 5000,
            "download_timeout_ms": 60000,
            "max_bundle_mb": 200,
            "max_file_mb": 5,
        },
        "tasks": {
            "heartbeat_interval_ms": 30000,
            "deadline_ms": 1800000,
            "stale_ttl_ms": 65000,
        },
        "serial": {"allow": [], "max_read_bytes": 65536},
        "logging": {"level": "info", "file": paths["log"]},
    }
    return yaml.dump(
        payload,
        Dumper=_BlockDumper,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )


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


def _package_mode(relative: str, platform: str) -> int:
    """Contract modes independent of host filesystem chmod semantics."""
    if relative == _PLATFORM_PATHS[platform]["binary"]:
        return 0o755
    if relative in {"config/client.yaml", TEMPLATE_FILENAME}:
        return 0o600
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
    package: Path, *, info: CenterInfo, version: str, platform: str, enrollment_template: bool
) -> None:
    payload = {
        "schema": PACKAGE_SCHEMA,
        "component": "client-mcp",
        "version": version,
        "center_id": info.center_id,
        "api_version": info.api_version,
        "platform": platform,
        "built_at": utc_now_rfc3339(),
        "commit": _commit(),
        "reproducible": False,
        "secrets": (
            {"embedded": False, "rotation": "enrollment"}
            if enrollment_template
            else {"embedded": True, "rotation": "edit-yaml"}
        ),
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


def _assert_no_private_keys(package: Path) -> None:
    for path in _files_under(package):
        if path.suffix.lower() not in {".yaml", ".crt", ".json", ".txt", ".md"}:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if any(marker in text for marker in _PRIVATE_KEY_MARKERS):
            relative = path.relative_to(package).as_posix()
            raise ExportError(f"包内不得包含私钥：{relative}")


def _build_package(
    package: Path,
    *,
    info: CenterInfo,
    platform: str,
    binary: Path,
    client_name: str,
    enrollment_template: bool,
    version: str,
) -> None:
    paths = _PLATFORM_PATHS[platform]
    binary_relative = paths["binary"]
    binary_target = package / binary_relative
    binary_target.parent.mkdir(parents=True)
    shutil.copyfile(binary.expanduser(), binary_target)
    binary_target.chmod(0o755)

    config_target = package / "config" / "client.yaml"
    config_target.parent.mkdir(parents=True)
    _write_private(
        config_target,
        _render_client_yaml(
            info,
            client_name=client_name,
            platform=platform,
            enrollment_template=enrollment_template,
        ),
    )

    cert_target = package / "certs" / "coglink-center-ca.crt"
    cert_target.parent.mkdir(parents=True)
    _write_text(cert_target, info.ca_pem, 0o644)

    template_paths = set()
    if info.template is not None and info.version == version:
        _write_private(package / TEMPLATE_FILENAME, info.template)
        template_paths.add(TEMPLATE_FILENAME)

    _assert_no_private_keys(package)
    _write_manifest(
        package,
        info=info,
        version=version,
        platform=platform,
        enrollment_template=enrollment_template,
    )
    _write_checksums(package)
    _assert_exact_tree(
        package,
        {
            binary_relative,
            *template_paths,
            "config/client.yaml",
            "certs/coglink-center-ca.crt",
            "manifest.json",
            "SHA256SUMS",
        },
    )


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


def export_client_mcp(
    *,
    center_info: Path,
    version: str,
    center_version: str | None = None,
    platform: str,
    binary: Path,
    out: Path,
    client_name: str = "client",
    force: bool = False,
    enrollment_template: bool = False,
    require_token_free: bool = False,
) -> Path:
    """Build one client MCP zip archive and return its path."""
    if require_token_free and not enrollment_template:
        raise ExportError("--require-token-free 必须与 --enrollment-template 一起使用")
    version = _validate_version(version)
    if platform not in PLATFORMS:
        raise ExportError(f"不支持的平台：{platform}")
    name = client_name.strip()
    if not name:
        raise ExportError("--client-name 必须是非空字符串")
    info = _load_center_info(
        center_info,
        version if center_version is None else _validate_version(center_version),
        enrollment_template=enrollment_template,
        require_token_free=require_token_free,
    )
    _validate_binary(binary, platform)

    destination_root = out.expanduser()
    destination_root.mkdir(parents=True, exist_ok=True)
    stem = f"CogLink-Client-MCP-{version}-{platform}"
    final = destination_root / f"{stem}.zip"
    if (final.exists() or final.is_symlink()) and not force:
        raise ExportError(f"输出文件已存在；如需覆盖请加 --force：{final}")

    with tempfile.TemporaryDirectory(prefix=".coglink-client-mcp-", dir=destination_root) as temp:
        staging = Path(temp)
        package = staging / stem
        _build_package(
            package,
            info=info,
            platform=platform,
            binary=binary,
            client_name=name,
            version=version,
            enrollment_template=enrollment_template,
        )
        if require_token_free:
            for path in _files_under(package):
                if path.name != TEMPLATE_FILENAME and _SECRET_PATTERN.search(path.read_bytes()):
                    raise ExportError(f"包内不得包含令牌或私钥：{path.relative_to(package)}")
        archive = _zip_package(package, staging / final.name, platform)
        if final.exists() or final.is_symlink():
            _remove_existing(final)
        shutil.move(str(archive), str(final))
    return final


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导出 v2 Client MCP 包")
    parser.add_argument("--center-info", type=Path, required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--center-version", help="选定的已部署 center 版本，默认与 --version 相同")
    parser.add_argument("--platform", choices=PLATFORMS, required=True)
    parser.add_argument("--binary", type=Path, required=True, help="预编译的 client 可执行文件")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--client-name", default="client")
    parser.add_argument("--force", action="store_true", help="允许覆盖已有输出文件")
    parser.add_argument("--require-token-free", action="store_true", help="仅接受无令牌的元数据")
    parser.add_argument(
        "--enrollment-template",
        action="store_true",
        help="生成一次性登记码模板包（不嵌入 client_id/client_token）",
    )
    args = parser.parse_args(argv)

    try:
        archive = export_client_mcp(
            center_info=args.center_info,
            version=args.version,
            center_version=args.center_version,
            platform=args.platform,
            binary=args.binary,
            out=args.out,
            client_name=args.client_name,
            force=args.force,
            enrollment_template=args.enrollment_template,
            require_token_free=args.require_token_free,
        )
    except (ExportError, CenterInfoError) as exc:
        print(f"xx {exc}", file=sys.stderr)
        return 1
    print(f"client-mcp: {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
