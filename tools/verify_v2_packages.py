#!/usr/bin/env python3
"""Verify v2 delivery packages against `release.yaml`.

Checks each component archive against its delivery format:

* one top-level directory equal to the zip stem;
* `manifest.json` identity, component/platform/version, center binding;
* exact component file tree (extra files are failures);
* Center package template placeholders and version, when included;
* `SHA256SUMS` covers every file except itself with matching hashes;
* `manifest.files[]` size/hash/mode match the actual entries;
* safe zip entries (no traversal, absolute paths, symlinks, or duplicates).

The verifier never prints file contents, tokens, or CA material.
"""

from __future__ import annotations

import argparse
import hashlib
import json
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
from typing import Any, Final
from urllib.parse import urlsplit

import yaml

from coglink.common.config import ADMIN_TOKEN_PLACEHOLDER

PACKAGE_SCHEMA: Final = "coglink.package/v2"
RELEASE_SCHEMA: Final = "coglink.release/v2"

ROOT: Final = Path(__file__).resolve().parents[1]
DEFAULT_RELEASE: Final = ROOT / "release.yaml"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.build_center_info import TEMPLATE_FILENAME, TOKEN_TEMPLATE  # noqa: E402
from tools.build_center_package import (  # noqa: E402
    CENTER_CA_PATH,
    CENTER_DIRECTORIES,
    CENTER_TEMPLATE_PATH,
    CLIENT_TOKEN_BYTES,
    EXPECTED_PAYLOAD,
    SCRIPT_FILES,
)
from tools.export_edge_v2 import ExportError, read_embedded_config  # noqa: E402
from tools.version_bump import GROUPS, SEMVER  # noqa: E402

_CHUNK_SIZE: Final = 1024 * 1024
_ULID_RE: Final = re.compile(r"[0-7][0-9A-HJKMNP-TV-Z]{25}")
_HEX_RE: Final = re.compile(r"[0-9a-f]{64}")
_MODE_RE: Final = re.compile(r"[0-7]{4}")
_DRIVE_RE: Final = re.compile(r"^[A-Za-z]:")
_EDGE_ENROLL_TOKEN_RE: Final = re.compile(r"edge_enroll-[0-9a-fA-F]{32}")

_RELEASE_TOKEN_RE: Final = re.compile(
    r"(?:edge_enroll|admin|client(?:_enroll)?)-[0-9a-f]{32}", re.IGNORECASE
)

_COMPONENT_PLATFORMS: Final = {
    "center": frozenset({"linux-amd64", "linux-arm64"}),
    "client-mcp": frozenset({"linux-x86_64", "windows-x86_64"}),
    "client-skill": frozenset({"any"}),
    "admin": frozenset({"any"}),
    "edge": frozenset({"linux-x86_64", "linux-arm64", "windows-x86_64"}),
}

_SECRETS: Final = {
    "center": frozenset({(False, "none")}),
    "client-mcp": frozenset({(True, "edit-yaml"), (False, "enrollment")}),
    "client-skill": frozenset({(False, "none")}),
    "admin": frozenset({(False, "edit-yaml")}),
    "edge": frozenset({(True, "rebuild"), (False, "edit-yaml")}),
}

_BINARY_PATHS: Final = {
    ("client-mcp", "linux-x86_64"): "bin/coglink-client",
    ("client-mcp", "windows-x86_64"): "bin/coglink-client.exe",
}

#: 2.1.0（CORE-59）的可选配置三件套，仅在 --legacy-edge-config 模式下允许。
_EDGE_CONFIG_FILES: Final = {"edge.yaml", "start-edge.sh", "start-edge.cmd"}

#: 包内 `edge.yaml` 的令牌必须是占位符，真令牌只存在于 center 侧。
_EDGE_TOKEN_PLACEHOLDER: Final = "edge_enroll-" + "0" * 32


#: Windows edge 包内置的 PuTTY 组件（`specs/R28-windows-plink.md`）：三个可执行文件
#: 加一份 PuTTY 许可证。读取/校验规则与数据文件一致。
_EDGE_PUTTY_DATA: Final = {"putty/LICENSE.txt"}
_EDGE_BINARIES: Final = {
    "linux-x86_64": {"coglink-edge"},
    "linux-arm64": {"coglink-edge"},
    "windows-x86_64": {
        "coglink-edge.exe",
        "coglink-edge-console.exe",
        "putty/plink.exe",
        "putty/pscp.exe",
        "putty/puttygen.exe",
        *_EDGE_PUTTY_DATA,
    },
}

_FORBIDDEN_SKILL_NAMES: Final = frozenset(
    {
        TEMPLATE_FILENAME,
        "client.yaml",
        "edge.yaml",
        "admin.yaml",
        "client.json",
        "mcp.json",
        "mcpServers",
        "client.toml",
    }
)
_FORBIDDEN_CLIENT_SKILL_NAMES: Final = frozenset(
    {"install.sh", "install.ps1", "start.sh", "start.cmd"}
)
_FORBIDDEN_SKILL_SUFFIXES: Final = (
    ".exe",
    ".bin",
    ".so",
    ".dll",
    ".dylib",
    ".pem",
    ".key",
    ".crt",
    ".pyc",
    ".log",
    ".jsonl",
)


class VerifyError(RuntimeError):
    """The release manifest or a package violates the v2 contract."""


@dataclass(frozen=True)
class ComponentSpec:
    key: str
    component: str
    platform: str
    artifact: str
    center_bound: bool
    version: str


