#!/usr/bin/env python3
"""Export v2 client-skill and admin packages from a center-info.yaml.

Contract: `docs/delivery/package-contract-v2.md` §2, §3.4, §3.5, §5.2, §6, §7, §10.

This tool intentionally does not build or export client MCP / edge binaries.
It writes two deterministic zip archives under `--out`:

    CogLink-Client-Skill-<version>.zip
    └── CogLink-Client-Skill-<version>/
        ├── skills/...
        ├── manifest.json
        └── SHA256SUMS

    CogLink-Admin-<version>.zip
    └── CogLink-Admin-<version>/
        ├── admin.yaml
        ├── skills/coglink-admin/...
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

DEFAULT_CLIENT_SKILLS_SOURCE: Final = ROOT / "ops" / "packaging" / "skills"
DEFAULT_ADMIN_SKILL_SOURCE: Final = ROOT / "ops" / "packaging" / "admin-skill"
PACKAGE_SCHEMA: Final = "coglink.package/v2"
CENTER_INFO_SCHEMA: Final = "coglink.center-info/v1"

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
    rb"\btokens(?:[\"']?\s*:|\.[a-zA-Z_])|"
    rb"-----BEGIN [^\r\n]*PRIVATE KEY-----"
)
_IPV4_RE: Final = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_URL_RE: Final = re.compile(r"https?://", re.IGNORECASE)
_FORBIDDEN_ENV: Final = ("COGLINK_CENTER", "COGLINK_ADMIN_USER", "COGLINK_ADMIN_PASSWORD")
_FORBIDDEN_NAMES: Final = frozenset(
    {
        "center-info.yaml",
        "client.yaml",
        "edge.yaml",
        "credentials.txt",
        "install.sh",
        "install.ps1",
        "start.sh",
        "start.cmd",
        "device.json",
        "install_id",
        "secret_key",
    }
)
_FORBIDDEN_DIRS: Final = frozenset({"openapi", "connect", "prompts", "mcp", "__pycache__", ".git"})
_FORBIDDEN_SUFFIXES: Final = (
    ".exe",
    ".bin",
    ".so",
    ".dll",
    ".dylib",
    ".pyc",
    ".pem",
    ".key",
    ".crt",
    ".log",
    ".jsonl",
)


class ExportError(RuntimeError):
    """An input or resulting package violates the v2 skills contract."""


@dataclass(frozen=True)
class CenterInfo:
    center_id: str
    version: str
    api_version: str
    template: str | None
    public_url: str
    ca_pem: str
    admin_token: str
    token_values: tuple[str, ...]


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


def _validate_https_url(value: str) -> str:
    url = value.strip()
    if not url or any(char.isspace() for char in url):
        raise ExportError("center-info.server.public_url 必须是非空绝对 https URL")
    try:
        split = urlsplit(url)
        _ = split.port
    except ValueError:
        raise ExportError("center-info.server.public_url 端口无效") from None
    if split.scheme != "https" or not split.netloc:
        raise ExportError("center-info.server.public_url 必须是绝对 https URL")
    if split.username is not None or split.password is not None:
        raise ExportError("center-info.server.public_url 不得包含用户名或密码")
    if split.query or split.fragment:
        raise ExportError("center-info.server.public_url 不得包含 query 或 fragment")
    if split.path not in {"", "/"}:
        raise ExportError("center-info.server.public_url 不得包含路径")
    return url


def _canonical_pem(value: str) -> str:
    if _PEM_CERT_RE.search(value) is None:
        raise ExportError("center-info.tls.ca_pem 缺少 PEM CERTIFICATE 块")
    if any(marker in value for marker in _PRIVATE_KEY_MARKERS):
        raise ExportError("center-info.tls.ca_pem 不得包含私钥")
    return value.rstrip("\n") + "\n"


def _load_center_info(
    path: Path,
    version: str,
    *,
    require_admin: bool = True,
    require_token_free: bool = False,
    admin_token_file: Path | None = None,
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

    public_url = ca_pem = ""
    if require_admin or not require_token_free:
        server = _require_mapping(data.get("server"), "center-info.server")
        public_url = _validate_https_url(
            _require_text(server.get("public_url"), "server.public_url")
        )
        tls = _require_mapping(data.get("tls"), "center-info.tls")
        ca_pem = _canonical_pem(_require_text(tls.get("ca_pem"), "center-info.tls.ca_pem"))

    tokens_default = None if require_admin else {}
    tokens = _require_mapping(data.get("tokens", tokens_default), "center-info.tokens")
    if template is None and (require_token_free or admin_token_file is not None):
        if admin_token_file is not None and tokens.keys() != {"client_id"}:
            raise ExportError(
                "center-info.tokens 必须只包含 client_id；"
                "请改用 CENTER_INFO_PUBLIC_B64（client）与 EDGE_ENROLL_B64（edge）"
            )
        if tokens.keys() - {"client_id"}:
            raise ExportError(
                "center-info.tokens 只允许可选的 client_id；"
                "请改用 CENTER_INFO_PUBLIC_B64（client）与 EDGE_ENROLL_B64（edge）"
            )
        if "client_id" in tokens:
            _require_text(tokens.get("client_id"), "center-info.tokens.client_id")
    admin_token = ""
    token_values: list[str] = []
    if admin_token_file is not None:
        if template is not None:
            raise ExportError("占位符模板的 Admin 包不得注入真实令牌")
        lines = _read_text(admin_token_file.expanduser(), "Admin 令牌文件").strip().splitlines()
        if (
            len(lines) != 1
            or re.fullmatch(r"admin-[0-9a-f]{32}", lines[0]) is None
            or lines[0] == "admin-" + "0" * 32
        ):
            raise ExportError("Admin 令牌文件必须包含一行有效的 Admin 令牌")
        admin_token = lines[0]
        token_values.append(admin_token)
    elif require_admin:
        admin_token = _require_text(tokens.get("admin_token"), "center-info.tokens.admin_token")
    for key in ("client_token", "edge_enroll_token", "admin_token"):
        raw = tokens.get(key)
        if isinstance(raw, str) and len(raw.strip()) >= 8:
            token_values.append(raw.strip())
    return CenterInfo(
        center_id=center_id,
        version=info_version,
        api_version=api_version,
        template=template,
        public_url=public_url,
        ca_pem=ca_pem,
        admin_token=admin_token,
        token_values=tuple(token_values),
    )


def _source_files(source: Path) -> list[Path]:
    if not source.is_dir():
        raise ExportError(f"源目录不存在：{source}")
    files: list[Path] = []
    for path in sorted(source.rglob("*")):
        if path.is_symlink():
            raise ExportError(f"源目录不得包含符号链接：{path}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise ExportError(f"源目录包含非普通文件：{path}")
        files.append(path)
    if not files:
        raise ExportError(f"源目录为空：{source}")
    return files


def _read_skill_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise ExportError(f"Skill 源文件必须是 UTF-8 文本：{path}") from None
    except OSError as exc:
        raise ExportError(f"无法读取 Skill 源文件：{path}（{exc.strerror or exc}）") from None


def _assert_safe_text(
    files: list[Path],
    *,
    root: Path,
    token_values: tuple[str, ...],
    allow_certificate: bool,
    forbid_env_and_urls: bool,
) -> None:
    for path in files:
        relative = path.relative_to(root).as_posix()
        text = _read_skill_text(path)
        if "mcpServers" in text:
            raise ExportError(f"Skill 源文件不得包含 MCP 配置：{relative}")
        if any(token in text for token in token_values):
            raise ExportError(f"Skill 源文件包含秘密令牌：{relative}")
        if any(marker in text for marker in _PRIVATE_KEY_MARKERS):
            raise ExportError(f"Skill 源文件包含私钥：{relative}")
        if not allow_certificate and "-----BEGIN CERTIFICATE-----" in text:
            raise ExportError(f"Skill 源文件不得包含 CA：{relative}")
        if forbid_env_and_urls:
            if any(name in text for name in _FORBIDDEN_ENV):
                raise ExportError(f"Admin Skill 不得依赖 COGLINK_ 环境变量：{relative}")
            if _IPV4_RE.search(text):
                raise ExportError(f"Admin Skill 不得写死 IP 地址：{relative}")
            if _URL_RE.search(text):
                raise ExportError(f"Admin Skill 不得写死 URL/域名：{relative}")


def _assert_client_source(source: Path, files: list[Path], token_values: tuple[str, ...]) -> None:
    for path in files:
        relative = path.relative_to(source).as_posix()
        if path.suffix.lower() not in {".md", ".json"}:
            raise ExportError(f"Client Skill 只允许 Markdown/JSON 文档：{relative}")
        if path.name in _FORBIDDEN_NAMES:
            raise ExportError(f"Client Skill 包含禁止文件：{relative}")
        if set(path.relative_to(source).parts[:-1]) & _FORBIDDEN_DIRS:
            raise ExportError(f"Client Skill 包含禁止目录：{relative}")
    _assert_safe_text(
        files,
        root=source,
        token_values=token_values,
        allow_certificate=False,
        forbid_env_and_urls=False,
    )


def _assert_admin_source(source: Path, files: list[Path], token_values: tuple[str, ...]) -> None:
    if not (source / "SKILL.md").is_file():
        raise ExportError(f"Admin Skill 源缺少 SKILL.md：{source}")
    if not (source / "reference" / "api.md").is_file():
        raise ExportError(f"Admin Skill 源缺少 reference/api.md：{source}")
    if "admin.yaml" not in _read_skill_text(source / "SKILL.md"):
        raise ExportError("Admin Skill 的 SKILL.md 必须引用 admin.yaml")
    for path in files:
        relative = path.relative_to(source).as_posix()
        if path.name in _FORBIDDEN_NAMES:
            raise ExportError(f"Admin Skill 包含禁止文件：{relative}")
        if set(path.relative_to(source).parts[:-1]) & _FORBIDDEN_DIRS:
            raise ExportError(f"Admin Skill 包含禁止目录：{relative}")
        if path.suffix.lower() in _FORBIDDEN_SUFFIXES:
            raise ExportError(f"Admin Skill 包含禁止文件类型：{relative}")
    _assert_safe_text(
        files,
        root=source,
        token_values=token_values,
        allow_certificate=False,
        forbid_env_and_urls=True,
    )


def _copy_tree(source: Path, destination: Path, *, admin_scripts: bool) -> None:
    for path in sorted(source.rglob("*")):
        if path.is_dir():
            continue
        relative = path.relative_to(source)
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        mode = 0o755 if admin_scripts and relative.parts[0] == "scripts" else 0o644
        target.chmod(mode)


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
    return [path for path in sorted(root.rglob("*")) if path.is_file()]


def _package_mode(relative: str) -> int:
    """Return the contract mode by package path, independent of host chmod semantics."""
    if relative in {"admin.yaml", TEMPLATE_FILENAME}:
        return 0o600
    if relative in {"manifest.json", "SHA256SUMS"}:
        return 0o644
    if relative.startswith("skills/coglink-admin/scripts/"):
        return 0o755
    if relative.startswith("skills/") and Path(relative).suffix.lower() in {".sh", ".ps1"}:
        return 0o755
    return 0o644


def _manifest_files(package: Path) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    for path in _files_under(package):
        if path.name in {"manifest.json", "SHA256SUMS"}:
            continue
        relative = path.relative_to(package).as_posix()
        mode = _package_mode(relative)
        entries.append(
            {
                "path": relative,
                "size": path.stat().st_size,
                "sha256": _sha256(path),
                "mode": f"{mode:04o}",
            }
        )
    return entries


def _write_manifest(
    package: Path,
    *,
    component: str,
    version: str,
    info: CenterInfo,
    embedded: bool,
    rotation: str,
) -> None:
    payload = {
        "schema": PACKAGE_SCHEMA,
        "component": component,
        "version": version,
        "center_id": info.center_id,
        "api_version": info.api_version,
        "platform": "any",
        "built_at": utc_now_rfc3339(),
        "commit": _commit(),
        "reproducible": False,
        "secrets": {"embedded": embedded, "rotation": rotation},
        "files": _manifest_files(package),
    }
    (package / "manifest.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (package / "manifest.json").chmod(0o644)


def _write_checksums(package: Path) -> None:
    lines = [
        f"{_sha256(path)}  {path.relative_to(package).as_posix()}"
        for path in _files_under(package)
        if path.name != "SHA256SUMS"
    ]
    (package / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (package / "SHA256SUMS").chmod(0o644)


def _assert_no_forbidden(package: Path, *, allow_admin_yaml: bool) -> None:
    for path in sorted(package.rglob("*")):
        relative = path.relative_to(package)
        if path.is_dir():
            if path.name in _FORBIDDEN_DIRS:
                raise ExportError(f"包内出现禁止目录：{relative.as_posix()}")
            continue
        if path.name in _FORBIDDEN_NAMES:
            raise ExportError(f"包内出现禁止文件：{relative.as_posix()}")
        if path.name == "admin.yaml" and not (allow_admin_yaml and relative == Path("admin.yaml")):
            raise ExportError(f"包内出现禁止的 admin.yaml：{relative.as_posix()}")
        if path.suffix.lower() in _FORBIDDEN_SUFFIXES:
            raise ExportError(f"包内出现禁止文件类型：{relative.as_posix()}")


def _assert_exact_tree(package: Path, expected: set[str]) -> None:
    actual = {path.relative_to(package).as_posix() for path in _files_under(package)}
    if actual != expected:
        raise ExportError(
            f"包文件集不符合 v2 契约：多 {sorted(actual - expected)}，"
            f"缺 {sorted(expected - actual)}"
        )


def _build_client_skill(
    package: Path,
    source: Path,
    source_files: list[Path],
    info: CenterInfo,
    version: str,
    *,
    require_token_free: bool = False,
) -> None:
    skills = package / "skills"
    skills.mkdir(parents=True)
    _copy_tree(source, skills, admin_scripts=False)
    _assert_no_forbidden(package, allow_admin_yaml=False)
    _assert_safe_text(
        _files_under(skills),
        root=package,
        token_values=info.token_values,
        allow_certificate=False,
        forbid_env_and_urls=False,
    )
    if require_token_free:
        # The public troubleshooting docs refer to credentials without naming the legacy key.
        for path in skills.rglob("*.md"):
            text = _read_skill_text(path)
            if "`client_token`" in text:
                path.write_text(text.replace("`client_token`", "客户端令牌"), encoding="utf-8")
    template_paths = set()
    if info.template is not None and info.version == version:
        _write_private(package / TEMPLATE_FILENAME, info.template)
        template_paths.add(TEMPLATE_FILENAME)
    _write_manifest(
        package,
        component="client-skill",
        info=info,
        version=version,
        embedded=False,
        rotation="none",
    )
    _write_checksums(package)
    expected = {"manifest.json", "SHA256SUMS", *template_paths}
    expected.update(f"skills/{path.relative_to(source).as_posix()}" for path in source_files)
    _assert_exact_tree(package, expected)
    if require_token_free:
        for path in _files_under(package):
            if path.name != TEMPLATE_FILENAME and _SECRET_PATTERN.search(path.read_bytes()):
                raise ExportError(f"包内不得包含令牌或私钥：{path.relative_to(package)}")


def _build_admin(
    package: Path,
    source: Path,
    source_files: list[Path],
    info: CenterInfo,
    version: str,
) -> None:
    skill_root = package / "skills" / "coglink-admin"
    skill_root.mkdir(parents=True)
    _copy_tree(source, skill_root, admin_scripts=True)

    admin_payload = {
        "version": 1,
        "center": {
            "api_base": info.public_url,
            "api_version": info.api_version,
            "tls_verify": True,
            "ca_pem": info.ca_pem,
        },
        "credentials": {"admin_token": info.admin_token},
    }
    _write_private(
        package / "admin.yaml",
        yaml.safe_dump(admin_payload, allow_unicode=True, sort_keys=False),
    )
    (package / "admin.yaml").chmod(0o600)

    _assert_no_forbidden(package, allow_admin_yaml=True)
    _assert_safe_text(
        _files_under(skill_root),
        root=package,
        token_values=info.token_values,
        allow_certificate=False,
        forbid_env_and_urls=True,
    )
    template_paths = set()
    if info.template is not None and info.version == version:
        _write_private(package / TEMPLATE_FILENAME, info.template)
        template_paths.add(TEMPLATE_FILENAME)
    _write_manifest(
        package, component="admin", info=info, version=version,
        embedded=info.template is None, rotation="edit-yaml",
    )
    _write_checksums(package)
    expected = {"admin.yaml", "manifest.json", "SHA256SUMS", *template_paths}
    expected.update(
        f"skills/coglink-admin/{path.relative_to(source).as_posix()}" for path in source_files
    )
    _assert_exact_tree(package, expected)


def _remove_existing(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _zip_package(package: Path, archive: Path) -> Path:
    """Write a deterministic zip whose single top-level dir is the zip stem."""
    temporary = archive.with_name(archive.name + ".tmp")
    prefix = f"{package.name}/"
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as bundle:
            for path in _files_under(package):
                relative = path.relative_to(package).as_posix()
                info = zipfile.ZipInfo(f"{prefix}{relative}", date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.create_system = 3
                info.external_attr = (stat.S_IFREG | _package_mode(relative)) << 16
                with path.open("rb") as source, bundle.open(info, "w") as destination:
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


def export_skills(
    *,
    center_info: Path,
    version: str,
    center_version: str | None = None,
    out: Path,
    client_skills_source: Path = DEFAULT_CLIENT_SKILLS_SOURCE,
    admin_skill_source: Path = DEFAULT_ADMIN_SKILL_SOURCE,
    force: bool = False,
) -> tuple[Path, Path]:
    """Build the client-skill and admin zip archives; return their paths."""
    archives = _export_selected(
        center_info=center_info,
        version=version,
        center_version=center_version,
        out=out,
        client_skills_source=client_skills_source,
        admin_skill_source=admin_skill_source,
        force=force,
        steps=("client-skill", "admin"),
    )
    return archives["client-skill"], archives["admin"]


def _export_selected(
    *,
    center_info: Path,
    version: str,
    center_version: str | None = None,
    out: Path,
    client_skills_source: Path = DEFAULT_CLIENT_SKILLS_SOURCE,
    admin_skill_source: Path = DEFAULT_ADMIN_SKILL_SOURCE,
    force: bool = False,
    steps: tuple[str, ...],
    require_token_free: bool = False,
    admin_token_file: Path | None = None,
) -> dict[str, Path]:
    """Build the selected skill archives before replacing any existing ZIPs."""
    if admin_token_file is not None and steps != ("admin",):
        raise ExportError("--admin-token-file 仅支持 --step admin")
    require_admin = "admin" in steps
    if require_token_free and require_admin:
        raise ExportError("--require-token-free 仅支持 --step client-skill")
    version = _validate_version(version)
    info = _load_center_info(
        center_info,
        version if center_version is None else _validate_version(center_version),
        require_admin=require_admin,
        require_token_free=require_token_free,
        admin_token_file=admin_token_file,
    )

    sources = {
        "client-skill": (
            "CogLink-Client-Skill",
            client_skills_source,
            _assert_client_source,
            _build_client_skill,
        ),
        "admin": ("CogLink-Admin", admin_skill_source, _assert_admin_source, _build_admin),
    }
    destination = out.expanduser()
    destination.mkdir(parents=True, exist_ok=True)
    archives = {step: destination / f"{sources[step][0]}-{version}.zip" for step in steps}
    for path in archives.values():
        if (path.exists() or path.is_symlink()) and not force:
            raise ExportError(f"输出文件已存在；如需覆盖请加 --force：{path}")

    with tempfile.TemporaryDirectory(prefix=".coglink-skills-", dir=destination) as temporary:
        staging = Path(temporary)
        for step, target in archives.items():
            _, source, validate, build = sources[step]
            source = source.expanduser()
            files = _source_files(source)
            validate(source, files, info.token_values)
            package = staging / target.stem
            if require_token_free:
                _build_client_skill(package, source, files, info, version, require_token_free=True)
            else:
                build(package, source, files, info, version)
            _zip_package(package, staging / target.name)
        for target in archives.values():
            if target.exists() or target.is_symlink():
                _remove_existing(target)
            shutil.move(str(staging / target.name), str(target))
    return archives


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导出 v2 client-skill 与 admin 包")
    parser.add_argument("--center-info", type=Path, required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--center-version", help="选定的已部署 center 版本，默认与 --version 相同")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--client-skills-source",
        type=Path,
        default=DEFAULT_CLIENT_SKILLS_SOURCE,
    )
    parser.add_argument(
        "--admin-skill-source",
        type=Path,
        default=DEFAULT_ADMIN_SKILL_SOURCE,
    )
    parser.add_argument("--admin-token-file", type=Path, help="独立的单行 Admin 令牌文件")
    parser.add_argument("--step", choices=("client-skill", "admin"))
    parser.add_argument("--require-token-free", action="store_true", help="仅接受无令牌的元数据")
    parser.add_argument("--force", action="store_true", help="允许覆盖已有输出目录")
    args = parser.parse_args(argv)

    try:
        archives = _export_selected(
            center_info=args.center_info,
            version=args.version,
            center_version=args.center_version,
            out=args.out,
            client_skills_source=args.client_skills_source,
            admin_skill_source=args.admin_skill_source,
            force=args.force,
            steps=(args.step,) if args.step else ("client-skill", "admin"),
            require_token_free=args.require_token_free,
            admin_token_file=args.admin_token_file,
        )
    except (ExportError, CenterInfoError) as exc:
        print(f"xx {exc}", file=sys.stderr)
        return 1
    for step, archive in archives.items():
        print(f"{step}: {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
