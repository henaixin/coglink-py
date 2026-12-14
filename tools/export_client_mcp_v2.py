#!/usr/bin/env python3
"""Export a v2 Client MCP package for one platform.

Contract: `docs/delivery/package-contract-v2.md` §2, §3.3, §5.1, §6, §7, §10.

The tool takes a prebuilt client binary; it never builds or cross-compiles one.
It renders `config/client.yaml` with a reserved Center hostname and a public CA and writes:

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
from pathlib import Path
from typing import Final

import yaml

from coglink.client.enroll import ENROLL_PLACEHOLDER
from coglink.common.time import utc_now_rfc3339
from coglink.protocol.routes import WS_CLIENT_PATH

ROOT: Final = Path(__file__).resolve().parents[1]
DEFAULT_CA_FILE: Final = ROOT / "ops/packaging/certs/coglink-center-ca.crt"
CENTER_HOST: Final = "center.example.invalid"
PACKAGE_SCHEMA: Final = "coglink.package/v2"
PLATFORM_LINUX: Final = "linux-x86_64"
PLATFORM_WINDOWS: Final = "windows-x86_64"
PLATFORMS: Final = (PLATFORM_LINUX, PLATFORM_WINDOWS)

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


def validate_center_id(value: str) -> str:
    center_id = value.strip()
    if _ULID_RE.fullmatch(center_id.upper()) is None:
        raise ExportError("center_id 必须是 26 字符 ULID")
    return center_id


def _validate_version(value: str) -> str:
    version = value.strip()
    if not version or _VERSION_RE.fullmatch(version) is None or ".." in version:
        raise ExportError(f"版本号不合法：{value!r}")
    return version


def load_public_ca(path: Path) -> str:
    value = _read_text(path.expanduser(), "CA 文件")
    if _PEM_CERT_RE.search(value) is None:
        raise ExportError("CA 文件缺少 PEM CERTIFICATE 块")
    if any(marker in value for marker in _PRIVATE_KEY_MARKERS):
        raise ExportError("CA 文件不得包含私钥")
    return value.rstrip("\n") + "\n"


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


def _render_client_yaml(ca_pem: str, *, platform: str) -> str:
    paths = _PLATFORM_PATHS[platform]
    payload: dict[str, object] = {
        "version": 1,
        "client": {"id": ENROLL_PLACEHOLDER, "name": ENROLL_PLACEHOLDER},
        "center": {
            "ws_url": f"wss://{CENTER_HOST}{WS_CLIENT_PATH}",
            "api_url": f"https://{CENTER_HOST}/api/v1",
            "tls_verify": True,
            "ca_pem": ca_pem,
            "connect_timeout_ms": 10000,
            "reconnect_min_ms": 1000,
            "reconnect_max_ms": 60000,
        },
        "credentials": {"token_store": "inline", "token": ""},
        "knowledge": {
            "node_id": ENROLL_PLACEHOLDER,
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
    if relative == "config/client.yaml":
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
    package: Path, *, center_id: str, version: str, platform: str
) -> None:
    payload = {
        "schema": PACKAGE_SCHEMA,
        "component": "client-mcp",
        "version": version,
        "center_id": center_id,
        "api_version": "v1",
        "platform": platform,
        "built_at": utc_now_rfc3339(),
        "commit": _commit(),
        "reproducible": False,
        "secrets": {"embedded": False, "rotation": "enrollment"},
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


def _build_package(
    package: Path,
    *,
    ca_pem: str,
    center_id: str,
    platform: str,
    binary: Path,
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
    _write_private(config_target, _render_client_yaml(ca_pem, platform=platform))

    cert_target = package / "certs" / "coglink-center-ca.crt"
    cert_target.parent.mkdir(parents=True)
    _write_text(cert_target, ca_pem, 0o644)

    _write_manifest(package, center_id=center_id, version=version, platform=platform)
    _write_checksums(package)
    _assert_exact_tree(
        package,
        {
            binary_relative,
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
    center_id: str,
    ca_file: Path = DEFAULT_CA_FILE,
    version: str,
    platform: str,
    binary: Path,
    out: Path,
    client_name: str = "client",
    force: bool = False,
    enrollment_template: bool = False,
) -> Path:
    """Build a client MCP enrollment archive and return its path.

    `client_name` and `enrollment_template` remain accepted for existing callers.
    The center assigns the client name when issuing the enrollment code.
    """
    version = _validate_version(version)
    if platform not in PLATFORMS:
        raise ExportError(f"不支持的平台：{platform}")
    center_id = validate_center_id(center_id)
    ca_pem = load_public_ca(ca_file)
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
            center_id=center_id,
            ca_pem=ca_pem,
            platform=platform,
            binary=binary,
            version=version,
        )
        for path in _files_under(package):
            if _SECRET_PATTERN.search(path.read_bytes()):
                raise ExportError(f"包内不得包含令牌或私钥：{path.relative_to(package)}")
        archive = _zip_package(package, staging / final.name, platform)
        if final.exists() or final.is_symlink():
            _remove_existing(final)
        shutil.move(str(archive), str(final))
    return final


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导出 v2 Client MCP 包")
    parser.add_argument("--center-id", required=True, help="发布清单的站点 ULID")
    parser.add_argument("--ca-file", type=Path, default=DEFAULT_CA_FILE)
    parser.add_argument("--version", required=True)
    parser.add_argument("--platform", choices=PLATFORMS, required=True)
    parser.add_argument("--binary", type=Path, required=True, help="预编译的 client 可执行文件")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--client-name", default="client", help="兼容参数，名称由登记码决定")
    parser.add_argument("--force", action="store_true", help="允许覆盖已有输出文件")
    parser.add_argument(
        "--enrollment-template",
        action="store_true",
        help="兼容参数，默认生成一次性登记码模板包",
    )
    args = parser.parse_args(argv)

    try:
        archive = export_client_mcp(
            center_id=args.center_id,
            ca_file=args.ca_file,
            version=args.version,
            platform=args.platform,
            binary=args.binary,
            out=args.out,
            client_name=args.client_name,
            force=args.force,
            enrollment_template=args.enrollment_template,
        )
    except ExportError as exc:
        print(f"xx {exc}", file=sys.stderr)
        return 1
    print(f"client-mcp: {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
