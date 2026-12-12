"""v2 release manifest and package verifier."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import stat
import sys
import zipfile
from pathlib import Path
from types import ModuleType

import pytest
import yaml

import coglink

ROOT = Path(__file__).resolve().parents[2]
VERSION = coglink.__version__
CENTER_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
OTHER_CENTER_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
CENTER_URL = "https://center.example:8083"
OTHER_CENTER_URL = "https://other.example:10083"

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
    "admin": (True, "edit-yaml"),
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
            "gen-secrets.sh": (b"#!/bin/sh\n", 0o755),
            "gen-center-info.sh": (b"#!/bin/sh\n", 0o755),
            "center.yaml.example": (b"version: 1\n", 0o644),
            "certs/coglink-center-ca.crt": (b"fake-ca\n", 0o644),
        }
    if component == "client-mcp":
        binary, magic = {
            "linux-x86_64": ("bin/coglink-client", b"\x7fELF"),
            "windows-x86_64": ("bin/coglink-client.exe", b"MZ"),
        }[platform]
        return {
            binary: (magic, 0o755),
            "config/client.yaml": (b"version: 1\n", 0o600),
            "certs/coglink-center-ca.crt": (b"fake-ca\n", 0o644),
        }
    if component == "client-skill":
        return {
            "skills/coglink/SKILL.md": (b"# coglink\n", 0o644),
            "skills/_shared/common.md": (b"# common\n", 0o644),
        }
    if component == "admin":
        return {
            "admin.yaml": (b"version: 1\n", 0o600),
            "skills/coglink-admin/SKILL.md": (b"# admin\n", 0o644),
            "skills/coglink-admin/scripts/helper.sh": (b"#!/bin/sh\n", 0o755),
        }
    if component == "edge":
        if platform in {"linux-x86_64", "linux-arm64"}:
            return {"coglink-edge": (b"\x7fELF", 0o755)}
        files = {
            "coglink-edge.exe": (b"MZwindowed", 0o755),
            "coglink-edge-console.exe": (b"MZconsole", 0o755),
            "putty/plink.exe": (b"MZplink", 0o755),
            "putty/pscp.exe": (b"MZpscp", 0o755),
            "putty/puttygen.exe": (b"MZputtygen", 0o755),
            "putty/LICENSE.txt": (b"license", 0o644),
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
) -> tuple[int, str]:
    argv = ["--release", str(release), "--packages", str(packages)]
    if expect_center_id is not None:
        argv.extend(["--expect-center-id", expect_center_id])
    if expect_center_url is not None:
        argv.extend(["--expect-center-url", expect_center_url])
    code = verifier.main(argv)
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def _one_component(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    key: str,
    **build: object,
) -> tuple[int, str, Path, Path]:
    packages = tmp_path / "packages"
    release = _write_release(tmp_path, [key])
    _build_package(packages, key, **build)
    code, output = _run(verifier, release, packages, capsys)
    return code, output, release, packages


def test_repo_release_v2_manifest_is_valid(verifier: ModuleType) -> None:
    assert verifier.DEFAULT_RELEASE == ROOT / "release.yaml"
    release = verifier.load_release(verifier.DEFAULT_RELEASE)

    assert release.version == VERSION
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

    code, output = _run(verifier, release, packages, capsys)

    assert code == 0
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
    assert _run(verifier, release, packages, capsys)[0] == 0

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
    code, output = _run(verifier, release, packages, capsys)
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


@pytest.mark.parametrize("extra", ["edge.yaml", "coglink-edge-console.exe"])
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

    code, output = _run(verifier, release, packages, capsys)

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

    code, output = _run(verifier, release, packages, capsys, expect_center_id=OTHER_CENTER_ID)

    assert code == 1
    assert "manifest.center_id" in output


def test_expect_center_url_match_passes(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    keys = ["edge-linux", "client-mcp-linux", "client-skill", "admin", "center-amd64"]
    release = _write_release(tmp_path, keys)
    packages = tmp_path / "packages"
    for key in keys[:-1]:
        _build_package(packages, key, manifest_overrides={"center": {"public_url": CENTER_URL}})
    _build_package(packages, "center-amd64")

    code, output = _run(verifier, release, packages, capsys, expect_center_url=CENTER_URL + "/")

    assert code == 0, output
    assert "5 package(s)" in output


def test_expect_center_url_mismatch_fails(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    release = _write_release(tmp_path, ["edge-linux"])
    packages = tmp_path / "packages"
    _build_package(
        packages, "edge-linux", manifest_overrides={"center": {"public_url": OTHER_CENTER_URL}}
    )

    code, output = _run(
        verifier,
        release,
        packages,
        capsys,
        expect_center_id=CENTER_ID,
        expect_center_url=CENTER_URL,
    )

    assert code == 1
    assert "manifest.center.public_url 不匹配" in output
    assert OTHER_CENTER_URL in output
    assert CENTER_URL in output


def test_expect_center_url_missing_fails(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    release = _write_release(tmp_path, ["client-mcp-linux"])
    packages = tmp_path / "packages"
    _build_package(packages, "client-mcp-linux")

    code, output = _run(verifier, release, packages, capsys, expect_center_url=CENTER_URL)

    assert code == 1
    assert "manifest.center.public_url 缺失或为空" in output


@pytest.mark.parametrize(
    "url",
    [
        "http://center.example:8083",
        "https://user@center.example:8083",
        "https://center.example:8083/api/v1",
        "https://center.example:8083?foo=bar",
        "https://center.example:8083#fragment",
        "https://center.example",
        "https://center.example:0",
    ],
)
def test_expect_center_url_invalid_fails(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    url: str,
) -> None:
    release = _write_release(tmp_path, ["edge-linux"])

    code, output = _run(verifier, release, tmp_path, capsys, expect_center_url=url)

    assert code == 1
    assert "--expect-center-url 必须是 https://host:port" in output
    assert url not in output


def test_exported_package_rejects_mixed_center_info(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tools import export_skills_v2

    center_info = tmp_path / "center-info.yaml"
    center_info.write_text(
        yaml.safe_dump({
            "schema": "coglink.center-info/v1",
            "center_id": CENTER_ID,
            "version": VERSION,
            "api_version": "v1",
            "server": {"public_url": OTHER_CENTER_URL + "/"},
            "tokens": {"client_id": "fixture-client"},
        }),
        encoding="utf-8",
    )
    packages = tmp_path / "packages"
    release = _write_release(tmp_path, ["client-skill"])
    assert export_skills_v2.main([
        "--step", "client-skill", "--require-token-free", "--center-info", str(center_info),
        "--center-version", VERSION, "--version", VERSION, "--out", str(packages),
    ]) == 0
    capsys.readouterr()

    code, output = _run(
        verifier, release, packages, capsys,
        expect_center_id=CENTER_ID, expect_center_url=CENTER_URL,
    )
    assert code == 1
    assert f"实际 {OTHER_CENTER_URL!r}，期望 {CENTER_URL!r}" in output

    code, output = _run(
        verifier, release, packages, capsys,
        expect_center_id=CENTER_ID, expect_center_url=OTHER_CENTER_URL,
    )
    assert code == 0, output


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
        checksum_overrides={"coglink-edge": "0" * 64},
    )

    assert code == 1
    assert "SHA256SUMS 校验失败" in output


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
        extra_entries=[(f"{stem}/link", b"/etc/passwd", stat.S_IFLNK | 0o777)],
    )

    assert code == 1
    assert "符号链接" in output


def test_center_missing_gen_secrets_fails(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = _payload("center-amd64")
    payload.pop("gen-secrets.sh")
    code, output, _release, _packages = _one_component(
        verifier, tmp_path, capsys, "center-amd64", payload=payload
    )

    assert code == 1
    assert "gen-secrets.sh" in output


def test_center_missing_gen_center_info_fails(
    verifier: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = _payload("center-amd64")
    payload.pop("gen-center-info.sh")
    code, output, _release, _packages = _one_component(
        verifier, tmp_path, capsys, "center-amd64", payload=payload
    )

    assert code == 1
    assert "gen-center-info.sh" in output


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
        verifier, tmp_path, capsys, "edge-linux", payload=payload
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
    code, output, _, _ = _one_component(verifier, tmp_path, capsys, "edge-windows", payload=payload)
    assert code == 1
    assert "文件集不符" in output and missing in output
