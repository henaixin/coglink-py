#!/usr/bin/env python3
"""Assemble a sender-side CogLink client kit from v2 MCP and Skill packages.

The kit contains the two input zips, an install document, ``KIT-INFO.txt`` and
``KIT-SHA256SUMS``. The zips are copied byte-for-byte and are never extracted.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import uuid
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

ROOT: Final = Path(__file__).resolve().parents[1]
DEFAULT_INSTALL_DOC: Final = ROOT / "docs" / "deployment" / "agent-client-install.md"

PACKAGE_SCHEMA: Final = "coglink.package/v2"
MCP_PLATFORMS: Final = frozenset({"linux-x86_64", "windows-x86_64", "macos-arm64"})
RESERVED_NAMES: Final = frozenset({"KIT-INFO.txt", "KIT-SHA256SUMS"})

_CHUNK_SIZE: Final = 1024 * 1024
_MAX_MANIFEST_BYTES: Final = 4 * 1024 * 1024
_SITE_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_VERSION_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
_ULID_RE: Final = re.compile(r"[0-7][0-9A-HJKMNP-TV-Z]{25}")
_DRIVE_RE: Final = re.compile(r"^[A-Za-z]:")


class KitError(RuntimeError):
    """An input, archive, manifest, or output path violates the kit contract."""


@dataclass(frozen=True)
class KitResult:
    out: Path
    mcp: Path
    skill: Path
    install_doc: Path
    site: str
    center_id: str
    public_url: str
    version: str
    platform: str
    mcp_size: int
    skill_size: int


def _require_mapping(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise KitError(f"{label}必须是映射")
    return value


def _require_text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise KitError(f"{label}必须是非空字符串")
    return value.strip()


def _validate_site(value: str) -> str:
    site = value.strip()
    if _SITE_RE.fullmatch(site) is None:
        raise KitError("site 只允许字母、数字、点、下划线和连字符，且必须以字母或数字开头")
    return site


def _validate_version(value: str) -> str:
    version = value.strip()
    if not version or _VERSION_RE.fullmatch(version) is None or ".." in version:
        raise KitError("version 不合法")
    return version


def _validate_center_id(value: str) -> str:
    center_id = value.strip().upper()
    if _ULID_RE.fullmatch(center_id) is None:
        raise KitError("center_id 必须是 26 字符 ULID")
    return center_id


def _validate_public_url(value: str) -> str:
    url = value.strip()
    if not url or any(char.isspace() or ord(char) < 32 for char in url) or "\\" in url:
        raise KitError("public_url 必须是无空白的绝对 https URL")
    try:
        split = urlsplit(url)
        _ = split.port
    except ValueError:
        raise KitError("public_url 端口无效") from None
    if split.scheme != "https" or not split.netloc or split.hostname is None:
        raise KitError("public_url 必须是绝对 https URL")
    if split.username is not None or split.password is not None:
        raise KitError("public_url 不得包含用户名或密码")
    if split.query or split.fragment:
        raise KitError("public_url 不得包含 query 或 fragment")
    if split.path not in {"", "/"}:
        raise KitError("public_url 不得包含路径")
    return url


def _validate_source_file(path: Path, label: str) -> Path:
    source = path.expanduser()
    if "\x00" in str(source):
        raise KitError(f"{label}路径不合法")
    if not source.is_file():
        raise KitError(f"{label}不存在或不是普通文件：{source}")
    name = source.name
    if (
        not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or any(ord(char) < 32 for char in name)
    ):
        raise KitError(f"{label}文件名不合法")
    return source


def _validate_out_path(out: Path) -> Path:
    target = out.expanduser()
    if not str(target).strip() or target.name in {"", ".", ".."}:
        raise KitError("--out 必须指向可替换的具体目录")
    try:
        resolved = target.resolve(strict=False)
    except OSError as exc:
        raise KitError(f"--out 路径无法解析：{exc.strerror or exc}") from None
    if resolved == Path(resolved.anchor):
        raise KitError("--out 不能是文件系统根目录")
    if target.is_symlink():
        raise KitError("--out 不能是符号链接")
    if target.exists() and not target.is_dir():
        raise KitError("--out 已存在且不是目录")
    return target


def _validate_collisions(mcp: Path, skill: Path, install_doc: Path) -> None:
    names = [mcp.name, skill.name, install_doc.name]
    if len(set(names)) != len(names):
        raise KitError("输入文件名重复，无法放入同一个 kit")
    if RESERVED_NAMES.intersection(names):
        raise KitError("输入文件名与 kit 元数据文件冲突")


def _validate_zip_entry(info: zipfile.ZipInfo) -> None:
    name = info.filename
    if not name or "\x00" in name or any(ord(char) < 32 for char in name):
        raise KitError("zip 含空名称、NUL 或控制字符")
    if name.startswith(("/", "\\")) or "\\" in name or _DRIVE_RE.match(name):
        raise KitError("zip 含绝对路径或反斜杠路径")
    core = name[:-1] if name.endswith("/") else name
    if not core:
        raise KitError("zip 含非法空条目")
    parts = core.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise KitError("zip 条目含路径穿越")
    mode = info.external_attr >> 16
    if stat.S_ISLNK(mode):
        raise KitError(f"zip 条目不得是符号链接：{name}")
    if info.flag_bits & 0x1:
        raise KitError(f"zip 条目不得加密：{name}")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise KitError(f"manifest.json 含重复字段：{key}")
        result[key] = value
    return result


def _read_manifest(path: Path, label: str) -> dict[str, Any]:
    try:
        with zipfile.ZipFile(path) as bundle:
            infos = bundle.infolist()
            if not infos:
                raise KitError(f"{label} zip 为空")
            for info in infos:
                _validate_zip_entry(info)

            names = [info.filename for info in infos]
            if len(names) != len(set(names)):
                raise KitError(f"{label} zip 含重复条目")
            roots = {name.split("/", 1)[0] for name in names}
            if len(roots) != 1:
                raise KitError(f"{label} zip 必须只有一个顶层目录")
            root = next(iter(roots))
            expected_manifest = f"{root}/manifest.json"
            manifests = [
                info
                for info in infos
                if not info.is_dir()
                and info.filename.rsplit("/", 1)[-1] == "manifest.json"
            ]
            if not manifests:
                raise KitError(f"{label} zip 缺少顶层 manifest.json")
            if len(manifests) != 1:
                raise KitError(f"{label} zip 含多个 manifest.json")
            manifest_info = manifests[0]
            if manifest_info.filename != expected_manifest:
                raise KitError(f"{label} zip 的 manifest.json 必须位于顶层目录")
            if manifest_info.file_size > _MAX_MANIFEST_BYTES:
                raise KitError(f"{label} manifest.json 过大")
            with bundle.open(manifest_info) as handle:
                raw = handle.read(_MAX_MANIFEST_BYTES + 1)
    except KitError:
        raise
    except (
        OSError,
        RuntimeError,
        ValueError,
        NotImplementedError,
        zipfile.LargeZipFile,
        zlib.error,
    ) as exc:
        raise KitError(f"无法读取 {label} zip：{exc}") from None
    except zipfile.BadZipFile:
        raise KitError(f"{label} 不是有效的 zip") from None

    if len(raw) > _MAX_MANIFEST_BYTES:
        raise KitError(f"{label} manifest.json 过大")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise KitError(f"{label} manifest.json 不是 UTF-8") from None
    try:
        loaded = json.loads(text, object_pairs_hook=_unique_object)
    except json.JSONDecodeError:
        raise KitError(f"{label} manifest.json 不是有效 JSON") from None
    return _require_mapping(loaded, f"{label} manifest.json")


def _validate_mcp_manifest(
    manifest: dict[str, Any], *, version: str, center_id: str
) -> str:
    if manifest.get("schema") != PACKAGE_SCHEMA:
        raise KitError(f"MCP manifest schema 必须是 {PACKAGE_SCHEMA}")
    if manifest.get("component") != "client-mcp":
        raise KitError("MCP manifest component 必须是 client-mcp")
    if _require_text(manifest.get("version"), "MCP manifest version") != version:
        raise KitError("MCP manifest version 与 --version 不一致")
    manifest_center = _validate_center_id(
        _require_text(manifest.get("center_id"), "MCP manifest center_id")
    )
    if manifest_center != center_id:
        raise KitError("MCP manifest center_id 与 --center-id 不一致")
    platform = _require_text(manifest.get("platform"), "MCP manifest platform")
    if platform not in MCP_PLATFORMS:
        raise KitError(f"MCP manifest platform 必须是 {' / '.join(sorted(MCP_PLATFORMS))}")
    secrets = _require_mapping(manifest.get("secrets"), "MCP manifest secrets")
    if secrets.get("embedded") is not False:
        raise KitError("MCP manifest secrets.embedded 必须为 false")
    if secrets.get("rotation") != "enrollment":
        raise KitError("MCP manifest secrets.rotation 必须是 enrollment")
    return platform


def _validate_skill_manifest(
    manifest: dict[str, Any], *, version: str, center_id: str
) -> None:
    if manifest.get("schema") != PACKAGE_SCHEMA:
        raise KitError(f"Skill manifest schema 必须是 {PACKAGE_SCHEMA}")
    if manifest.get("component") != "client-skill":
        raise KitError("Skill manifest component 必须是 client-skill")
    if _require_text(manifest.get("version"), "Skill manifest version") != version:
        raise KitError("Skill manifest version 与 --version 不一致")
    manifest_center = _validate_center_id(
        _require_text(manifest.get("center_id"), "Skill manifest center_id")
    )
    if manifest_center != center_id:
        raise KitError("Skill manifest center_id 与 --center-id 不一致")
    secrets = _require_mapping(manifest.get("secrets"), "Skill manifest secrets")
    if secrets.get("embedded") is not False:
        raise KitError("Skill manifest secrets.embedded 必须为 false")


def _copy_and_hash(source: Path, destination: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with source.open("rb") as source_handle, destination.open("xb") as destination_handle:
        for chunk in iter(lambda: source_handle.read(_CHUNK_SIZE), b""):
            digest.update(chunk)
            destination_handle.write(chunk)
            size += len(chunk)
    destination.chmod(0o644)
    return digest.hexdigest(), size


def _write_text(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="\n")
    path.chmod(0o644)


def _check_existing_target(target: Path, *, force: bool) -> None:
    if not target.exists():
        return
    if target.is_symlink():
        raise KitError("--out 不能是符号链接")
    if not target.is_dir():
        raise KitError("--out 已存在且不是目录")
    try:
        non_empty = next(target.iterdir(), None) is not None
    except OSError as exc:
        raise KitError(f"无法读取 --out：{exc.strerror or exc}") from None
    if non_empty and not force:
        raise KitError("--out 已存在且非空；如需替换请加 --force")


def _commit_staging(staging: Path, target: Path, *, force: bool) -> None:
    _check_existing_target(target, force=force)
    backup: Path | None = None
    if target.exists():
        backup = target.with_name(f".{target.name}.backup-{uuid.uuid4().hex}")
        os.replace(target, backup)
    try:
        os.replace(staging, target)
    except BaseException:
        if backup is not None and not target.exists():
            os.replace(backup, target)
        raise
    if backup is not None:
        shutil.rmtree(backup, ignore_errors=True)


def make_client_kit(
    *,
    mcp: Path,
    skill: Path,
    site: str,
    center_id: str,
    public_url: str,
    version: str,
    out: Path,
    install_doc: Path = DEFAULT_INSTALL_DOC,
    force: bool = False,
) -> KitResult:
    """Build a client kit and return the committed paths and package metadata."""
    normalized_site = _validate_site(site)
    normalized_version = _validate_version(version)
    normalized_center = _validate_center_id(center_id)
    normalized_url = _validate_public_url(public_url)

    mcp_source = _validate_source_file(mcp, "--mcp")
    skill_source = _validate_source_file(skill, "--skill")
    install_source = _validate_source_file(install_doc, "--install-doc")
    _validate_collisions(mcp_source, skill_source, install_source)

    mcp_manifest = _read_manifest(mcp_source, "MCP")
    platform = _validate_mcp_manifest(
        mcp_manifest, version=normalized_version, center_id=normalized_center
    )
    skill_manifest = _read_manifest(skill_source, "Skill")
    _validate_skill_manifest(
        skill_manifest, version=normalized_version, center_id=normalized_center
    )

    target = _validate_out_path(out)
    _check_existing_target(target, force=force)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise KitError(f"无法创建 --out 父目录：{exc.strerror or exc}") from None
    if not target.parent.is_dir():
        raise KitError("--out 的父路径不是目录")

    staging = Path(
        tempfile.mkdtemp(prefix=f".{target.name}.tmp-", dir=target.parent)
    )
    try:
        mcp_digest, mcp_size = _copy_and_hash(mcp_source, staging / mcp_source.name)
        skill_digest, skill_size = _copy_and_hash(
            skill_source, staging / skill_source.name
        )
        _copy_and_hash(install_source, staging / install_source.name)

        info_text = (
            f"site={normalized_site}\n"
            f"center_id={normalized_center}\n"
            f"public_url={normalized_url}\n"
            f"version={normalized_version}\n"
        )
        _write_text(staging / "KIT-INFO.txt", info_text)

        checksum_entries = sorted(
            (
                (mcp_source.name, mcp_digest),
                (skill_source.name, skill_digest),
            )
        )
        checksum_text = "".join(
            f"{digest}  {name}\n" for name, digest in checksum_entries
        )
        _write_text(staging / "KIT-SHA256SUMS", checksum_text)

        staging.chmod(0o755)
        _commit_staging(staging, target, force=force)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    return KitResult(
        out=target,
        mcp=target / mcp_source.name,
        skill=target / skill_source.name,
        install_doc=target / install_source.name,
        site=normalized_site,
        center_id=normalized_center,
        public_url=normalized_url,
        version=normalized_version,
        platform=platform,
        mcp_size=mcp_size,
        skill_size=skill_size,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="生成发送方 CogLink client kit")
    parser.add_argument("--mcp", type=Path, required=True, help="Client MCP zip")
    parser.add_argument("--skill", type=Path, required=True, help="Client Skill zip")
    parser.add_argument("--site", required=True, help="站点名，例如 site-a")
    parser.add_argument("--center-id", required=True, help="26 字符 ULID")
    parser.add_argument(
        "--public-url", required=True, help="https://host[:port]，不带路径/query/fragment"
    )
    parser.add_argument("--version", required=True, help="例如 1.4.1")
    parser.add_argument("--out", type=Path, required=True, help="kit 输出目录")
    parser.add_argument(
        "--install-doc",
        type=Path,
        default=DEFAULT_INSTALL_DOC,
        help="安装文档（默认 docs/deployment/agent-client-install.md）",
    )
    parser.add_argument("--force", action="store_true", help="允许替换已有非空输出目录")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        result = make_client_kit(
            mcp=args.mcp,
            skill=args.skill,
            site=args.site,
            center_id=args.center_id,
            public_url=args.public_url,
            version=args.version,
            out=args.out,
            install_doc=args.install_doc,
            force=args.force,
        )
    except (KitError, OSError) as exc:
        print(f"xx {exc}", file=sys.stderr)
        return 1

    print(f"kit: {result.out}")
    print(f"  site: {result.site}")
    print(f"  center_id: {result.center_id}")
    print(f"  version: {result.version}")
    print(f"  platform: {result.platform}")
    print(f"  mcp: {result.mcp} ({result.mcp_size} bytes)")
    print(f"  skill: {result.skill} ({result.skill_size} bytes)")
    print(f"  install_doc: {result.install_doc}")
    print(f"  info: {result.out / 'KIT-INFO.txt'}")
    print(f"  sums: {result.out / 'KIT-SHA256SUMS'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
