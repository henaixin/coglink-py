"""v2 Edge zip exporter."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import ssl
import stat
import sys
import zipfile
from dataclasses import replace
from pathlib import Path
from types import ModuleType

import pytest
import yaml
from tools import verify_v2_packages as verifier
from tools.prepare_release_center_info import main as prepare_site_metadata

ROOT = Path(__file__).resolve().parents[2]
VERSION = "9.9.9"
CENTER_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
CLIENT_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
CLIENT_TOKEN = "client-" + "a" * 32
EDGE_TOKEN = "edge_enroll-" + "b" * 32
ADMIN_TOKEN = "admin-" + "c" * 32
WINDOWS_CONSOLE = "coglink-edge-console.exe"
PUBLIC_URL = "https://center.example:10083"
EDGE_WS_URL = "wss://center.example:10083/ws/v1/edge"
EDGE_ENROLL_URL = "https://center.example:10083/api/v1/edge/enroll"
CA_PEM = """-----BEGIN CERTIFICATE-----
MIIDNTCCAh2gAwIBAgIUMCUejeiiBZkLmRwOIuQlECILgJ0wDQYJKoZIhvcNAQEL
BQAwITEfMB0GA1UEAwwWQ29nTGluayBJbmxpbmUgVGVzdCBDQTAgFw0yNjExMjQx
NDMzMzBaGA8yMTI2MTAzMTE0MzMzMFowITEfMB0GA1UEAwwWQ29nTGluayBJbmxp
bmUgVGVzdCBDQTCCASIwDQYJKoZIhvcNAQEBBQADggEPADCCAQoCggEBAKWGqk/Y
4lSJN7s5h+aCHBCSYvcTxzUcgUzrjQsPSLeIg9mFn8aiNxMLTFlqWiahuKyDZ3mm
KVHcVYmlrziYgMP7cQXmOroDIEsvxPH1/4fbyPMU1Dt47H1c23JSZHtdvpjjgp50
BiWMEjSeY9BUanl81niHfr97JXBwu2ollSb6/2m8pDcQBKjSgT/B6yTTzjtOYVRx
YLKJGq6coqloc1Rqytqwlah7+C7XR+QjGN/grT4oM/cDRczfp0SEFluX8pA2YTpN
+vPv3G8ohrcHh9AKrLtB6/YMhHHx1PmxJk1JeZ4bfAJssTcghVEpWLZc4e7pB+hz
i1GZ6u21ncoUks0CAwEAAaNjMGEwHQYDVR0OBBYEFAxWtYC7u0bZlvUx2AX9Cjdy
TWHSMB8GA1UdIwQYMBaAFAxWtYC7u0bZlvUx2AX9CjdyTWHSMA8GA1UdEwEB/wQF
MAMBAf8wDgYDVR0PAQH/BAQDAgEGMA0GCSqGSIb3DQEBCwUAA4IBAQBBXUqnUuVF
TxVh4z1CX2hkXjiqroooLarwkt7uMH3l3qTb1jvMOKF+/KLfoW1/slkpvL6GHWWu
CyK0OcP4e8bEiQKRY5InShoG45XAKzmuaj4SlDJghSOAibAJS2kTwngNK+2bmUy6
4F6i0xFBB5JVVGasSjHpvHtaYwmi8lVWWZ7olhCaUeXZ71Rzmsm1hIleCNHFmsLL
630CLmKQOjyiAotW/2X8B6N4Sdos6nXsIfw/Ll0ucH9AIeo802Kex6N+5JQ6U60I
adS+YV5AjwoQMwwaOWF2fievIhFADC7bhRFRJr/BU2jQxQr5dR17AYrHMEvk8x2k
6Da+vlIjurhW
-----END CERTIFICATE-----
"""

PLATFORM = {
    "linux-x86_64": {
        "binary": "coglink-edge",
        "state_dir": "state",
        "releases_dir": "releases",
        "current_link": "current",
        "previous_link": "previous",
        "logs_dir": "logs",
        "serial_allow": ["/dev/ttyUSB*", "/dev/ttyACM*"],
        "magic": b"\x7fELF" + b"\x00" * 64,
    },
    "windows-x86_64": {
        "binary": "coglink-edge.exe",
        "state_dir": "state",
        "releases_dir": "releases",
        "current_link": "current",
        "previous_link": "previous",
        "logs_dir": "logs",
        "serial_allow": [],
        "magic": b"MZ" + b"\x00" * 66,
    },
}
PLATFORM["linux-arm64"] = PLATFORM["linux-x86_64"]


def _load_exporter() -> ModuleType:
    path = ROOT / "tools" / "export_edge_v2.py"
    spec = importlib.util.spec_from_file_location("coglink_tools_export_edge_v2", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def exporter() -> ModuleType:
    return _load_exporter()


def _center_info_payload() -> dict[str, object]:
    return {
        "schema": "coglink.center-info/v1",
        "center_id": CENTER_ID,
        "version": VERSION,
        "api_version": "v1",
        "generated_at": "2026-11-24T00:00:00.000Z",
        "server": {
            "public_url": PUBLIC_URL,
            "client_ws_url": "wss://center.example:10083/ws/v1/client",
            "edge_ws_url": EDGE_WS_URL,
            "api_url": "https://center.example:10083/api/v1",
            "edge_enroll_url": EDGE_ENROLL_URL,
        },
        "tls": {"verify": True, "ca_pem": CA_PEM},
        "tokens": {
            "client_id": CLIENT_ID,
            "client_token": CLIENT_TOKEN,
            "edge_enroll_token": EDGE_TOKEN,
            "admin_token": ADMIN_TOKEN,
        },
    }


def _write_center_info(path: Path, payload: dict[str, object] | None = None) -> Path:
    path.write_text(
        yaml.safe_dump(payload if payload is not None else _center_info_payload(), sort_keys=False),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


@pytest.fixture()
def center_info(tmp_path: Path) -> Path:
    return _write_center_info(tmp_path / "center-info.yaml")


def _binary(tmp_path: Path, platform: str) -> Path:
    path = tmp_path / PLATFORM[platform]["binary"]
    path.write_bytes(PLATFORM[platform]["magic"])
    if platform == "windows-x86_64":
        path.with_name(WINDOWS_CONSOLE).write_bytes(b"MZconsole")
    return path


def _export(
    exporter: ModuleType,
    center_info: Path,
    out: Path,
    *,
    platform: str,
    binary: Path,
    **overrides: object,
) -> Path:
    kwargs: dict[str, object] = {
        "center_info": center_info,
        "version": VERSION,
        "platform": platform,
        "binary": binary,
        "out": out,
    }
    kwargs.update(overrides)
    return exporter.export_edge(**kwargs)


def _zip_entries(archive: Path) -> set[str]:
    with zipfile.ZipFile(archive) as bundle:
        return {name for name in bundle.namelist() if not name.endswith("/")}


def _zip_modes(archive: Path) -> dict[str, int]:
    with zipfile.ZipFile(archive) as bundle:
        return {
            entry.filename: (entry.external_attr >> 16) & 0o777
            for entry in bundle.infolist()
            if not entry.is_dir()
        }


def _zip_read(archive: Path, name: str) -> bytes:
    with zipfile.ZipFile(archive) as bundle:
        return bundle.read(name)


#: 2.1.0（CORE-59）：包内自带含占位符的配置与两个平台的启动脚本。
EDGE_CONFIG_ENTRIES = frozenset({"edge.yaml", "start-edge.sh", "start-edge.cmd"})


def _expected_zip_entries(stem: str, platform: str) -> set[str]:
    names = _expected_binaries(platform) | EDGE_CONFIG_ENTRIES | {"manifest.json", "SHA256SUMS"}
    return {f"{stem}/{name}" for name in names}


def _expected_binaries(platform: str) -> set[str]:
    names = {PLATFORM[platform]["binary"]}
    if platform == "windows-x86_64":
        names.add(WINDOWS_CONSOLE)
    return names


def _assert_zip_shape(archive: Path, expected: set[str]) -> None:
    stem = archive.stem
    with zipfile.ZipFile(archive) as bundle:
        infos = bundle.infolist()
    names = [entry.filename for entry in infos]
    assert names
    assert all(name.startswith(f"{stem}/") for name in names)
    assert sorted(names) == sorted(expected)
    assert len(names) == len(set(names))
    assert names.count(f"{stem}/manifest.json") == 1
    assert names.count(f"{stem}/SHA256SUMS") == 1
    assert all(entry.date_time == (1980, 1, 1, 0, 0, 0) for entry in infos)


def _assert_text_absent(text: str, values: tuple[str, ...]) -> None:
    for value in values:
        assert text.count(value) == 0, "secret value leaked"


@pytest.mark.parametrize("platform", PLATFORM)
def test_zip_name_and_exact_tree(
    exporter: ModuleType,
    center_info: Path,
    tmp_path: Path,
    platform: str,
    putty_payload: Path,
) -> None:
    assert platform in exporter.PLATFORMS
    assert exporter._PLATFORM_SETTINGS[platform]["binary"] == PLATFORM[platform]["binary"]
    binary = _binary(tmp_path, platform)
    before = center_info.read_bytes()
    delivery_version = "2.0.2"
    archive = _export(
        exporter,
        center_info,
        tmp_path / "out",
        platform=platform,
        binary=binary,
        putty_dir=putty_payload,
        version=delivery_version,
        center_version=VERSION,
    )

    assert archive.name == f"CogLink-Edge-{delivery_version}-{platform}.zip"
    assert center_info.read_bytes() == before
    assert archive.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(archive.stat().st_mode) == 0o644
    expected = _expected_zip_entries(archive.stem, platform)
    if platform == "windows-x86_64":
        expected.update(f"{archive.stem}/putty/{file.name}" for file in putty_payload.iterdir())
    _assert_zip_shape(archive, expected)

    prefix = f"{archive.stem}/"
    modes = _zip_modes(archive)
    for name in _expected_binaries(platform):
        assert _zip_read(archive, f"{prefix}{name}") == binary.with_name(name).read_bytes()
        assert modes[f"{prefix}{name}"] == 0o755
    assert modes[f"{prefix}manifest.json"] == 0o644
    assert modes[f"{prefix}SHA256SUMS"] == 0o644
    component = verifier.ComponentSpec(
        "edge", "edge", platform, archive.name, True, delivery_version
    )
    release = verifier.ReleaseSpec(VERSION, "v1", (component,))
    assert verifier.verify_package(component, release, archive.parent, CENTER_ID) == CENTER_ID


@pytest.mark.parametrize("platform", PLATFORM)
def test_manifest_fields_and_checksums(
    exporter: ModuleType,
    center_info: Path,
    tmp_path: Path,
    platform: str,
) -> None:
    binary = _binary(tmp_path, platform)
    archive = _export(
        exporter, center_info, tmp_path / "out", platform=platform, binary=binary
    )
    prefix = f"{archive.stem}/"
    manifest = json.loads(_zip_read(archive, f"{prefix}manifest.json").decode("utf-8"))

    assert manifest["schema"] == "coglink.package/v2"
    assert manifest["component"] == "edge"
    assert manifest["version"] == VERSION
    assert manifest["center_id"] == CENTER_ID
    assert manifest["api_version"] == "v1"
    assert manifest["platform"] == platform
    assert isinstance(manifest["built_at"], str) and manifest["built_at"]
    assert manifest["commit"]
    assert manifest["reproducible"] is False
    assert manifest["secrets"] == {"embedded": False, "rotation": "edit-yaml"}

    payload = dict.fromkeys(_expected_binaries(platform), "0755")
    payload |= {
        "edge.yaml": "0644",
        "start-edge.sh": "0644" if platform == "windows-x86_64" else "0755",
        "start-edge.cmd": "0644",
    }
    listed = {entry["path"]: entry for entry in manifest["files"]}
    assert set(listed) == set(payload)
    for name, mode in payload.items():
        data = _zip_read(archive, f"{prefix}{name}")
        assert listed[name]["size"] == len(data)
        assert listed[name]["sha256"] == hashlib.sha256(data).hexdigest()
        assert listed[name]["mode"] == mode

    lines = _zip_read(archive, f"{prefix}SHA256SUMS").decode("utf-8").splitlines()
    assert lines
    checksums: dict[str, str] = {}
    for line in lines:
        digest, relative = line.split("  ", 1)
        assert len(digest) == 64 and digest == digest.lower()
        assert not Path(relative).is_absolute()
        assert hashlib.sha256(_zip_read(archive, f"{prefix}{relative}")).hexdigest() == digest
        checksums[relative] = digest
    assert set(checksums) == set(payload) | {"manifest.json"}


@pytest.mark.parametrize("platform", ["linux-x86_64", "windows-x86_64"])
def test_no_forbidden_files(
    exporter: ModuleType,
    center_info: Path,
    tmp_path: Path,
    platform: str,
) -> None:
    binary = _binary(tmp_path, platform)
    archive = _export(
        exporter, center_info, tmp_path / "out", platform=platform, binary=binary
    )
    prefix = f"{archive.stem}/"
    relative_names = {name.removeprefix(prefix) for name in _zip_entries(archive)}

    forbidden_names = {
        "edge.yml",
        "center-info.yaml",
        "client.yaml",
        "admin.yaml",
        "install.sh",
        "start.sh",
        "client.json",
        "client.toml",
    }
    forbidden_dirs = {"certs", "skills", "mcp", "openapi", "connect", "prompts"}
    assert not (relative_names & forbidden_names)
    assert not any(set(Path(name).parts[:-1]) & forbidden_dirs for name in relative_names)
    # 只允许 `edge.yaml` 这一个 YAML：它是 CORE-59 要求的配置载体。
    assert {name for name in relative_names if name.endswith(".yaml")} == {"edge.yaml"}
    forbidden_suffixes = (".yml", ".crt", ".pem", ".toml")
    assert not any(name.endswith(forbidden_suffixes) for name in relative_names)
    binaries = _expected_binaries(platform)
    assert relative_names == binaries | EDGE_CONFIG_ENTRIES | {"manifest.json", "SHA256SUMS"}

    executable_entries = {
        name for name, mode in _zip_modes(archive).items() if mode & 0o111
    }
    extra_executables = set() if platform == "windows-x86_64" else {"start-edge.sh"}
    assert executable_entries == {f"{prefix}{name}" for name in binaries | extra_executables}


@pytest.mark.parametrize("platform", PLATFORM)
def test_edge_config_out_renders_platform_paths(
    exporter: ModuleType,
    center_info: Path,
    tmp_path: Path,
    platform: str,
) -> None:
    binary = _binary(tmp_path, platform)
    out = tmp_path / "out"
    config_path = out / "rendered-edge.yaml"
    archive = _export(
        exporter,
        center_info,
        out,
        platform=platform,
        binary=binary,
        edge_name="edge-lab",
        edge_config_out=config_path,
    )
    settings = PLATFORM[platform]

    assert config_path.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert config == {
        "version": 1,
        "agent": {"name": "edge-lab", "state_dir": settings["state_dir"]},
        "center": {
            "ws_url": EDGE_WS_URL,
            "enroll_url": EDGE_ENROLL_URL,
            "tls_verify": True,
            "ca_pem": CA_PEM,
            "reconnect_min_ms": 1000,
            "reconnect_max_ms": 60000,
            "register_timeout_seconds": 60,
        },
        "tokens": {"edge_token": "edge_enroll-" + "0" * 32},
        "runtime": {
            "fast_lane": 8,
            "slow_lane": 2,
            "queue_size": 32,
            "max_output_bytes": 1048576,
            "heartbeat_interval_ms": 30000,
            "default_deadline_ms": 1800000,
        },
        "serial": {
            "allow": settings["serial_allow"],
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
    assert config_path.name not in _zip_entries(archive)
    # CORE-59：包内固定带一份渲染好的 `edge.yaml`（与 `--edge-config-out` 互不影响）。
    assert f"{archive.stem}/edge.yaml" in _zip_entries(archive)


def test_config_out_is_not_written_on_invalid_binary(
    exporter: ModuleType,
    center_info: Path,
    tmp_path: Path,
) -> None:
    binary = tmp_path / "wrong.bin"
    binary.write_bytes(b"MZ" + b"\x00" * 16)
    config_path = tmp_path / "edge-config.yaml"

    with pytest.raises(exporter.ExportError):
        _export(
            exporter,
            center_info,
            tmp_path / "out",
            platform="linux-x86_64",
            binary=binary,
            edge_config_out=config_path,
        )

    assert not config_path.exists()


@pytest.mark.parametrize(
    ("platform", "magic"),
    [
        ("linux-x86_64", b"MZ"), ("linux-arm64", b"MZ"),
        ("windows-x86_64", b"\x7fELF"),
    ],
)
def test_wrong_binary_magic_fails(
    exporter: ModuleType,
    center_info: Path,
    tmp_path: Path,
    platform: str,
    magic: bytes,
) -> None:
    binary = tmp_path / "wrong-binary"
    binary.write_bytes(magic)

    with pytest.raises(exporter.ExportError):
        _export(exporter, center_info, tmp_path / "out", platform=platform, binary=binary)


@pytest.mark.parametrize("kind", ["missing", "empty"])
def test_missing_or_empty_binary_fails(
    exporter: ModuleType, center_info: Path, tmp_path: Path, kind: str
) -> None:
    binary = tmp_path / "binary"
    if kind == "empty":
        binary.write_bytes(b"")

    with pytest.raises(exporter.ExportError):
        _export(
            exporter, center_info, tmp_path / "out", platform="linux-x86_64", binary=binary
        )


def test_windows_export_requires_console_sibling(
    exporter: ModuleType, center_info: Path, tmp_path: Path
) -> None:
    binary = tmp_path / "coglink-edge.exe"
    binary.write_bytes(b"MZwindowed")

    with pytest.raises(exporter.ExportError, match=WINDOWS_CONSOLE):
        _export(exporter, center_info, tmp_path / "out", platform="windows-x86_64", binary=binary)


def test_arm_config_bootstrap_without_binaries(
    exporter: ModuleType, center_info: Path, tmp_path: Path
) -> None:
    info = yaml.safe_load(center_info.read_text(encoding="utf-8"))
    del info["tokens"]["client_token"]
    center_info.write_text(yaml.safe_dump(info), encoding="utf-8")
    config = tmp_path / "edge.yaml"
    assert exporter.main([
        "--center-info", str(center_info), "--version", VERSION, "--platform", "linux-arm64",
        "--edge-config-out", str(config),
    ]) == 0
    assert yaml.safe_load(config.read_text(encoding="utf-8"))["agent"]["state_dir"] == (
        PLATFORM["linux-arm64"]["state_dir"]
    )
    assert not list(tmp_path.glob("*.zip"))


@pytest.mark.parametrize(("platform", "variant", "binary_name"), [
    ("linux-x86_64", None, "coglink-edge"),
    ("linux-arm64", None, "coglink-edge"),
    ("windows-x86_64", "gui", "coglink-edge.exe"),
    ("windows-x86_64", "console", WINDOWS_CONSOLE),
])
def test_export_ships_config_and_scripts_but_keeps_binary_token_free(
    exporter: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    putty_payload: Path, platform: str, variant: str | None, binary_name: str,
) -> None:
    """2.1.0（CORE-59）：配置与启动脚本进包，二进制保持零内嵌。"""
    info = _center_info_payload()
    info["tokens"] = {"client_id": CLIENT_ID}
    center_info = _write_center_info(tmp_path / "center-info.yaml", info)
    config = tmp_path / "edge.yaml"
    placeholder = "edge_enroll-" + "0" * 32
    args = [
        "--center-info", str(center_info), "--version", VERSION, "--platform", platform,
        "--edge-token-placeholder", "--require-token-free",
    ]
    assert exporter.main([*args, "--edge-config-out", str(config)]) == 0
    rendered = config.read_text(encoding="utf-8")
    parsed = yaml.safe_load(rendered)
    assert parsed["tokens"] == {"edge_token": placeholder}
    assert parsed["center"]["ws_url"] == EDGE_WS_URL
    assert parsed["center"]["enroll_url"] == EDGE_ENROLL_URL
    assert parsed["center"]["ca_pem"] == CA_PEM

    binary = tmp_path / binary_name
    binary.write_bytes(PLATFORM[platform]["magic"])
    out = tmp_path / "out"
    package_args = [*args, "--binary", str(binary), "--out", str(out)]
    if variant is not None:
        package_args += ["--windows-variant", variant, "--putty-dir", str(putty_payload)]
    assert exporter.main(package_args) == 0
    [zip_path] = out.glob("*.zip")
    prefix = f"{zip_path.stem}/"
    with zipfile.ZipFile(zip_path) as bundle:
        manifest = json.loads(bundle.read(f"{prefix}manifest.json"))
        assert manifest["secrets"] == {"embedded": False, "rotation": "edit-yaml"}
        assert manifest["center_id"] == CENTER_ID
        packaged = yaml.safe_load(bundle.read(f"{prefix}edge.yaml").decode("utf-8"))
        assert packaged["tokens"] == {"edge_token": placeholder}
        assert bundle.read(f"{prefix}{binary_name}") == binary.read_bytes()
        started = bundle.read(f"{prefix}start-edge.sh").decode("utf-8")
        assert "run --config" in started
        # 守卫必须认包内真实占位符，否则「未替换就拒绝启动」形同虚设。
        assert placeholder in started, "启动脚本没有渲染真实占位符"
        assert "__EDGE_ENROLL_TOKEN__" not in started
        started_cmd = bundle.read(f"{prefix}start-edge.cmd").decode("utf-8")
        assert placeholder in started_cmd
        assert "__EDGE_ENROLL_TOKEN__" not in started_cmd
        assert "\r\n" in started_cmd, "Windows 启动脚本必须 CRLF"
    assert EDGE_TOKEN not in capsys.readouterr().out


@pytest.mark.parametrize(("token_key", "token_value"), [
    ("client_token", CLIENT_TOKEN),
    ("edge_enroll_token", EDGE_TOKEN),
    ("admin_token", ADMIN_TOKEN),
])
def test_token_free_export_rejects_credential_fields(
    exporter: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    token_key: str, token_value: str,
) -> None:
    payload = _center_info_payload()
    payload["tokens"] = {"client_id": CLIENT_ID, token_key: token_value}
    center_info = _write_center_info(tmp_path / "center-info.yaml", payload)
    config = tmp_path / "edge.yaml"
    assert exporter.main([
        "--center-info", str(center_info), "--version", VERSION, "--platform", "linux-x86_64",
        "--edge-token-placeholder", "--require-token-free", "--edge-config-out", str(config),
    ]) == 1
    error = capsys.readouterr().err
    assert "CENTER_INFO_PUBLIC_B64" in error
    assert token_value not in error
    assert not config.exists()


def test_token_free_export_requires_placeholder_flag(
    exporter: ModuleType, center_info: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    config = tmp_path / "edge.yaml"
    assert exporter.main([
        "--center-info", str(center_info), "--version", VERSION, "--platform", "linux-x86_64",
        "--require-token-free", "--edge-config-out", str(config),
    ]) == 1
    assert "--edge-token-placeholder" in capsys.readouterr().err
    assert not config.exists()


def test_windows_config_out_uses_relative_paths(
    exporter: ModuleType, center_info: Path, tmp_path: Path
) -> None:
    """2.1.0（CORE-59）：Windows 产物只写程序目录，配置不再需要「先渲染再编译」。"""
    config = tmp_path / "edge.yaml"
    out = tmp_path / "edge-config-only"

    code = exporter.main([
        "--center-info", str(center_info), "--version", VERSION, "--platform", "windows-x86_64",
        "--edge-config-out", str(config),
    ])

    assert code == 0
    rendered = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert rendered["agent"]["state_dir"] == "state"
    assert rendered["upgrade"]["releases_dir"] == "releases"
    assert rendered["upgrade"]["current_link"] == "current"
    assert rendered["upgrade"]["previous_link"] == "previous"
    assert rendered["logging"]["dir"] == "logs"
    assert not list(out.glob("*.zip"))


def test_version_mismatch_fails(
    exporter: ModuleType, center_info: Path, tmp_path: Path
) -> None:
    binary = _binary(tmp_path, "linux-x86_64")
    with pytest.raises(exporter.ExportError):
        _export(
            exporter,
            center_info,
            tmp_path / "out",
            platform="linux-x86_64",
            binary=binary,
            version="1.2.3",
        )


@pytest.mark.parametrize(
    "mutate",
    [
        "schema",
        "center_id",
        "version",
        "public_url",
        "edge_ws_url",
        "edge_enroll_url",
        "tls_verify",
        "ca_pem",
        "edge_token_format",
    ],
)
def test_bad_center_info_fails(
    exporter: ModuleType,
    tmp_path: Path,
    mutate: str,
) -> None:
    payload = _center_info_payload()
    if mutate == "schema":
        payload["schema"] = "wrong"
    elif mutate == "center_id":
        payload["center_id"] = "not-a-ulid"
    elif mutate == "version":
        payload["version"] = "1.0.0"
    elif mutate == "public_url":
        payload["server"]["public_url"] = "/relative"
    elif mutate == "edge_ws_url":
        payload["server"]["edge_ws_url"] = "https://center.example/ws"
    elif mutate == "edge_enroll_url":
        payload["server"]["edge_enroll_url"] = "wss://center.example/api"
    elif mutate == "tls_verify":
        payload["tls"]["verify"] = False
    elif mutate == "ca_pem":
        payload["tls"]["ca_pem"] = "not a certificate"
    elif mutate == "edge_token_format":
        payload["tokens"]["edge_enroll_token"] = "edge_enroll-not-hex"

    info = _write_center_info(tmp_path / f"bad-{mutate}.yaml", payload)
    binary = _binary(tmp_path, "linux-x86_64")
    with pytest.raises(exporter.ExportError):
        _export(
            exporter,
            info,
            tmp_path / "out",
            platform="linux-x86_64",
            binary=binary,
        )


def test_missing_center_info_fails(
    exporter: ModuleType, tmp_path: Path
) -> None:
    binary = _binary(tmp_path, "linux-x86_64")
    with pytest.raises(exporter.ExportError):
        _export(
            exporter,
            tmp_path / "missing.yaml",
            tmp_path / "out",
            platform="linux-x86_64",
            binary=binary,
        )


def test_existing_output_requires_force(
    exporter: ModuleType,
    center_info: Path,
    tmp_path: Path,
) -> None:
    binary = _binary(tmp_path, "linux-x86_64")
    out = tmp_path / "out"
    archive = _export(
        exporter, center_info, out, platform="linux-x86_64", binary=binary
    )
    with pytest.raises(exporter.ExportError):
        _export(exporter, center_info, out, platform="linux-x86_64", binary=binary)

    replaced = _export(
        exporter,
        center_info,
        out,
        platform="linux-x86_64",
        binary=binary,
        force=True,
    )
    assert replaced == archive
    assert replaced.is_file()
    _assert_zip_shape(replaced, _expected_zip_entries(replaced.stem, "linux-x86_64"))


def test_cli_prints_zip_path_only_and_does_not_leak_secrets(
    exporter: ModuleType,
    center_info: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    binary = _binary(tmp_path, "linux-x86_64")
    out = tmp_path / "cli-out"
    code = exporter.main(
        [
            "--center-info",
            str(center_info),
            "--version",
            VERSION,
            "--platform",
            "linux-x86_64",
            "--binary",
            str(binary),
            "--out",
            str(out),
        ]
    )
    captured = capsys.readouterr()

    expected = out / f"CogLink-Edge-{VERSION}-linux-x86_64.zip"
    assert code == 0
    assert captured.err == ""
    assert captured.out.strip() == f"edge: {expected}"
    assert expected.is_file()
    _assert_text_absent(
        captured.out + captured.err,
        (EDGE_TOKEN, CLIENT_TOKEN, ADMIN_TOKEN, CA_PEM.strip()),
    )


@pytest.fixture
def putty_payload(tmp_path: Path) -> Path:
    directory = tmp_path / "putty-payload"
    directory.mkdir()
    for name in ("plink.exe", "pscp.exe", "puttygen.exe", "LICENSE.txt"):
        (directory / name).write_bytes(f"MZ{name}".encode())
    return directory


def test_windows_putty_dir_sets_zip_and_manifest_modes(
    exporter: ModuleType, center_info: Path, tmp_path: Path, putty_payload: Path,
) -> None:
    platform = "windows-x86_64"
    binary = _binary(tmp_path, platform)
    out = tmp_path / "out"
    assert exporter.main([
        "--center-info", str(center_info), "--version", VERSION, "--platform", platform,
        "--binary", str(binary), "--out", str(out), "--putty-dir", str(putty_payload),
    ]) == 0
    [archive] = out.glob("*.zip")
    modes = {
        "putty/plink.exe": 0o755, "putty/pscp.exe": 0o755, "putty/puttygen.exe": 0o755,
        "putty/LICENSE.txt": 0o644,
    }
    prefix = f"{archive.stem}/"
    _assert_zip_shape(archive, _expected_zip_entries(archive.stem, platform) | {
        prefix + name for name in modes
    })
    manifest = json.loads(_zip_read(archive, prefix + "manifest.json"))
    manifest_modes = {item["path"]: item["mode"] for item in manifest["files"]}
    zip_modes = _zip_modes(archive)
    for relative, mode in modes.items():
        assert zip_modes[prefix + relative] == mode
        assert manifest_modes[relative] == f"{mode:04o}"
        assert _zip_read(archive, prefix + relative) == (
            putty_payload / Path(relative).name
        ).read_bytes()


@pytest.mark.parametrize(("variant", "component", "name"), [
    ("gui", "edge-windows", "coglink-edge.exe"),
    ("console", "edge-windows-console", "coglink-edge-console.exe"),
])
def test_split_windows_export_passes_verifier(
    exporter: ModuleType, center_info: Path, tmp_path: Path, putty_payload: Path,
    variant: str, component: str, name: str,
) -> None:
    from tools import verify_v2_packages

    binary = tmp_path / name
    binary.write_bytes(b"MZfixture")
    out = tmp_path / "out"
    assert exporter.main([
        "--center-info", str(center_info), "--version", VERSION, "--platform", "windows-x86_64",
        "--binary", str(binary), "--out", str(out), "--putty-dir", str(putty_payload),
        "--windows-variant", variant,
    ]) == 0
    [archive] = out.glob("*.zip")
    assert {entry.split("/", 1)[1] for entry in _zip_entries(archive)} == {
        name,
        *EDGE_CONFIG_ENTRIES,
        "manifest.json",
        "SHA256SUMS",
        *(f"putty/{p.name}" for p in putty_payload.iterdir()),
    }
    release = verify_v2_packages.load_release(verify_v2_packages.DEFAULT_RELEASE)
    spec = next(spec for spec in release.components if spec.key == component)
    assert archive.name == spec.artifact.replace("<version>", VERSION)
    # The fixture may use a different version than the checked-in manifest.
    verify_v2_packages.verify_package(
        replace(spec, version=VERSION), release, out, expected_center_id=None
    )


def test_site_metadata_export_pins_runtime_ca_with_independent_versions(
    exporter: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CONFIG", yaml.safe_dump({
        "center_id": CENTER_ID,
        "server": {"public_url": PUBLIC_URL},
        "tokens": {"edge_enroll": EDGE_TOKEN},
    }))
    monkeypatch.setenv("CA_CRT", CA_PEM)
    center_info = tmp_path / "center-info.yaml"
    monkeypatch.setattr(sys, "argv", [
        "prepare_release_center_info.py", "--from-env", str(center_info),
        "--version", VERSION, "--center-id", CENTER_ID,
    ])
    prepare_site_metadata()
    assert EDGE_TOKEN not in center_info.read_text(encoding="utf-8")

    platform = "linux-x86_64"
    release = verifier.load_release(verifier.DEFAULT_RELEASE)
    spec = replace(
        next(spec for spec in release.components if spec.key == "edge-linux"),
        version="9.9.10",
    )
    archive = exporter.export_edge(
        center_info=center_info, center_version=VERSION, version=spec.version,
        platform=platform, binary=_binary(tmp_path, platform), out=tmp_path / "out",
        edge_token_placeholder=True, require_token_free=True,
    )
    assert not any(name.endswith("/center-info.yaml") for name in _zip_entries(archive))
    config = yaml.safe_load(_zip_read(archive, f"{archive.stem}/edge.yaml"))
    assert config["center"]["ws_url"] == EDGE_WS_URL
    assert config["center"]["ca_pem"].strip() == CA_PEM.strip()

    fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(CA_PEM)).hexdigest()
    verifier.verify_package(spec, release, archive.parent, CENTER_ID, ca_sha256=fingerprint)
    with pytest.raises(verifier.VerifyError, match=r"edge\.yaml\.center\.ca_pem.*SHA256"):
        verifier.verify_package(spec, release, archive.parent, CENTER_ID, ca_sha256="0" * 64)


@pytest.mark.parametrize("invalid", ["LICENSE.txt", "plink.exe"])
def test_invalid_windows_putty_payload_produces_no_zip(
    exporter: ModuleType, center_info: Path, tmp_path: Path, putty_payload: Path, invalid: str,
) -> None:
    binary = _binary(tmp_path, "windows-x86_64")
    if invalid == "plink.exe":
        (putty_payload / invalid).write_bytes(b"not PE")
        message = "PE/MZ"
    else:
        (putty_payload / invalid).unlink()
        message = "LICENSE.txt"
    out = tmp_path / "out"
    with pytest.raises(exporter.ExportError, match=message):
        _export(exporter, center_info, out, platform="windows-x86_64", binary=binary,
                putty_dir=putty_payload)
    assert not list(out.glob("*.zip"))


def test_windows_development_export_without_putty_keeps_previous_tree(
    exporter: ModuleType, center_info: Path, tmp_path: Path,
) -> None:
    platform = "windows-x86_64"
    archive = _export(exporter, center_info, tmp_path / "out", platform=platform,
                      binary=_binary(tmp_path, platform))
    _assert_zip_shape(archive, _expected_zip_entries(archive.stem, platform))
