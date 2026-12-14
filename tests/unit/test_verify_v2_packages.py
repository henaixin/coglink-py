"""v2 release manifest and package verifier."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import ssl
import stat
import sys
import zipfile
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest
import yaml

import coglink

ROOT = Path(__file__).resolve().parents[2]
VERSION = coglink.__version__
CENTER_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
OTHER_CENTER_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
CENTER_INFO = f"""\
schema: coglink.center-info/v1
version: "{VERSION}"
tls:
  ca_pem: |
    fixture CA
tokens:
  edge_enroll: __EDGE_ENROLL_TOKEN__
  admin_token: __ADMIN_TOKEN__
  admin_passwd: coglink
"""
EDGE_ENROLL_TOKEN = "edge_enroll-" + "a1" * 16
EDGE_TOKEN_PLACEHOLDER = "edge_enroll-" + "0" * 32
EDGE_CONFIG_YAML = (
    "version: 1\n"
    "agent:\n"
    "  name: edge\n"
    "  state_dir: state\n"
    "tokens:\n"
    f"  edge_token: {EDGE_TOKEN_PLACEHOLDER}\n"
).encode()
ADMIN_TOKEN = "admin-" + "b2" * 16

SPECS = {
    "center-amd64": {
        "component": "center",
        "platform": "linux-amd64",
        "artifact": "CogLink-Center-<version>-linux-amd64.zip",
        "center_bound": False,
    },
    "center-arm64": {
        "component": "center",
        "platform": "linux-arm64",
        "artifact": "CogLink-Center-<version>-linux-arm64.zip",
        "center_bound": False,
    },
    "client-mcp-linux": {
        "component": "client-mcp",
        "platform": "linux-x86_64",
        "artifact": "CogLink-Client-MCP-<version>-linux-x86_64.zip",
        "center_bound": True,
    },
    "client-mcp-windows": {
        "component": "client-mcp",
        "platform": "windows-x86_64",
        "artifact": "CogLink-Client-MCP-<version>-windows-x86_64.zip",
        "center_bound": True,
    },
    "client-skill": {
        "component": "client-skill",
        "platform": "any",
        "artifact": "CogLink-Client-Skill-<version>.zip",
        "center_bound": True,
    },
    "admin": {
        "component": "admin",
        "platform": "any",
        "artifact": "CogLink-Admin-<version>.zip",
        "center_bound": True,
    },
    "edge-linux": {
        "component": "edge",
        "platform": "linux-x86_64",
        "artifact": "CogLink-Edge-<version>-linux-x86_64.zip",
        "center_bound": True,
    },
    "edge-linux-arm64": {
        "component": "edge",
        "platform": "linux-arm64",
        "artifact": "CogLink-Edge-<version>-linux-arm64.zip",
        "center_bound": True,
    },
    "edge-windows": {
        "component": "edge",
        "platform": "windows-x86_64",
        "artifact": "CogLink-Edge-<version>-windows-x86_64.zip",
        "center_bound": True,
    },
    "edge-windows-console": {
        "component": "edge",
        "platform": "windows-x86_64",
        "artifact": "CogLink-Edge-<version>-windows-x86_64-console.zip",
        "center_bound": True,
    },
}

SECRETS = {
    "center": (False, "none"),
    "client-mcp": (True, "edit-yaml"),
    "client-skill": (False, "none"),
    "admin": (False, "edit-yaml"),
    "edge": (True, "rebuild"),
}


def _load_verifier() -> ModuleType:
    path = ROOT / "tools" / "verify_v2_packages.py"
    spec = importlib.util.spec_from_file_location("coglink_tools_verify_v2", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def verifier() -> ModuleType:
    return _load_verifier()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _payload(key: str) -> dict[str, tuple[bytes, int]]:
    spec = SPECS[key]
    component = spec["component"]
    platform = spec["platform"]
    if component == "center":
        arch = platform.removeprefix("linux-")
        return {
            f"images/coglink-center-{VERSION}-linux-{arch}.tar": (b"fake-image", 0o644),
            "compose.yaml": (b"services: {}\n", 0o644),
            "install.sh": (b"#!/bin/sh\n", 0o755),
            "uninstall.sh": (b"#!/bin/sh\n", 0o755),
            "center.yaml.example": (b"version: 1\n", 0o644),
            "images/certs/coglink-center-ca.crt": (b"fake-ca\n", 0o644),
        }
    if component == "client-mcp":
        binary, magic = {
            "linux-x86_64": ("bin/coglink-client", b"\x7fELF"),
            "windows-x86_64": ("bin/coglink-client.exe", b"MZ"),
        }[platform]
        return {
            binary: (magic, 0o755),
            "config/client.yaml": (b"version: 1\n", 0o600),
        }
    if component == "client-skill":
        return {
            "skills/coglink/SKILL.md": (b"# coglink\n", 0o644),
            "skills/_shared/common.md": (b"# common\n", 0o644),
        }
    if component == "admin":
        return {
            "admin.yaml": (
                b"version: 1\ncredentials:\n  admin_token: admin-" + b"0" * 32 + b"\n",
                0o600,
            ),
            "skills/coglink-admin/SKILL.md": (b"# admin\n", 0o644),
            "skills/coglink-admin/scripts/helper.sh": (b"#!/bin/sh\n", 0o755),
        }
    if component == "edge":
        # 2.1.0（CORE-59）：包内固定带占位符配置与两个平台的启动脚本。
        # Windows 包不保留 +x（zip 由 Windows 打包），Linux 包必须可执行。
        sh_mode = 0o644 if platform == "windows-x86_64" else 0o755
        config_and_scripts = {
            "edge.yaml": (EDGE_CONFIG_YAML, 0o644),
            "start-edge.sh": (b'#!/bin/sh\n./coglink-edge run --config edge.yaml\n', sh_mode),
            "start-edge.cmd": (b"@echo off\r\ncoglink-edge.exe run --config edge.yaml\r\n", 0o644),
        }
        if platform in {"linux-x86_64", "linux-arm64"}:
            return {"coglink-edge": (b"\x7fELF", 0o755), **config_and_scripts}
        files = {
            "coglink-edge.exe": (b"MZwindowed", 0o755),
            "coglink-edge-console.exe": (b"MZconsole", 0o755),
            "putty/plink.exe": (b"MZplink", 0o755),
            "putty/pscp.exe": (b"MZpscp", 0o755),
            "putty/puttygen.exe": (b"MZputtygen", 0o755),
            "putty/LICENSE.txt": (b"license", 0o644),
            **config_and_scripts,
        }
        if key == "edge-windows-console":
            del files["coglink-edge.exe"]
        return files
    raise AssertionError(component)


def _release_payload(keys: list[str] | None = None) -> dict[str, object]:
    selected = keys if keys is not None else list(SPECS)
    return {
        "schema": "coglink.release/v2",
        "version": VERSION,
        "api_version": "v1",
        "components": {key: dict(SPECS[key], version=VERSION) for key in selected},
    }


def _write_release(
    tmp_path: Path,
    keys: list[str] | None = None,
    *,
    version: str = VERSION,
    api_version: str = "v1",
) -> Path:
    payload = _release_payload(keys)
    payload["version"] = version
    payload["api_version"] = api_version
    path = tmp_path / "release.yaml"
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    return path


def _manifest(
    key: str,
    payload: dict[str, tuple[bytes, int]],
    *,
    center_id: str = CENTER_ID,
    overrides: dict[str, object] | None = None,
    mode_overrides: dict[str, str] | None = None,
) -> dict[str, object]:
    spec = SPECS[key]
    component = spec["component"]
    embedded, rotation = SECRETS[component]
    files = []
    for relative, (data, mode) in sorted(payload.items()):
        rendered_mode = f"{mode:04o}"
        if mode_overrides and relative in mode_overrides:
            rendered_mode = mode_overrides[relative]
        files.append(
            {
                "path": relative,
                "size": len(data),
                "sha256": _sha(data),
                "mode": rendered_mode,
            }
        )
    manifest: dict[str, object] = {
        "schema": "coglink.package/v2",
        "component": component,
        "version": VERSION,
        "center_id": None if component == "center" else center_id,
        "api_version": "v1",
        "platform": spec["platform"],
        "built_at": "2026-11-25T00:00:00Z",
        "commit": "deadbeef",
        "reproducible": False,
        "secrets": {"embedded": embedded, "rotation": rotation},
        "files": files,
    }
    if overrides:
        manifest.update(overrides)
    return manifest


def _zip_info(name: str, mode: int) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.create_system = 3
    file_type = mode if mode & 0o170000 else stat.S_IFREG | mode
    info.external_attr = file_type << 16
    info.compress_type = zipfile.ZIP_DEFLATED
    return info


def _build_package(
    packages: Path,
    key: str,
    *,
    center_id: str = CENTER_ID,
    payload: dict[str, tuple[bytes, int]] | None = None,
    manifest_overrides: dict[str, object] | None = None,
    manifest_mode_overrides: dict[str, str] | None = None,
    actual_mode_overrides: dict[str, int] | None = None,
    checksum_overrides: dict[str, str] | None = None,
    top_prefix: str | None = None,
    extra_entries: list[tuple[str, bytes, int]] | None = None,
    version: str = VERSION,
    include_data: bool = True,
) -> Path:
    spec = SPECS[key]
    artifact = spec["artifact"].replace("<version>", version)
    stem = artifact[:-4]
    prefix = f"{top_prefix or stem}/"
    payload = payload if payload is not None else _payload(key)
    manifest = _manifest(
        key,
        payload,
        center_id=center_id,
        overrides={"version": version, **(manifest_overrides or {})},
        mode_overrides=manifest_mode_overrides,
    )
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"

    hashes = {relative: _sha(data) for relative, (data, _mode) in payload.items()}
    hashes["manifest.json"] = _sha(manifest_bytes)
    lines = []
    for relative in sorted(hashes):
        digest = (
            checksum_overrides.get(relative, hashes[relative])
            if checksum_overrides
            else hashes[relative]
        )
        lines.append(f"{digest}  {relative}")
    sums_bytes = ("\n".join(lines) + "\n").encode("utf-8")

    actual_modes = actual_mode_overrides or {}
    entries: list[tuple[str, bytes, int]] = []
    for relative, (data, mode) in payload.items():
        entries.append((f"{prefix}{relative}", data, actual_modes.get(relative, mode)))
    entries.append((f"{prefix}manifest.json", manifest_bytes, 0o644))
    entries.append((f"{prefix}SHA256SUMS", sums_bytes, 0o644))
    if spec["component"] == "center" and include_data:
        entries.append((f"{prefix}data/", b"", stat.S_IFDIR | 0o755))
    entries.extend(extra_entries or [])

    archive = packages / artifact
    archive.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name, data, mode in entries:
            bundle.writestr(_zip_info(name, mode), data)
    return archive


def _run(
    verifier: ModuleType,
    release: Path,
    packages: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    expect_center_id: str | None = None,
    expect_center_url: str | None = None,
    legacy_edge_config: bool = False,
) -> tuple[int, str]:
    argv = ["--release", str(release), "--packages", str(packages)]
    if expect_center_id is not None:
        argv.extend(["--expect-center-id", expect_center_id])
    if expect_center_url is not None:
        argv.extend(["--expect-center-url", expect_center_url])
    if legacy_edge_config:
        argv.append("--legacy-edge-config")
    code = verifier.main(argv)
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def _one_component(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    key: str,
    *,
    legacy_edge_config: bool = False,
    **build: object,
) -> tuple[int, str, Path, Path]:
    packages = tmp_path / "packages"
    release = _write_release(tmp_path, [key])
    _build_package(packages, key, **build)
    code, output = _run(verifier, release, packages, capsys, legacy_edge_config=legacy_edge_config)
    return code, output, release, packages


def test_center_package_accepts_deployment_template(verifier, tmp_path, capsys):
    payload = _payload("center-amd64")
    payload[verifier.CENTER_TEMPLATE_PATH] = (CENTER_INFO.encode(), 0o600)
    pem = yaml.safe_load(CENTER_INFO)["tls"]["ca_pem"]
    payload[verifier.CENTER_CA_PATH] = (pem.encode(), 0o644)
    code, output, *_ = _one_component(verifier, tmp_path, capsys, "center-amd64", payload=payload)
    assert code == 0, output


@pytest.mark.parametrize("template", [True, False])
def test_center_expect_id_checks_template_without_ca_flag(
    verifier: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str], template: bool,
) -> None:
    key = "center-amd64"
    payload = _payload(key)
    if template:
        center_info = f"center_id: {CENTER_ID}\n{CENTER_INFO}"
        payload[verifier.CENTER_TEMPLATE_PATH] = (center_info.encode(), 0o600)
        payload[verifier.CENTER_CA_PATH] = (b"fixture CA\n", 0o644)
    release = _write_release(tmp_path, [key])
    packages = tmp_path / "packages"
    _build_package(packages, key, payload=payload)
    code, output = _run(verifier, release, packages, capsys, expect_center_id=OTHER_CENTER_ID)
    assert code == 1
    assert ("与目标站点不符" if template else "缺少 Center 占位符模板") in output
    if template:
        code, output = _run(verifier, release, packages, capsys, expect_center_id=CENTER_ID)
        assert code == 0, output


@pytest.mark.parametrize(
    ("center_info", "error"),
    [
        (CENTER_INFO.replace("__EDGE_ENROLL_TOKEN__", EDGE_ENROLL_TOKEN), "含真令牌"),
        (f"{CENTER_INFO}# {EDGE_ENROLL_TOKEN}\n", "含真令牌"),
        (f'{CENTER_INFO}extra: "\\x65{EDGE_ENROLL_TOKEN[1:]}"\n', "含真令牌"),
        (CENTER_INFO.replace("__ADMIN_TOKEN__", ADMIN_TOKEN), "含真令牌"),
        (CENTER_INFO.replace("admin_passwd: coglink", "admin_passwd: changed"), "模板值不符"),
        (f"{CENTER_INFO}  client_id: legacy\n", "模板值不符"),
        (CENTER_INFO.replace(f'version: "{VERSION}"', 'version: "9.9.9"'), "与包版本"),
        (f"{CENTER_INFO}extra: [{ADMIN_TOKEN}\n", "有效的 UTF-8 YAML"),
    ],
)
def test_package_rejects_invalid_center_info_without_printing_tokens(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    center_info: str,
    error: str,
) -> None:
    key = "center-amd64"
    payload = _payload(key)
    payload[verifier.CENTER_TEMPLATE_PATH] = (center_info.encode(), 0o600)
    code, output, *_ = _one_component(verifier, tmp_path, capsys, key, payload=payload)
    assert code == 1
    assert error in output
    assert EDGE_ENROLL_TOKEN not in output
    assert ADMIN_TOKEN not in output


def test_repo_release_v2_manifest_is_valid(verifier: ModuleType) -> None:
    assert verifier.DEFAULT_RELEASE == ROOT / "release.yaml"
    release = verifier.load_release(verifier.DEFAULT_RELEASE)

    assert release.version == "2.2.0"
    assert {component.version for component in release.components} == {release.version}
    assert release.api_version == "v1"
    assert {
        component.key: {
            "component": component.component,
            "platform": component.platform,
            "artifact": component.artifact,
            "center_bound": component.center_bound,
        }
        for component in release.components
    } == SPECS


def test_valid_all_components_pass(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    packages = tmp_path / "packages"
    release = _write_release(tmp_path)
    for key in SPECS:
        _build_package(packages, key)

    code, output = _run(verifier, release, packages, capsys, legacy_edge_config=True)

    assert code == 0, output
    assert "FAIL" not in output
    assert output.count("OK   CogLink-") == len(SPECS)


def test_independent_versions_check_their_own_dispatch_and_package(
    verifier: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    packages = tmp_path / "packages"
    release = tmp_path / "release.yaml"
    major_minor, patch = VERSION.rsplit(".", 1)
    versions = {
        "center": VERSION,
        "client": f"{major_minor}.{int(patch) + 1}",
        "edge": f"{major_minor}.{int(patch) + 2}",
    }
    payload = _release_payload()
    for key, spec in payload["components"].items():
        spec["version"] = versions[verifier.GROUPS[spec["component"]]]
        _build_package(packages, key, version=spec["version"])
    release.write_text(yaml.safe_dump(payload), encoding="utf-8")
    assert _run(verifier, release, packages, capsys, legacy_edge_config=True)[0] == 0

    for component, version in versions.items():
        args = ["--release", str(release), "--component", component, "--check-version"]
        assert verifier.main([*args, version]) == 0
        assert verifier.main([*args, f"{major_minor}.{int(patch) + 3}"]) == 1

    _build_package(
        packages,
        "edge-linux",
        version=versions["edge"],
        manifest_overrides={"version": versions["client"]},
    )
    code, output = _run(verifier, release, packages, capsys, legacy_edge_config=True)
    assert code == 1
    assert "manifest.version" in output

    payload["version"] = versions["client"]
    release.write_text(yaml.safe_dump(payload), encoding="utf-8")
    with pytest.raises(verifier.VerifyError, match="center 版本不一致"):
        verifier.load_release(release)


def test_enrollment_template_client_manifest_passes(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, output, _release, _packages = _one_component(
        verifier,
        tmp_path,
        capsys,
        "client-mcp-linux",
        manifest_overrides={
            "secrets": {"embedded": False, "rotation": "enrollment"},
        },
    )

    assert code == 0
    assert "OK   CogLink-Client-MCP-" in output


def test_client_manifest_secret_mode_must_be_documented(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, output, _release, _packages = _one_component(
        verifier,
        tmp_path,
        capsys,
        "client-mcp-linux",
        manifest_overrides={
            "secrets": {"embedded": False, "rotation": "edit-yaml"},
        },
    )

    assert code == 1
    assert "manifest.secrets" in output


@pytest.mark.parametrize("valid_pin", [True, False])
def test_client_checks_ca_without_site_template(verifier, tmp_path, capsys, valid_pin):
    key = "client-mcp-linux"
    ca_path = ROOT / "ops/packaging/certs/coglink-center-ca.crt"
    pem = ca_path.read_text(encoding="utf-8")
    pin = _sha(ssl.PEM_cert_to_DER_cert(pem)) if valid_pin else "0" * 64
    payload = _payload(key)
    payload["config/client.yaml"] = (
        yaml.safe_dump({"center": {"ca_pem": pem, "tls_verify": True}}).encode(),
        0o600,
    )
    packages = tmp_path / "packages"
    _build_package(packages, key, payload=payload)
    release = _write_release(tmp_path, [key])

    result = verifier.main([
        "--release", str(release), "--packages", str(packages), "--expect-ca-sha256", pin,
        "--expect-center-id", CENTER_ID,
    ])
    assert result == (0 if valid_pin else 1)
    if not valid_pin:
        assert "SHA256 指纹不符" in capsys.readouterr().out


def test_client_rejects_standalone_ca(verifier, tmp_path, capsys):
    key = "client-mcp-linux"
    payload = _payload(key)
    payload["certs/coglink-center-ca.crt"] = (b"extra-ca\n", 0o644)
    packages = tmp_path / "packages"
    _build_package(packages, key, payload=payload)
    release = _write_release(tmp_path, [key])

    code, output = _run(verifier, release, packages, capsys)

    assert code == 1
    assert "包文件集不符" in output
    assert "certs/coglink-center-ca.crt" in output


def test_missing_artifact_fails(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    packages = tmp_path / "packages"
    release = _write_release(tmp_path, ["edge-linux"])
    archive = _build_package(packages, "edge-linux")
    archive.unlink()

    code, output = _run(verifier, release, packages, capsys)

    assert code == 1
    assert "FAIL" in output
    assert "产物文件不存在" in output


def test_wrong_top_level_dir_fails(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, output, _release, _packages = _one_component(
        verifier, tmp_path, capsys, "edge-linux", top_prefix="WrongDir"
    )

    assert code == 1
    assert "顶层目录" in output


def test_verifier_placeholder_matches_runtime_constant() -> None:
    """校验器与运行期必须用同一个占位符；两边各写一份字面量必然漂移。"""
    from tools import verify_v2_packages as verifier_module

    from coglink.common.config import EDGE_TOKEN_PLACEHOLDER

    assert verifier_module._EDGE_TOKEN_PLACEHOLDER == EDGE_TOKEN_PLACEHOLDER


def test_edge_package_with_legacy_config_requires_opt_in(verifier, tmp_path, capsys):
    code, output, release, packages = _one_component(verifier, tmp_path, capsys, "edge-linux")

    assert code == 1
    assert all(name in output for name in ("edge.yaml", "start-edge.sh", "start-edge.cmd"))
    assert "--legacy-edge-config" in output

    code, output = _run(verifier, release, packages, capsys, legacy_edge_config=True)
    assert code == 0, output
    assert "OK   CogLink-Edge-" in output


@pytest.mark.parametrize(("key", "binary", "variant", "require_putty"), [
    ("edge-linux", "coglink-edge", "", False),
    ("edge-linux-arm64", "coglink-edge", "", False),
    ("edge-windows", "coglink-edge.exe", "gui", True),
    ("edge-windows-console", "coglink-edge-console.exe", "console", True),
])
def test_single_file_edge_passes_by_default(
    verifier, tmp_path, capsys, monkeypatch, key, binary, variant, require_putty,
):
    release = _write_release(tmp_path, [key])
    archive = tmp_path / SPECS[key]["artifact"].replace("<version>", VERSION)
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr(_zip_info(f"{archive.stem}/{binary}", 0o755), b"executable")

    def read_embedded_config(path, **kwargs):
        assert path.name == binary
        assert path.read_bytes() == b"executable"
        assert kwargs == {
            "platform": SPECS[key]["platform"], "version": VERSION, "variant": variant,
            "center_id": CENTER_ID, "require_putty": require_putty,
        }
        return CENTER_ID, {}

    spy = Mock(side_effect=read_embedded_config)
    monkeypatch.setattr(verifier, "read_embedded_config", spy)
    code, output = _run(verifier, release, tmp_path, capsys, expect_center_id=CENTER_ID)
    assert code == 0, output
    assert f"OK   {archive.name}" in output
    spy.assert_called_once()


@pytest.mark.parametrize("extra", ["edge.yaml", "manifest.json", "SHA256SUMS"])
def test_single_file_edge_rejects_extra_entries(verifier, tmp_path, capsys, extra):
    release = _write_release(tmp_path, ["edge-linux"])
    archive = tmp_path / SPECS["edge-linux"]["artifact"].replace("<version>", VERSION)
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr(_zip_info(f"{archive.stem}/coglink-edge", 0o755), b"executable")
        bundle.writestr(_zip_info(f"{archive.stem}/{extra}", 0o644), b"extra")

    code, output = _run(verifier, release, tmp_path, capsys)
    assert code == 1
    assert "Edge ZIP 必须恰好包含一个可执行文件" in output
    if extra == "edge.yaml":
        assert "edge.yaml" in output and "--legacy-edge-config" in output


def test_legacy_edge_package_without_config_files_passes(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """2.1.0 之前的历史 edge 包只有二进制，仍应按旧文件集放行（可复验）。"""
    payload = _payload("edge-linux")
    for name in ("edge.yaml", "start-edge.sh", "start-edge.cmd"):
        payload.pop(name)

    code, output, _release, _packages = _one_component(
        verifier,
        tmp_path,
        capsys,
        "edge-linux",
        legacy_edge_config=True,
        payload=payload,
    )

    assert code == 0, output


@pytest.mark.parametrize("missing", ["edge.yaml", "start-edge.sh", "start-edge.cmd"])
def test_partial_edge_config_files_fail(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    missing: str,
) -> None:
    """三件套要么全有要么全无；半套说明打包器漏写，必须拦住。"""
    payload = _payload("edge-linux")
    payload.pop(missing)

    code, output, _release, _packages = _one_component(
        verifier,
        tmp_path,
        capsys,
        "edge-linux",
        legacy_edge_config=True,
        payload=payload,
    )

    assert code == 1
    assert "不完整" in output


@pytest.mark.parametrize("extra", ["extra.txt", "coglink-edge-console.exe"])
def test_linux_edge_extra_file_fails(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra: str,
) -> None:
    payload = _payload("edge-linux")
    payload[extra] = (b"extra", 0o755)
    code, output, _release, _packages = _one_component(
        verifier,
        tmp_path,
        capsys,
        "edge-linux",
        legacy_edge_config=True,
        payload=payload,
    )

    assert code == 1
    assert "文件集不符" in output


@pytest.mark.parametrize(
    ("key", "overrides", "needle"),
    [
        ("edge-linux", {"component": "client-mcp"}, "manifest.component"),
        ("edge-linux", {"platform": "windows-x86_64"}, "manifest.platform"),
        ("edge-linux", {"version": "9.9.8"}, "manifest.version"),
        ("client-mcp-linux", {"api_version": "v9"}, "manifest.api_version"),
    ],
)
def test_wrong_manifest_fields_fail(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    key: str,
    overrides: dict[str, object],
    needle: str,
) -> None:
    code, output, _release, _packages = _one_component(
        verifier,
        tmp_path,
        capsys,
        key,
        legacy_edge_config=key.startswith("edge-"),
        manifest_overrides=overrides,
    )

    assert code == 1
    assert needle in output


def test_center_id_mix_fails(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    packages = tmp_path / "packages"
    release = _write_release(tmp_path, ["client-mcp-linux", "edge-linux"])
    _build_package(packages, "client-mcp-linux", center_id=CENTER_ID)
    _build_package(packages, "edge-linux", center_id=OTHER_CENTER_ID)

    code, output = _run(verifier, release, packages, capsys, legacy_edge_config=True)

    assert code == 1
    assert "manifest.center_id" in output


def test_expect_center_id_mismatch_fails(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    packages = tmp_path / "packages"
    release = _write_release(tmp_path, ["edge-linux"])
    _build_package(packages, "edge-linux", center_id=CENTER_ID)

    code, output = _run(
        verifier, release, packages, capsys,
        expect_center_id=OTHER_CENTER_ID, legacy_edge_config=True,
    )

    assert code == 1
    assert "manifest.center_id" in output


@pytest.mark.parametrize(
    ("expected", "actual"),
    [
        ("https://center.example:8443", "https://center.example:8443"),
        ("https://center.example:8443/", "https://center.example:8443"),
        ("https://center.example:8443", "https://center.example:8443/"),
        ("https://Center.Example:8443", "https://CENTER.example:8443/"),
        ("https://[2001:DB8::1]:8443", "https://[2001:db8::1]:8443/"),
    ],
)
def test_expect_center_url_matches(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    expected: str,
    actual: str,
) -> None:
    release = _write_release(tmp_path, ["edge-linux"])
    packages = tmp_path / "packages"
    _build_package(packages, "edge-linux", manifest_overrides={"center": {"public_url": actual}})
    monkeypatch.setenv("CENTER_URL", "https://other.example:443")

    code, output = _run(
        verifier, release, packages, capsys, expect_center_url=expected, legacy_edge_config=True
    )

    assert code == 0, output


@pytest.mark.parametrize("actual", ["https://other.example:8443", "https://center.example:443"])
def test_expect_center_url_mismatch_fails(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    actual: str,
) -> None:
    expected = "https://center.example:8443"
    release = _write_release(tmp_path, ["edge-linux"])
    packages = tmp_path / "packages"
    _build_package(packages, "edge-linux", manifest_overrides={"center": {"public_url": actual}})

    code, output = _run(
        verifier, release, packages, capsys, expect_center_url=expected, legacy_edge_config=True
    )

    assert code == 1
    assert "manifest.center.public_url" in output
    assert f"expected={expected} actual={actual}" in output


@pytest.mark.parametrize("actual", [None, "https://center.example", "https://center.example:65536"])
def test_expect_center_url_requires_valid_manifest_endpoint(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    actual: str | None,
) -> None:
    release = _write_release(tmp_path, ["edge-linux"])
    packages = tmp_path / "packages"
    overrides = None if actual is None else {"center": {"public_url": actual}}
    _build_package(packages, "edge-linux", manifest_overrides=overrides)
    monkeypatch.setenv("CENTER_URL", "https://center.example:8443")

    code, output = _run(verifier, release, packages, capsys, legacy_edge_config=True)
    assert code == 0, output

    code, output = _run(
        verifier, release, packages, capsys, expect_center_url="https://center.example:8443",
        legacy_edge_config=True,
    )
    assert code == 1
    assert "manifest.center.public_url" in output


@pytest.mark.parametrize(
    ("expected", "exit_code"),
    [("https://center.example:8443/", 0), ("https://center.example:443", 1), (None, 1)],
)
def test_expect_center_url_reads_release_environment(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    expected: str | None,
    exit_code: int,
) -> None:
    actual = "https://center.example:8443"
    release = _write_release(tmp_path, ["edge-linux"])
    packages = tmp_path / "packages"
    _build_package(packages, "edge-linux", manifest_overrides={"center": {"public_url": actual}})
    if expected is None:
        monkeypatch.delenv("CENTER_URL", raising=False)
    else:
        monkeypatch.setenv("CENTER_URL", expected)

    code = verifier.main([
        "--release", str(release), "--packages", str(packages),
        "--legacy-edge-config", "--expect-center-url",
    ])

    output = capsys.readouterr().out
    assert code == exit_code
    if expected is None:
        assert "FAIL release: CENTER_URL" in output
    elif exit_code:
        assert f"expected={expected} actual={actual}" in output


def test_expect_center_url_fails_for_single_file_edge_without_manifest(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    release = _write_release(tmp_path, ["edge-linux"])
    artifact = SPECS["edge-linux"]["artifact"].replace("<version>", VERSION)
    archive = tmp_path / artifact
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr(_zip_info(f"{archive.stem}/coglink-edge", 0o755), b"executable")

    expected = "https://center.example:8443"
    code, output = _run(verifier, release, tmp_path, capsys, expect_center_url=expected)

    assert code == 1
    assert "manifest.center.public_url" in output
    assert f"expected={expected} actual=<missing>" in output


def test_bad_checksum_fails(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, output, _release, _packages = _one_component(
        verifier,
        tmp_path,
        capsys,
        "edge-linux",
        legacy_edge_config=True,
        checksum_overrides={"coglink-edge": "0" * 64},
    )

    assert code == 1
    assert "SHA256SUMS 校验失败" in output


@pytest.mark.parametrize("relative", ["admin.yaml", "skills/coglink-admin/SKILL.md"])
def test_admin_archive_rejects_real_token_without_ca_pin(verifier, tmp_path, capsys, relative):
    payload = _payload("admin")
    data, mode = payload[relative]
    payload[relative] = (data + b"\n# " + ADMIN_TOKEN.encode() + b"\n", mode)
    code, output, _, _ = _one_component(verifier, tmp_path, capsys, "admin", payload=payload)
    assert code == 1
    assert relative in output
    assert ADMIN_TOKEN not in output


def test_admin_yaml_mode_mismatch_fails(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, output, _release, _packages = _one_component(
        verifier,
        tmp_path,
        capsys,
        "admin",
        actual_mode_overrides={"admin.yaml": 0o644},
    )

    assert code == 1
    assert "admin.yaml" in output
    assert "0600" in output


def test_client_yaml_mode_mismatch_fails(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, output, _release, _packages = _one_component(
        verifier,
        tmp_path,
        capsys,
        "client-mcp-linux",
        actual_mode_overrides={"config/client.yaml": 0o644},
    )

    assert code == 1
    assert "config/client.yaml" in output
    assert "0600" in output


@pytest.mark.parametrize(
    "entry_name",
    ["../evil.txt", "/absolute.txt", "C:/evil.txt"],
)
def test_unsafe_entry_paths_fail(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    entry_name: str,
) -> None:
    spec = SPECS["edge-linux"]
    stem = spec["artifact"].replace("<version>", VERSION)[:-4]
    full_name = entry_name if entry_name.startswith(("/", "C:")) else f"{stem}/{entry_name}"
    code, output, _release, _packages = _one_component(
        verifier,
        tmp_path,
        capsys,
        "edge-linux",
        extra_entries=[(full_name, b"x", 0o644)],
    )

    assert code == 1
    assert "路径" in output or "绝对" in output


@pytest.mark.filterwarnings("ignore:Duplicate name:UserWarning")
def test_duplicate_zip_entry_fails(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    spec = SPECS["edge-linux"]
    stem = spec["artifact"].replace("<version>", VERSION)[:-4]
    code, output, _release, _packages = _one_component(
        verifier,
        tmp_path,
        capsys,
        "edge-linux",
        extra_entries=[(f"{stem}/coglink-edge", b"duplicate", 0o755)],
    )

    assert code == 1
    assert "重复条目" in output


def test_symlink_zip_entry_fails(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    spec = SPECS["edge-linux"]
    stem = spec["artifact"].replace("<version>", VERSION)[:-4]
    code, output, _release, _packages = _one_component(
        verifier,
        tmp_path,
        capsys,
        "edge-linux",
        legacy_edge_config=True,
        extra_entries=[(f"{stem}/link", b"/etc/passwd", stat.S_IFLNK | 0o777)],
    )

    assert code == 1
    assert "符号链接" in output


@pytest.mark.parametrize(
    "extra", ["gen-secrets.sh", "gen-center-info.sh", "certs/", "data/center.yaml"]
)
def test_center_extra_entry_fails(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra: str,
) -> None:
    key = "center-amd64"
    payload = _payload(key)
    extra_entries = []
    if extra.endswith("/"):
        stem = SPECS[key]["artifact"].replace("<version>", VERSION)[:-4]
        extra_entries.append((f"{stem}/{extra}", b"", stat.S_IFDIR | 0o755))
    else:
        payload[extra] = (b"#!/bin/sh\n", 0o755)
    code, output, _, _ = _one_component(
        verifier, tmp_path, capsys, key, payload=payload, extra_entries=extra_entries
    )

    assert code == 1
    assert extra in output


def test_center_missing_data_directory_fails(
    verifier: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    code, output, _, _ = _one_component(
        verifier, tmp_path, capsys, "center-amd64", include_data=False
    )
    assert code == 1
    assert "缺少空 data/" in output


@pytest.mark.parametrize("missing", ["install.sh", "images/certs/coglink-center-ca.crt"])
def test_center_missing_required_file_fails(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    missing: str,
) -> None:
    payload = _payload("center-amd64")
    payload.pop(missing)
    code, output, _, _ = _one_component(
        verifier, tmp_path, capsys, "center-amd64", payload=payload
    )

    assert code == 1
    assert missing in output


def test_center_plaintext_token_in_image_fails_across_read_boundary(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = _payload("center-amd64")
    image = next(path for path in payload if path.startswith("images/"))
    token = b"client-" + b"a" * 32
    payload[image] = (b" " * (1024 * 1024 - 8) + token, 0o644)
    code, output, _, _ = _one_component(
        verifier, tmp_path, capsys, "center-amd64", payload=payload
    )

    assert code == 1
    assert "Center 包内含客户端令牌" in output
    assert token.decode() not in output


def test_admin_root_install_script_fails(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = _payload("admin")
    payload["install.sh"] = (b"#!/bin/sh\n", 0o755)
    code, output, _release, _packages = _one_component(
        verifier, tmp_path, capsys, "admin", payload=payload
    )

    assert code == 1
    assert "install.sh" in output


def test_client_skill_binary_file_fails(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = _payload("client-skill")
    payload["skills/coglink/tool.exe"] = (b"MZ", 0o644)
    code, output, _release, _packages = _one_component(
        verifier, tmp_path, capsys, "client-skill", payload=payload
    )

    assert code == 1
    assert "二进制" in output


def test_wrong_platform_binary_name_fails(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = {"coglink-edge.exe": (b"MZ", 0o755)}
    code, output, _release, _packages = _one_component(
        verifier, tmp_path, capsys, "edge-linux",
        legacy_edge_config=True,
        payload=payload,
    )

    assert code == 1
    assert "文件集不符" in output


@pytest.mark.parametrize(
    "missing",
    [
        "putty/plink.exe",
        "putty/pscp.exe",
        "putty/puttygen.exe",
        "putty/LICENSE.txt",
    ],
)
def test_windows_edge_requires_each_bundled_putty_file(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    missing: str,
) -> None:
    payload = _payload("edge-windows")
    del payload[missing]
    code, output, _, _ = _one_component(
        verifier, tmp_path, capsys, "edge-windows",
        legacy_edge_config=True,
        payload=payload,
    )
    assert code == 1
    assert "文件集不符" in output and missing in output
