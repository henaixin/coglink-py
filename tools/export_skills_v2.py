#!/usr/bin/env python3
"""Export v2 client-skill and admin packages.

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
from pathlib import Path
from typing import Final

import yaml

from coglink.common.config import ADMIN_TOKEN_PLACEHOLDER
from coglink.common.time import utc_now_rfc3339

ROOT: Final = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.build_center_info import TEMPLATE_FILENAME  # noqa: E402
from tools.ca import validate_ca_fingerprint  # noqa: E402
from tools.export_client_mcp_v2 import (  # noqa: E402
    CENTER_HOST,
    load_public_ca,
    validate_center_id,
)
from tools.export_client_mcp_v2 import (  # noqa: E402
    ExportError as ClientExportError,
)

DEFAULT_CLIENT_SKILLS_SOURCE: Final = ROOT / "ops" / "packaging" / "skills"
DEFAULT_ADMIN_SKILL_SOURCE: Final = ROOT / "ops" / "packaging" / "admin-skill"
PACKAGE_SCHEMA: Final = "coglink.package/v2"

_VERSION_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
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
        TEMPLATE_FILENAME,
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


def _validate_version(value: str) -> str:
    version = value.strip()
    if not version or _VERSION_RE.fullmatch(version) is None or ".." in version:
        raise ExportError(f"版本号不合法：{value!r}")
    return version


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
    forbid_env_and_urls: bool,
) -> None:
    for path in files:
        relative = path.relative_to(root).as_posix()
        text = _read_skill_text(path)
        if "mcpServers" in text:
            raise ExportError(f"Skill 源文件不得包含 MCP 配置：{relative}")
        if re.search(r"-----BEGIN [^\r\n]*PRIVATE KEY-----", text):
            raise ExportError(f"Skill 源文件包含私钥：{relative}")
        if "-----BEGIN CERTIFICATE-----" in text:
            raise ExportError(f"Skill 源文件不得包含 CA：{relative}")
        if forbid_env_and_urls:
            if any(name in text for name in _FORBIDDEN_ENV):
                raise ExportError(f"Admin Skill 不得依赖 COGLINK_ 环境变量：{relative}")
            if _IPV4_RE.search(text):
                raise ExportError(f"Admin Skill 不得写死 IP 地址：{relative}")
            if _URL_RE.search(text):
                raise ExportError(f"Admin Skill 不得写死 URL/域名：{relative}")


def _assert_client_source(source: Path, files: list[Path]) -> None:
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
        forbid_env_and_urls=False,
    )


def _assert_admin_source(source: Path, files: list[Path]) -> None:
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
    if relative == "admin.yaml":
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
    center_id: str,
    embedded: bool,
    rotation: str,
) -> None:
    payload = {
        "schema": PACKAGE_SCHEMA,
        "component": component,
        "version": version,
        "center_id": center_id,
        "api_version": "v1",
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
    center_id: str,
    version: str,
) -> None:
    skills = package / "skills"
    skills.mkdir(parents=True)
    _copy_tree(source, skills, admin_scripts=False)
    _assert_no_forbidden(package, allow_admin_yaml=False)
    _assert_safe_text(
        _files_under(skills),
        root=package,
        forbid_env_and_urls=False,
    )
    # Public troubleshooting docs refer to credentials without naming the legacy key.
    for path in skills.rglob("*.md"):
        text = _read_skill_text(path)
        if "`client_token`" in text:
            path.write_text(text.replace("`client_token`", "客户端令牌"), encoding="utf-8")
    _write_manifest(
        package,
        component="client-skill",
        center_id=center_id,
        version=version,
        embedded=False,
        rotation="none",
    )
    _write_checksums(package)
    expected = {"manifest.json", "SHA256SUMS"}
    expected.update(f"skills/{path.relative_to(source).as_posix()}" for path in source_files)
    _assert_exact_tree(package, expected)
    for path in _files_under(package):
        if _SECRET_PATTERN.search(path.read_bytes()):
            raise ExportError(f"包内不得包含令牌或私钥：{path.relative_to(package)}")


def _build_admin(
    package: Path,
    source: Path,
    source_files: list[Path],
    center_id: str,
    version: str,
    *,
    ca_pem: str | None,
) -> None:
    skill_root = package / "skills" / "coglink-admin"
    skill_root.mkdir(parents=True)
    _copy_tree(source, skill_root, admin_scripts=True)

    center: dict[str, object] = {
        "api_base": f"https://{CENTER_HOST}",
        "api_version": "v1",
        "tls_verify": True,
    }
    if ca_pem is not None:
        center["ca_pem"] = ca_pem
    admin_payload = {
        "version": 1,
        "center": center,
        "credentials": {"admin_token": ADMIN_TOKEN_PLACEHOLDER},
    }
    _write_private(
        package / "admin.yaml",
        yaml.safe_dump(admin_payload, allow_unicode=True, sort_keys=False),
    )
    (package / "admin.yaml").chmod(0o600)
    for path in _files_under(package):
        text = _read_skill_text(path)
        if path == package / "admin.yaml":
            text = text.replace(ADMIN_TOKEN_PLACEHOLDER, "", 1)
        if re.search(r"(?:admin|edge_enroll|client(?:_enroll)?)-[0-9a-f]{32}", text, re.IGNORECASE):
            raise ExportError(f"包内不得包含令牌：{path.relative_to(package)}")

    _assert_no_forbidden(package, allow_admin_yaml=True)
    _assert_safe_text(
        _files_under(skill_root),
        root=package,
        forbid_env_and_urls=True,
    )
    _write_manifest(
        package, component="admin", center_id=center_id, version=version,
        embedded=False, rotation="edit-yaml",
    )
    _write_checksums(package)
    expected = {"admin.yaml", "manifest.json", "SHA256SUMS"}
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
    center_id: str,
    ca_file: Path | None = None,
    ca_sha256: str | None = None,
    version: str,
    out: Path,
    client_skills_source: Path = DEFAULT_CLIENT_SKILLS_SOURCE,
    admin_skill_source: Path = DEFAULT_ADMIN_SKILL_SOURCE,
    force: bool = False,
) -> tuple[Path, Path]:
    """Build the client-skill and admin zip archives; return their paths."""
    archives = _export_selected(
        center_id=center_id,
        ca_file=ca_file,
        ca_sha256=ca_sha256,
        version=version,
        out=out,
        client_skills_source=client_skills_source,
        admin_skill_source=admin_skill_source,
        force=force,
        steps=("client-skill", "admin"),
    )
    return archives["client-skill"], archives["admin"]


def _export_selected(
    *,
    center_id: str,
    ca_file: Path | None = None,
    ca_sha256: str | None = None,
    version: str,
    out: Path,
    client_skills_source: Path = DEFAULT_CLIENT_SKILLS_SOURCE,
    admin_skill_source: Path = DEFAULT_ADMIN_SKILL_SOURCE,
    force: bool = False,
    steps: tuple[str, ...],
) -> dict[str, Path]:
    """Build the selected skill archives before replacing any existing ZIPs."""
    version = _validate_version(version)
    try:
        center_id = validate_center_id(center_id)
        ca_pem = load_public_ca(ca_file) if "admin" in steps else None
        if "admin" in steps:
            validate_ca_fingerprint(ca_pem, ca_sha256, label="CA 文件")
    except (ClientExportError, ValueError) as exc:
        raise ExportError(str(exc)) from exc

    sources = {
        "client-skill": (
            "CogLink-Client-Skill",
            client_skills_source,
            _assert_client_source,
        ),
        "admin": ("CogLink-Admin", admin_skill_source, _assert_admin_source),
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
            _, source, validate = sources[step]
            source = source.expanduser()
            files = _source_files(source)
            validate(source, files)
            package = staging / target.stem
            if step == "admin":
                _build_admin(package, source, files, center_id, version, ca_pem=ca_pem)
            else:
                _build_client_skill(package, source, files, center_id, version)
            _zip_package(package, staging / target.name)
        for target in archives.values():
            if target.exists() or target.is_symlink():
                _remove_existing(target)
            shutil.move(str(staging / target.name), str(target))
    return archives


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导出 v2 client-skill 与 admin 包")
    parser.add_argument("--center-id", required=True, help="发布清单的站点 ULID")
    parser.add_argument("--ca-file", type=Path, help="可选的单张站点 CA PEM 文件")
    parser.add_argument("--ca-sha256", help="可选的站点 CA SHA256 指纹")
    parser.add_argument("--version", required=True)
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
    parser.add_argument("--step", choices=("client-skill", "admin"))
    parser.add_argument("--force", action="store_true", help="允许覆盖已有输出目录")
    args = parser.parse_args(argv)

    try:
        archives = _export_selected(
            center_id=args.center_id,
            ca_file=args.ca_file,
            ca_sha256=args.ca_sha256,
            version=args.version,
            out=args.out,
            client_skills_source=args.client_skills_source,
            admin_skill_source=args.admin_skill_source,
            force=args.force,
            steps=(args.step,) if args.step else ("client-skill", "admin"),
        )
    except ExportError as exc:
        print(f"xx {exc}", file=sys.stderr)
        return 1
    for step, archive in archives.items():
        print(f"{step}: {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