@dataclass(frozen=True)
class ReleaseSpec:
    version: str
    api_version: str
    components: tuple[ComponentSpec, ...]

    def group_version(self, group: str) -> str:
        for spec in self.components:
            if GROUPS[spec.component] == group:
                return spec.version
        raise VerifyError(f"清单缺少组件组：{group}")


def _read_text(path: Path, label: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise VerifyError(f"缺少{label}：{path}") from None
    except OSError as exc:
        raise VerifyError(f"无法读取{label}：{path}（{exc.strerror or exc}）") from None


def _require_mapping(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise VerifyError(f"{label}必须是映射")
    return value


def _require_text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise VerifyError(f"{label}必须是非空字符串")
    return value.strip()


def _validate_version(value: str) -> str:
    version = value.strip()
    if SEMVER.fullmatch(version) is None:
        raise VerifyError(f"版本号不合法：{value!r}")
    return version


def _validate_artifact_filename(value: str) -> str:
    if (
        not value
        or value in {".", ".."}
        or "/" in value
        or "\\" in value
        or "\x00" in value
        or _DRIVE_RE.match(value)
    ):
        raise VerifyError(f"产物名必须是包目录内的文件名：{value!r}")
    return value


def _artifact_template(key: str, component: str, platform: str) -> str:
    if component == "center":
        return f"CogLink-Center-<version>-{platform}.zip"
    if component == "client-mcp":
        return f"CogLink-Client-MCP-<version>-{platform}.zip"
    if component == "client-skill":
        return "CogLink-Client-Skill-<version>.zip"
    if component == "admin":
        return "CogLink-Admin-<version>.zip"
    if component == "edge":
        suffix = "-console" if key == "edge-windows-console" else ""
        return f"CogLink-Edge-<version>-{platform}{suffix}.zip"
    raise VerifyError(f"未知组件：{component}")


def load_release(path: Path) -> ReleaseSpec:
    text = _read_text(path.expanduser(), "release manifest")
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError:
        raise VerifyError(f"release manifest 解析失败：{path}") from None
    data = _require_mapping(loaded, "release manifest")

    if data.get("schema") != RELEASE_SCHEMA:
        raise VerifyError(f"release.schema 必须是 {RELEASE_SCHEMA}")
    version = _validate_version(_require_text(data.get("version"), "release.version"))
    api_version = _require_text(data.get("api_version", "v1"), "release.api_version")
    raw_components = _require_mapping(data.get("components"), "release.components")
    if not raw_components:
        raise VerifyError("release.components 不能为空")

    components: list[ComponentSpec] = []
    artifacts: set[str] = set()
    group_versions = {"center": version}
    for key, raw in raw_components.items():
        if not isinstance(key, str) or not key.strip():
            raise VerifyError("release.components 的键必须是非空字符串")
        item = _require_mapping(raw, f"release.components.{key}")
        component = _require_text(item.get("component"), f"components.{key}.component")
        if component not in _COMPONENT_PLATFORMS:
            raise VerifyError(f"components.{key}.component 不合法：{component}")
        platform = _require_text(item.get("platform"), f"components.{key}.platform")
        if platform not in _COMPONENT_PLATFORMS[component]:
            raise VerifyError(f"components.{key}.platform 不合法：{platform}")
        if key == "edge-windows-console" and (component, platform) != ("edge", "windows-x86_64"):
            raise VerifyError("edge-windows-console 必须是 Windows edge 组件")
        artifact = _require_text(item.get("artifact"), f"components.{key}.artifact")
        expected_template = _artifact_template(key, component, platform)
        if artifact != expected_template:
            raise VerifyError(f"components.{key}.artifact 不符合命名规则：期望 {expected_template}")
        center_bound = item.get("center_bound")
        if not isinstance(center_bound, bool):
            raise VerifyError(f"components.{key}.center_bound 必须是布尔值")
        if center_bound != (component != "center"):
            raise VerifyError(f"components.{key}.center_bound 与 component 不一致")

        component_version = _validate_version(
            _require_text(item.get("version"), f"components.{key}.version")
        )
        group = GROUPS[component]
        if group_versions.setdefault(group, component_version) != component_version:
            raise VerifyError(f"{key}.version 与 {group} 版本不一致")
        if component_version.rsplit(".", 1)[0] != version.rsplit(".", 1)[0]:
            raise VerifyError(f"{key}.version 的 major 和 minor 必须与 center 一致")
        resolved = artifact.replace("<version>", component_version)
        if "<" in resolved or ">" in resolved:
            raise VerifyError(f"components.{key}.artifact 含未解析占位符")
        resolved = _validate_artifact_filename(resolved)
        if resolved in artifacts:
            raise VerifyError(f"release 含重复产物名：{resolved}")
        artifacts.add(resolved)
        components.append(
            ComponentSpec(
                key=key,
                component=component,
                platform=platform,
                artifact=artifact,
                center_bound=center_bound,
                version=component_version,
            )
        )
    return ReleaseSpec(version=version, api_version=api_version, components=tuple(components))


def _validate_entry_name(name: str) -> None:
    if not name or "\x00" in name:
        raise VerifyError("zip 含空名称或 NUL 字符")
    if name.startswith(("/", "\\")) or "\\" in name or _DRIVE_RE.match(name):
        raise VerifyError(f"zip 含绝对路径条目：{name!r}")
    core = name[:-1] if name.endswith("/") else name
    if not core:
        raise VerifyError(f"zip 含非法条目：{name!r}")
    parts = core.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise VerifyError(f"zip 条目含路径穿越：{name!r}")


def _validate_relative(path: str) -> str:
    if not path or path.startswith(("/", "\\")) or "\\" in path or "\x00" in path:
        raise VerifyError(f"包内路径不合法：{path!r}")
    if _DRIVE_RE.match(path):
        raise VerifyError(f"包内路径不得是绝对路径：{path!r}")
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise VerifyError(f"包内路径含路径穿越：{path!r}")
    return path


def _zip_mode(info: zipfile.ZipInfo) -> int:
    return stat.S_IMODE((info.external_attr >> 16) & 0xFFFF)


def _expected_mode(component: str, platform: str, relative: str) -> int:
    if relative in {"manifest.json", "SHA256SUMS"}:
        return 0o644
    if component == "center" and relative == CENTER_TEMPLATE_PATH:
        return 0o600
    if component == "center":
        if relative in SCRIPT_FILES:
            return 0o755
        return 0o644
    if component == "client-mcp":
        binary = _BINARY_PATHS.get(("client-mcp", platform))
        if relative == binary:
            return 0o755
        if relative == "config/client.yaml":
            return 0o600
        return 0o644
    if component == "client-skill":
        return 0o644
    if component == "admin":
        if relative == "admin.yaml":
            return 0o600
        if relative.startswith("skills/coglink-admin/scripts/"):
            return 0o755
        return 0o644
    if component == "edge":
        if relative in _EDGE_PUTTY_DATA:
            return 0o644
        if relative == "start-edge.sh" and platform != "windows-x86_64":
            return 0o755
        if relative in _EDGE_BINARIES[platform]:
            return 0o755
        return 0o644
    raise VerifyError(f"未知组件：{component}")


def _assert_exact(payload: set[str], expected: set[str]) -> None:
    if payload != expected:
        raise VerifyError(
            f"包文件集不符：多 {sorted(payload - expected)}，缺 {sorted(expected - payload)}"
        )


def _check_skill_file(relative: str, *, component: str) -> None:
    name = relative.rsplit("/", 1)[-1]
    if name in _FORBIDDEN_SKILL_NAMES:
        raise VerifyError(f"Skill 内含禁止文件：{relative}")
    if component == "client-skill" and name in _FORBIDDEN_CLIENT_SKILL_NAMES:
        raise VerifyError(f"Skill 内含安装/启动脚本：{relative}")
    if name.lower().endswith(_FORBIDDEN_SKILL_SUFFIXES):
        raise VerifyError(f"Skill 内含二进制/密钥文件：{relative}")


def _check_edge_payload(
    bundle: zipfile.ZipFile, files: dict[str, zipfile.ZipInfo], ca_sha256: str | None
) -> None:
    """2.1.0（CORE-59）：edge 包零内嵌令牌，配置只含占位符，脚本自带启动命令。"""
    for relative, info in sorted(files.items()):
        if relative in _EDGE_CONFIG_FILES or relative in {
            "manifest.json", "SHA256SUMS"
        }:
            continue
        if relative.startswith("putty/"):
            continue
        if b"edge_enroll-" in _read_entry(bundle, info):
            raise VerifyError(f"edge 二进制内嵌了令牌标记：{relative}")

    for relative in sorted(_EDGE_CONFIG_FILES):
        try:
            text = _read_entry(bundle, files[relative]).decode("utf-8")
        except UnicodeDecodeError:
            raise VerifyError(f"{relative} 不是 UTF-8 文本") from None
        # 占位符（全 0）同样匹配令牌正则，先剔掉再判真令牌。
        if _EDGE_ENROLL_TOKEN_RE.search(text.replace(_EDGE_TOKEN_PLACEHOLDER, "")):
            raise VerifyError(f"{relative} 含真令牌")
        if relative == "edge.yaml":
            try:
                document = yaml.safe_load(text)
            except yaml.YAMLError as exc:
                raise VerifyError(f"edge.yaml 不是合法 YAML：{exc}") from None
            if not isinstance(document, dict):
                raise VerifyError("edge.yaml 必须是映射")
            tokens = document.get("tokens")
            if not isinstance(tokens, dict):
                raise VerifyError("edge.yaml 缺少 tokens 段")
            if tokens.get("edge_token") != _EDGE_TOKEN_PLACEHOLDER:
                raise VerifyError("edge.yaml 的 tokens.edge_token 必须是占位符")
            if ca_sha256 is not None:
                center = _require_mapping(document.get("center"), "edge.yaml.center")
                _validate_pinned_ca(
                    center.get("ca_pem"), center.get("tls_verify"), ca_sha256, "edge.yaml.center"
                )
            continue
        if "run --config" not in text:
            raise VerifyError(f"{relative} 缺少启动命令 run --config")


def _check_component_tree(spec: ComponentSpec, payload: set[str]) -> None:
    component, platform = spec.component, spec.platform
    if component == "center":
        images = [
            path for path in payload
            if path.startswith("images/") and path.endswith(".tar") and path.count("/") == 1
        ]
        if len(images) != 1 or images[0] == "images/.tar":
            raise VerifyError("center 包必须且只能包含一个 images/*.tar 镜像")
        image = images[0]
        _assert_exact(payload, set(EXPECTED_PAYLOAD) | {image})
        for relative in payload:
            name = relative.rsplit("/", 1)[-1]
            if name in {"Dockerfile", "pyproject.toml", "uv.lock"}:
                raise VerifyError(f"center 包含构建/源码文件：{relative}")
            if set(relative.split("/")[:-1]) & {"src", "migrations", ".git"}:
                raise VerifyError(f"center 包含源码目录：{relative}")
        return

    if component == "client-mcp":
        binary = _BINARY_PATHS.get(("client-mcp", platform))
        if binary is None:
            raise VerifyError("client-mcp 平台不合法")
        _assert_exact(
            payload,
            {binary, "config/client.yaml", "certs/coglink-center-ca.crt"},
        )
        return

    if component == "client-skill":
        if not payload:
            raise VerifyError("client-skill 包为空")
        for relative in payload:
            parts = relative.split("/")
            if len(parts) < 2 or parts[0] != "skills":
                raise VerifyError(f"client-skill 文件必须在 skills/ 下：{relative}")
            _check_skill_file(relative, component=component)
        return

    if component == "admin":
        if "admin.yaml" not in payload:
            raise VerifyError("admin 包缺少 admin.yaml")
        skills = {
            relative
            for relative in payload
            if relative.startswith("skills/coglink-admin/") and len(relative.split("/")) >= 3
        }
        if not skills:
            raise VerifyError("admin 包缺少 skills/coglink-admin/ 内容")
        _assert_exact(payload, {"admin.yaml"} | skills)
        for relative in skills:
            _check_skill_file(relative, component=component)
        return

    if component == "edge":
        binaries = _EDGE_BINARIES.get(platform)
        if binaries is None:
            raise VerifyError("edge 平台不合法")
        if spec.key == "edge-windows-console":
            binaries = binaries - {"coglink-edge.exe"}
        elif platform == "windows-x86_64" and "coglink-edge-console.exe" not in payload:
            # Historical Windows ZIPs included both executables.
            binaries = binaries - {"coglink-edge-console.exe"}
        # 三件套要么全有（2.1.0 起的包），要么全无（历史纯二进制包）；
        # 半套说明打包器漏写，必须判失败。
        config_files = _EDGE_CONFIG_FILES & payload
        if config_files and config_files != _EDGE_CONFIG_FILES:
            raise VerifyError(
                f"edge 包配置三件套不完整：缺 {sorted(_EDGE_CONFIG_FILES - config_files)}"
            )
        _assert_exact(payload, binaries | config_files)
        return

    raise VerifyError(f"未知组件：{component}")


def _read_entry(bundle: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    try:
        with bundle.open(info) as handle:
            return handle.read()
    except (OSError, RuntimeError, NotImplementedError, zipfile.BadZipFile) as exc:
        raise VerifyError(f"无法读取 zip 条目：{info.filename}") from exc


def _hash_entry(
    bundle: zipfile.ZipFile, info: zipfile.ZipInfo, *, reject_client_token: bool = False
) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    tail = b""
    try:
        with bundle.open(info) as handle:
            for chunk in iter(lambda: handle.read(_CHUNK_SIZE), b""):
                size += len(chunk)
                digest.update(chunk)
                if reject_client_token:
                    data = tail + chunk
                    if CLIENT_TOKEN_BYTES.search(data):
                        raise VerifyError(f"Center 包内含客户端令牌：{info.filename}")
                    tail = data[-38:]
    except VerifyError:
        raise
    except (OSError, RuntimeError, NotImplementedError, zipfile.BadZipFile) as exc:
        raise VerifyError(f"无法读取 zip 条目：{info.filename}") from exc
    if size != info.file_size:
        raise VerifyError(f"zip 条目大小与头部不一致：{info.filename}")
    return digest.hexdigest(), size


def _parse_manifest(data: bytes) -> dict[str, Any]:
    try:
        loaded = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise VerifyError("manifest.json 不是合法 UTF-8 JSON") from None
    if not isinstance(loaded, dict):
        raise VerifyError("manifest.json 顶层必须是对象")
    return loaded


def _validate_manifest_identity(
    manifest: dict[str, Any],
    spec: ComponentSpec,
    release: ReleaseSpec,
    expected_center_id: str | None,
    expected_center_url: str | None = None,
) -> str | None:
    checks = {
        "schema": PACKAGE_SCHEMA,
        "component": spec.component,
        "version": spec.version,
        "platform": spec.platform,
        "api_version": release.api_version,
    }
    for field, expected in checks.items():
        if manifest.get(field) != expected:
            raise VerifyError(f"manifest.{field} 不匹配：期望 {expected}")

    built_at = manifest.get("built_at")
    if not isinstance(built_at, str) or not built_at.strip():
        raise VerifyError("manifest.built_at 必须是非空字符串")
    commit = manifest.get("commit")
    if not isinstance(commit, str) or not commit.strip():
        raise VerifyError("manifest.commit 必须是非空字符串")
    if not isinstance(manifest.get("reproducible"), bool):
        raise VerifyError("manifest.reproducible 必须是布尔值")

    secrets = manifest.get("secrets")
    if not isinstance(secrets, dict):
        raise VerifyError("manifest.secrets 必须是对象")
    if (secrets.get("embedded"), secrets.get("rotation")) not in _SECRETS[spec.component]:
        raise VerifyError("manifest.secrets 与组件不匹配")

    if "center_id" not in manifest:
        raise VerifyError("manifest.center_id 缺失")
    center_id = manifest.get("center_id")
    if not spec.center_bound:
        if center_id is not None:
            raise VerifyError("center 包的 manifest.center_id 必须为 null")
        return None

    if not isinstance(center_id, str) or _ULID_RE.fullmatch(center_id.upper()) is None:
        raise VerifyError("manifest.center_id 必须是非空 ULID")
    if expected_center_id is not None and center_id.upper() != expected_center_id.upper():
        raise VerifyError("manifest.center_id 与其他包或 --expect-center-id 不一致")
    if expected_center_url is not None:
        center = manifest.get("center")
        public_url = center.get("public_url") if isinstance(center, dict) else None
        _check_center_url(public_url, "manifest.center.public_url", expected_center_url)
    return center_id


def _validate_center_url(value: object, label: str, *, default_port: int | None = None) -> str:
    if isinstance(value, str):
        url = value.strip()
        try:
            parsed = urlsplit(url)
            hostname = parsed.hostname
            port = parsed.port if parsed.port is not None else default_port
            if (
                parsed.scheme == "https"
                and hostname
                and port
                and parsed.username is None
                and parsed.path in {"", "/"}
                and "?" not in url
                and "#" not in url
                and not any(char.isspace() or not char.isprintable() for char in url)
            ):
                host = f"[{hostname.lower()}]" if ":" in hostname else hostname.lower()
                return f"https://{host}:{port}"
        except ValueError:
            pass
    authority = "host:port" if default_port is None else "host[:port]"
    raise VerifyError(f"{label} 必须是 https://{authority}，且不含凭据、路径、查询参数或片段")


def _check_center_url(
    value: object, label: str, expected: str, *, default_port: int | None = None
) -> None:
    if value is None or (isinstance(value, str) and not value.strip()):
        raise VerifyError(f"{label} 缺失或为空：expected={expected} actual=<missing>")
    actual = _validate_center_url(value, label, default_port=default_port)
    if actual != expected:
        raise VerifyError(f"{label} 不匹配：expected={expected} actual={actual}")


def _validate_manifest_files(
    manifest: dict[str, Any],
    spec: ComponentSpec,
    payload: set[str],
    files: dict[str, zipfile.ZipInfo],
    hashes: dict[str, str],
    sizes: dict[str, int],
) -> None:
    raw = manifest.get("files")
    if not isinstance(raw, list):
        raise VerifyError("manifest.files 必须是数组")
    entries: dict[str, dict[str, Any]] = {}
    for item in raw:
        if not isinstance(item, dict):
            raise VerifyError("manifest.files 的每项必须是对象")
        relative = item.get("path")
        if not isinstance(relative, str):
            raise VerifyError("manifest.files[].path 必须是字符串")
        _validate_relative(relative)
        if relative in entries:
            raise VerifyError(f"manifest.files 含重复路径：{relative}")
        size = item.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise VerifyError(f"manifest.files[{relative}].size 不合法")
        digest = item.get("sha256")
        if not isinstance(digest, str) or _HEX_RE.fullmatch(digest) is None:
            raise VerifyError(f"manifest.files[{relative}].sha256 不合法")
        mode = item.get("mode")
        if not isinstance(mode, str) or _MODE_RE.fullmatch(mode) is None:
            raise VerifyError(f"manifest.files[{relative}].mode 不合法")
        if relative not in payload:
            raise VerifyError(f"manifest.files 含包内不存在的文件：{relative}")
        actual_mode = _zip_mode(files[relative])
        expected_mode = _expected_mode(spec.component, spec.platform, relative)
        if int(mode, 8) != expected_mode or actual_mode != expected_mode:
            raise VerifyError(f"{relative} 权限必须是 {expected_mode:04o}")
        if size != sizes[relative] or digest != hashes[relative]:
            raise VerifyError(f"manifest.files[{relative}] 的 size/sha256 与实体不符")
        entries[relative] = item
    if set(entries) != payload:
        raise VerifyError(
            f"manifest.files 未覆盖全部文件：多 {sorted(set(entries) - payload)}，"
            f"缺 {sorted(payload - set(entries))}"
        )


def _validate_checksums(
    text: str,
    payload: set[str],
    hashes: dict[str, str],
) -> None:
    seen: set[str] = set()
    for line in text.splitlines():
        if not line.strip():
            raise VerifyError("SHA256SUMS 含空行")
        if "  " not in line:
            raise VerifyError("SHA256SUMS 行格式必须是 '<sha256>  <path>'")
        digest, relative = line.split("  ", 1)
        if _HEX_RE.fullmatch(digest) is None:
            raise VerifyError(f"SHA256SUMS 含非法 sha256：{relative}")
        _validate_relative(relative)
        if relative in seen:
            raise VerifyError(f"SHA256SUMS 含重复路径：{relative}")
        if relative not in hashes:
            raise VerifyError(f"SHA256SUMS 含包内不存在的文件：{relative}")
        if digest != hashes[relative]:
            raise VerifyError(f"SHA256SUMS 校验失败：{relative}")
        seen.add(relative)
    expected = payload | {"manifest.json"}
    if seen != expected:
        raise VerifyError(
            f"SHA256SUMS 覆盖不完整：多 {sorted(seen - expected)}，缺 {sorted(expected - seen)}"
        )


def _validate_center_template(data: bytes, version: str) -> dict[str, Any]:
    try:
        text = data.decode("utf-8")
        info = yaml.safe_load(text)
        if _RELEASE_TOKEN_RE.search(text) or any(
            isinstance(token, yaml.ScalarToken) and _RELEASE_TOKEN_RE.search(token.value)
            for token in yaml.scan(text)
        ):
            raise VerifyError("Center 模板 含真令牌")
    except (UnicodeDecodeError, yaml.YAMLError):
        raise VerifyError("Center 模板 必须是有效的 UTF-8 YAML") from None

    if not isinstance(info, dict):
        raise VerifyError("Center 模板 必须是 YAML 映射")
    if info.get("tokens") != TOKEN_TEMPLATE:
        raise VerifyError(
            "Center 模板 含真令牌或模板值不符；"
            "tokens 必须使用 edge_enroll、admin_token 占位符及默认 admin_passwd"
        )
    if info.get("version") != version:
        raise VerifyError(f"Center 模板版本 必须与包版本 {version} 一致")
    return info


def _validate_pinned_ca(pem_value: object, verify: object, expected: str, label: str) -> None:
    pem = _require_text(pem_value, f"{label}.ca_pem")
    if verify is not True or pem.count("-----BEGIN CERTIFICATE-----") != 1:
        raise VerifyError(f"{label} 必须启用验证并包含一张 CA 证书")
    try:
        fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
    except ValueError:
        raise VerifyError(f"{label}.ca_pem 不是有效的 PEM 证书") from None
    if fingerprint != expected:
        raise VerifyError(f"{label}.ca_pem 的 SHA256 指纹不符")


def _validate_release_payload(
    bundle: zipfile.ZipFile,
    files: dict[str, zipfile.ZipInfo],
    spec: ComponentSpec,
    ca_sha256: str | None,
) -> None:
    if ca_sha256 is not None and spec.component == "center":
        pem = _read_entry(bundle, files[CENTER_CA_PATH]).decode("utf-8", errors="replace")
        _validate_pinned_ca(pem, True, ca_sha256, "Center CA")
    if ca_sha256 is not None and spec.component == "client-mcp":
        try:
            config = yaml.safe_load(_read_entry(bundle, files["config/client.yaml"]))
        except yaml.YAMLError:
            raise VerifyError("client.yaml 必须是有效的 YAML") from None
        center = _require_mapping(_require_mapping(config, "client.yaml").get("center"),
                                  "client.yaml.center")
        _validate_pinned_ca(center.get("ca_pem"), center.get("tls_verify"), ca_sha256, "Client CA")
        pem = _read_entry(bundle, files["certs/coglink-center-ca.crt"]).decode(
            "utf-8", errors="replace"
        )
        _validate_pinned_ca(pem, True, ca_sha256, "Client 包内 CA")
    if spec.component in {"client-mcp", "client-skill"}:
        for relative, entry in files.items():
            data = _read_entry(bundle, entry)
            if b"edge_enroll-" in data or _RELEASE_TOKEN_RE.search(data.decode("latin-1")):
                raise VerifyError(f"包内含令牌标记：{relative}")


def _validate_admin_payload(
    bundle: zipfile.ZipFile,
    files: dict[str, zipfile.ZipInfo],
    ca_sha256: str | None,
) -> None:
    for relative, entry in files.items():
        data = _read_entry(bundle, entry)
        expected = [ADMIN_TOKEN_PLACEHOLDER] if relative == "admin.yaml" else []
        if b"edge_enroll-" in data or _RELEASE_TOKEN_RE.findall(data.decode("latin-1")) != expected:
            raise VerifyError(f"包内令牌标记不符合占位符契约：{relative}")

    try:
        text = _read_entry(bundle, files["admin.yaml"]).decode("utf-8")
        config = yaml.safe_load(text)
        matches = [
            match
            for token in yaml.scan(text)
            if isinstance(token, yaml.ScalarToken)
            for match in _RELEASE_TOKEN_RE.findall(token.value)
        ]
    except (UnicodeError, yaml.YAMLError):
        raise VerifyError("admin.yaml 必须是有效的 UTF-8 YAML") from None
    admin = _require_mapping(config, "admin.yaml")
    credentials = _require_mapping(admin.get("credentials"), "admin.yaml.credentials")
    if matches != [ADMIN_TOKEN_PLACEHOLDER] or credentials != {
        "admin_token": ADMIN_TOKEN_PLACEHOLDER
    }:
        raise VerifyError("admin.yaml 必须使用 Admin 令牌占位符")
    if ca_sha256 is not None:
        center = _require_mapping(admin.get("center"), "admin.yaml.center")
        _validate_pinned_ca(
            center.get("ca_pem"), center.get("tls_verify"), ca_sha256, "admin.yaml.center"
        )


def _verify_single_edge(
    bundle: zipfile.ZipFile, prefix: str, spec: ComponentSpec,
    expected_center_id: str | None, ca_sha256: str | None,
) -> str:
    windows = spec.platform == "windows-x86_64"
    variant = "console" if spec.key == "edge-windows-console" else "gui" if windows else ""
    binary = {"console": "coglink-edge-console.exe", "gui": "coglink-edge.exe"}.get(
        variant, "coglink-edge"
    )
    if len(bundle.infolist()) != 1:
        raise VerifyError("Edge ZIP 必须恰好包含一个可执行文件")
    [entry] = bundle.infolist()
    if (
        entry.filename != f"{prefix}{binary}" or entry.flag_bits & 1
        or stat.S_IFMT(entry.external_attr >> 16) != stat.S_IFREG
        or _zip_mode(entry) != 0o755
    ):
        raise VerifyError("Edge ZIP 必须恰好包含一个可执行文件")
    try:
        with tempfile.TemporaryDirectory(prefix="coglink-edge-verify-") as directory:
            path = Path(directory) / binary
            with bundle.open(entry) as source, path.open("wb") as destination:
                shutil.copyfileobj(source, destination)
            center_id, center = read_embedded_config(
                path, platform=spec.platform, version=spec.version, variant=variant,
                center_id=expected_center_id, require_putty=windows,
            )
    except (OSError, ExportError, zipfile.BadZipFile) as exc:
        raise VerifyError(str(exc)) from None
    if ca_sha256 is not None:
        _validate_pinned_ca(center.get("ca_pem"), center.get("tls_verify"), ca_sha256, "Edge CA")
    return center_id


def verify_package(
    spec: ComponentSpec,
    release: ReleaseSpec,
    packages_dir: Path,
    expected_center_id: str | None,
    *,
    ca_sha256: str | None = None,
    edge_single_file: bool = False,
    legacy_edge_config: bool = False,
    expected_center_url: str | None = None,
) -> str | None:
    artifact = spec.artifact.replace("<version>", spec.version)
    archive = packages_dir / artifact
    if archive.is_symlink() or not archive.is_file():
        raise VerifyError("产物文件不存在")
    stem = artifact[:-4] if artifact.endswith(".zip") else Path(artifact).stem
    prefix = f"{stem}/"

    try:
        bundle = zipfile.ZipFile(archive)
    except (OSError, zipfile.BadZipFile):
        raise VerifyError("不是可读取的 zip") from None

    with bundle:
        infos = bundle.infolist()
        if not infos:
            raise VerifyError("zip 为空")
        names = [info.filename for info in infos]
        if len(names) != len(set(names)):
            raise VerifyError("zip 含重复条目")
        for name in names:
            _validate_entry_name(name)
            if name != prefix and not name.startswith(prefix):
                raise VerifyError(f"顶层目录必须唯一为 {stem}/")
        if {name.split("/", 1)[0] for name in names} != {stem}:
            raise VerifyError(f"顶层目录必须唯一为 {stem}/")

        if spec.component == "edge" and (
            edge_single_file or not legacy_edge_config or f"{prefix}manifest.json" not in names
        ):
            legacy_files = sorted(_EDGE_CONFIG_FILES & {name[len(prefix) :] for name in names})
            if legacy_files:
                raise VerifyError(
                    "Edge ZIP 必须恰好包含一个可执行文件；"
                    f"发现历史配置文件或启动脚本 {legacy_files}，"
                    "复验历史包请显式使用 --legacy-edge-config"
                )
            if expected_center_url is not None:
                raise VerifyError(
                    "单文件 Edge 包缺少 manifest.center.public_url："
                    f"expected={expected_center_url} actual=<missing>"
                )
            return _verify_single_edge(bundle, prefix, spec, expected_center_id, ca_sha256)

        is_center = spec.component == "center"
        center_dirs = {prefix, *(f"{prefix}{path}/" for path in CENTER_DIRECTORIES)}
        has_data_directory = False
        files: dict[str, zipfile.ZipInfo] = {}
        for info in infos:
            if info.flag_bits & 0x1:
                raise VerifyError(f"zip 条目不得加密：{info.filename}")
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise VerifyError(f"zip 不得包含符号链接：{info.filename}")
            if info.is_dir():
                if info.filename == prefix + "data/":
                    if is_center and info.file_size:
                        raise VerifyError("Center 包内 data/ 必须为空")
                    has_data_directory = True
                if is_center and info.filename not in center_dirs:
                    raise VerifyError(f"Center 包内多余目录：{info.filename}")
                continue
            relative = info.filename[len(prefix) :]
            _validate_relative(relative)
            files[relative] = info

        if is_center and not has_data_directory:
            raise VerifyError("Center 包缺少空 data/ 目录")
        if "manifest.json" not in files:
            raise VerifyError("缺少 manifest.json")
        if "SHA256SUMS" not in files:
            raise VerifyError("缺少 SHA256SUMS")

        manifest_bytes = _read_entry(bundle, files["manifest.json"])
        if is_center and CLIENT_TOKEN_BYTES.search(manifest_bytes):
            raise VerifyError("Center 包内含客户端令牌：manifest.json")
        manifest = _parse_manifest(manifest_bytes)
        center_id = _validate_manifest_identity(
            manifest, spec, release, expected_center_id, expected_center_url
        )
        payload = set(files) - {"manifest.json", "SHA256SUMS"}
        _check_component_tree(spec, payload - {CENTER_TEMPLATE_PATH} if is_center else payload)
        if is_center and expected_center_url is not None:
            try:
                example = yaml.safe_load(_read_entry(bundle, files["center.yaml.example"]))
            except yaml.YAMLError:
                raise VerifyError("center.yaml.example 必须是有效的 YAML") from None
            config = _require_mapping(example, "center.yaml.example")
            server = _require_mapping(config.get("server"), "center.yaml.example.server")
            _check_center_url(
                server.get("public_url"), "center.yaml.example.server.public_url",
                expected_center_url, default_port=443,
            )
        has_edge_config = spec.component == "edge" and files.keys() >= _EDGE_CONFIG_FILES
        if spec.component == "admin":
            _validate_admin_payload(bundle, files, ca_sha256)
        if has_edge_config:
            _check_edge_payload(bundle, files, ca_sha256)
        if is_center and CENTER_TEMPLATE_PATH in files:
            template = _validate_center_template(
                _read_entry(bundle, files[CENTER_TEMPLATE_PATH]), spec.version
            )
            tls = _require_mapping(template.get("tls"), "Center 模板.tls")
            pem = _require_text(tls.get("ca_pem"), "Center 模板.tls.ca_pem")
            if _read_entry(bundle, files[CENTER_CA_PATH]).strip() != pem.encode().strip():
                raise VerifyError("Center 包内 CA 与部署模板不一致")
            if expected_center_id is not None:
                template_id = _require_text(template.get("center_id"), "Center 模板.center_id")
                if expected_center_id.upper() != template_id.upper():
                    raise VerifyError("Center 模板.center_id 与目标站点不符")
            if ca_sha256 is not None:
                _validate_pinned_ca(pem, tls.get("verify"), ca_sha256, "Center 模板.tls")
        elif is_center and expected_center_id is not None:
            raise VerifyError("包内缺少 Center 占位符模板")
        if ca_sha256 is not None:
            if spec.component == "edge" and not has_edge_config:
                raise VerifyError("edge 包缺少配置或启动脚本")
            _validate_release_payload(bundle, files, spec, ca_sha256)

        try:
            sums_text = _read_entry(bundle, files["SHA256SUMS"]).decode("utf-8")
        except UnicodeDecodeError:
            raise VerifyError("SHA256SUMS 不是 UTF-8 文本") from None

        hashes: dict[str, str] = {}
        sizes: dict[str, int] = {}
        hashes["manifest.json"] = hashlib.sha256(manifest_bytes).hexdigest()
        sizes["manifest.json"] = len(manifest_bytes)
        for relative, info in files.items():
            if relative in {"manifest.json", "SHA256SUMS"}:
                continue
            digest, size = _hash_entry(bundle, info, reject_client_token=is_center)
            hashes[relative] = digest
            sizes[relative] = size

        _validate_manifest_files(manifest, spec, payload, files, hashes, sizes)
        _validate_checksums(sums_text, payload, hashes)

        for relative, info in files.items():
            expected_mode = _expected_mode(spec.component, spec.platform, relative)
            if _zip_mode(info) != expected_mode:
                raise VerifyError(f"{relative} 权限必须是 {expected_mode:04o}")
        return center_id


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验 CogLink v2 交付包")
    parser.add_argument("--release", type=Path, default=DEFAULT_RELEASE)
    parser.add_argument("--packages", type=Path)
    parser.add_argument("--component", choices=sorted(set(GROUPS.values())))
    parser.add_argument("--entry", action="append", help="仅校验指定的清单条目，可重复传入")
    parser.add_argument("--check-version", help="断言 --component 的发布版本")
    parser.add_argument("--expect-center-id", default=None)
    parser.add_argument(
        "--expect-center-url", nargs="?", default=argparse.SUPPRESS,
        help="校验绑定 Center 的包的 HTTPS 端点（须带端口）；省略参数值时读取 CENTER_URL",
    )
    parser.add_argument("--expect-ca-sha256", help="强制检查包内模板及证书的 SHA256 指纹")
    edge_layout = parser.add_mutually_exclusive_group()
    edge_layout.add_argument(
        "--edge-single-file", action="store_true", help="要求 Edge 单文件交付格式（默认，可省略）"
    )
    edge_layout.add_argument(
        "--legacy-edge-config", action="store_true", help="允许带 manifest 的历史 Edge 包布局"
    )
    args = parser.parse_args(argv)
    check_center_url = hasattr(args, "expect_center_url")
    if check_center_url and args.packages is None:
        parser.error("--expect-center-url requires --packages")
    ca_sha256 = None
    if args.expect_ca_sha256 is not None:
        ca_sha256 = args.expect_ca_sha256.replace(":", "").lower()
        if _HEX_RE.fullmatch(ca_sha256) is None:
            parser.error("--expect-ca-sha256 must be a SHA256 fingerprint")

    expected_center_url = None
    try:
        if check_center_url:
            default_port = 443 if args.component == "center" else None
            if args.expect_center_url is None:
                expected_center_url = _validate_center_url(
                    os.environ.get("CENTER_URL"), "CENTER_URL", default_port=default_port
                )
            else:
                expected_center_url = _validate_center_url(
                    args.expect_center_url, "--expect-center-url", default_port=default_port
                )
        release = load_release(args.release)
        if args.check_version is not None:
            if args.component is None:
                parser.error("--check-version requires --component")
            expected = release.group_version(args.component)
            if args.check_version != expected:
                raise VerifyError(f"{args.component} 的发布版本必须为 {expected}")
            if args.packages is None:
                print(f"{args.component}={expected}")
                return 0
    except VerifyError as exc:
        print(f"FAIL release: {exc}")
        return 1

    expected_center_id = args.expect_center_id
    if expected_center_id is not None:
        expected_center_id = expected_center_id.strip()
        if _ULID_RE.fullmatch(expected_center_id.upper()) is None:
            print("FAIL release: --expect-center-id 必须是 26 字符 ULID")
            return 1

    if args.packages is None:
        parser.error("--packages is required for archive verification")
    packages_dir = args.packages.expanduser()
    if not packages_dir.is_dir():
        print(f"FAIL packages: 目录不存在：{packages_dir}")
        return 1

    selected = tuple(
        spec
        for spec in release.components
        if (args.component is None or GROUPS[spec.component] == args.component)
        and (not args.entry or spec.key in args.entry)
    )
    if not selected or (args.entry and set(args.entry) != {spec.key for spec in selected}):
        print("FAIL release: 未找到全部选定的清单条目")
        return 1
    failures = 0
    requested_center_id = expected_center_id
    for spec in selected:
        artifact = spec.artifact.replace("<version>", spec.version)
        try:
            center_id = verify_package(
                spec, release, packages_dir,
                expected_center_id=(
                    requested_center_id if spec.component == "center" else expected_center_id
                ),
                ca_sha256=ca_sha256,
                edge_single_file=args.edge_single_file,
                legacy_edge_config=args.legacy_edge_config,
                expected_center_url=expected_center_url,
            )
        except VerifyError as exc:
            print(f"FAIL {artifact}: {exc}")
            failures += 1
            continue
        print(f"OK   {artifact}")
        if spec.center_bound and expected_center_id is None and center_id is not None:
            expected_center_id = center_id

    if failures:
        print(f"FAIL {failures} package(s)")
        return 1
    print(f"OK   {len(selected)} package(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
