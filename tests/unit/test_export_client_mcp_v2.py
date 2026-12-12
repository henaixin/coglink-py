"""v2 Client MCP zip exporter."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import stat
import sys
import zipfile
from pathlib import Path
from types import ModuleType

import httpx
import pytest
import yaml

from coglink.client import __main__ as client_entry
from coglink.client import enroll as enroll_module

ROOT = Path(__file__).resolve().parents[2]
VERSION = "9.9.9"
CENTER_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
CLIENT_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
CLIENT_TOKEN = "client-" + "a" * 32
EDGE_TOKEN = "edge_enroll-" + "b" * 32
ADMIN_TOKEN = "admin-" + "c" * 32
PUBLIC_URL = "https://center.example:10083"
CLIENT_WS_URL = "wss://center.example:10083/ws/v1/client"
API_URL = "https://center.example:10083/api/v1"
CA_PEM = """-----BEGIN CERTIFICATE-----
MIIBszCCAVmgAwIBAgIUQ2VudGVySW5mb1Rlc3RDQTAwDQYJKoZIhvcNAQEL
-----END CERTIFICATE-----
"""
PRIVATE_KEY = "-----BEGIN PRIVATE KEY-----"
REPO_CA_PEM = (
    ROOT / "ops" / "packaging" / "certs" / "coglink-center-ca.crt"
).read_text(encoding="utf-8")

PLATFORM_PATHS = {
    "linux-x86_64": {
        "binary": "bin/coglink-client",
        "workspace": "~/.local/state/coglink/workspace",
        "state_dir": "~/.local/state/coglink",
        "log": "~/.local/state/coglink/logs/client.log",
    },
    "windows-x86_64": {
        "binary": "bin/coglink-client.exe",
        "workspace": "~/AppData/Local/CogLink/workspace",
        "state_dir": "~/AppData/Local/CogLink",
        "log": "~/AppData/Local/CogLink/logs/client.log",
    },
}


def _load_exporter() -> ModuleType:
    path = ROOT / "tools" / "export_client_mcp_v2.py"
    spec = importlib.util.spec_from_file_location("coglink_tools_export_client_mcp_v2", path)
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
            "client_ws_url": CLIENT_WS_URL,
            "edge_ws_url": "wss://center.example:10083/ws/v1/edge",
            "api_url": API_URL,
            "edge_enroll_url": "https://center.example:10083/api/v1/edge/enroll",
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


@pytest.fixture()
def elf_binary(tmp_path: Path) -> Path:
    path = tmp_path / "coglink-client"
    path.write_bytes(b"\x7fELF" + b"\x00" * 64)
    path.chmod(0o755)
    return path


@pytest.fixture()
def pe_binary(tmp_path: Path) -> Path:
    path = tmp_path / "coglink-client.exe"
    path.write_bytes(b"MZ" + b"\x00" * 66)
    return path


def _binary_for(platform: str, elf_binary: Path, pe_binary: Path) -> Path:
    return elf_binary if platform == "linux-x86_64" else pe_binary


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
    return exporter.export_client_mcp(**kwargs)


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


def _assert_zip_shape(archive: Path) -> None:
    stem = archive.stem
    with zipfile.ZipFile(archive) as bundle:
        infos = bundle.infolist()
    names = [entry.filename for entry in infos]
    assert names
    assert all(name.startswith(f"{stem}/") for name in names)
    assert len(names) == len(set(names))
    assert names.count(f"{stem}/manifest.json") == 1
    assert names.count(f"{stem}/SHA256SUMS") == 1
    assert all(entry.date_time == (1980, 1, 1, 0, 0, 0) for entry in infos)


def _assert_text_absent(text: str, values: tuple[str, ...]) -> None:
    for value in values:
        assert text.count(value) == 0, "secret value leaked"


@pytest.mark.parametrize("platform", ["linux-x86_64", "windows-x86_64"])
def test_zip_name_and_exact_tree(
    exporter: ModuleType,
    center_info: Path,
    tmp_path: Path,
    platform: str,
    elf_binary: Path,
    pe_binary: Path,
) -> None:
    binary = _binary_for(platform, elf_binary, pe_binary)
    before = center_info.read_bytes()
    delivery_version = "2.0.1"
    archive = _export(
        exporter,
        center_info,
        tmp_path / "out",
        platform=platform,
        binary=binary,
        version=delivery_version,
        center_version=VERSION,
    )

    assert archive.name == f"CogLink-Client-MCP-{delivery_version}-{platform}.zip"
    assert (
        json.loads(_zip_read(archive, f"{archive.stem}/manifest.json"))["version"]
        == delivery_version
    )
    assert center_info.read_bytes() == before
    assert archive.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(archive.stat().st_mode) == 0o644
    _assert_zip_shape(archive)

    prefix = f"{archive.stem}/"
    config_binary = PLATFORM_PATHS[platform]["binary"]
    expected = {
        f"{prefix}{config_binary}",
        f"{prefix}config/client.yaml",
        f"{prefix}certs/coglink-center-ca.crt",
        f"{prefix}manifest.json",
        f"{prefix}SHA256SUMS",
    }
    assert _zip_entries(archive) == expected
    assert _zip_read(archive, f"{prefix}{config_binary}") == binary.read_bytes()
    assert _zip_read(archive, f"{prefix}certs/coglink-center-ca.crt").decode("utf-8") == CA_PEM

    modes = _zip_modes(archive)
    assert modes[f"{prefix}{config_binary}"] == 0o755
    assert modes[f"{prefix}config/client.yaml"] == 0o600
    for relative in ("certs/coglink-center-ca.crt", "manifest.json", "SHA256SUMS"):
        assert modes[f"{prefix}{relative}"] == 0o644


@pytest.mark.parametrize("platform", ["linux-x86_64", "windows-x86_64"])
def test_client_yaml_values_and_platform_paths(
    exporter: ModuleType,
    center_info: Path,
    tmp_path: Path,
    platform: str,
    elf_binary: Path,
    pe_binary: Path,
) -> None:
    binary = _binary_for(platform, elf_binary, pe_binary)
    archive = _export(
        exporter, center_info, tmp_path / "out", platform=platform, binary=binary
    )
    prefix = f"{archive.stem}/"
    config = yaml.safe_load(_zip_read(archive, f"{prefix}config/client.yaml"))
    paths = PLATFORM_PATHS[platform]

    assert config == {
        "version": 1,
        "client": {"id": CLIENT_ID, "name": "client"},
        "center": {
            "ws_url": CLIENT_WS_URL,
            "api_url": API_URL,
            "tls_verify": True,
            "ca_pem": CA_PEM,
            "connect_timeout_ms": 10000,
            "reconnect_min_ms": 1000,
            "reconnect_max_ms": 60000,
        },
        "credentials": {"token_store": "inline", "token": CLIENT_TOKEN},
        "knowledge": {
            "node_id": CLIENT_ID,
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
    assert config["knowledge"]["node_id"] == config["client"]["id"]


@pytest.mark.parametrize("platform", ["linux-x86_64", "windows-x86_64"])
def test_enrollment_template_contains_no_client_identity_or_token(
    exporter: ModuleType,
    center_info: Path,
    tmp_path: Path,
    platform: str,
    elf_binary: Path,
    pe_binary: Path,
) -> None:
    binary = _binary_for(platform, elf_binary, pe_binary)
    archive = _export(
        exporter,
        center_info,
        tmp_path / "out",
        platform=platform,
        binary=binary,
        enrollment_template=True,
        client_name="ignored-for-template",
    )
    _assert_zip_shape(archive)
    prefix = f"{archive.stem}/"
    config_text = _zip_read(archive, f"{prefix}config/client.yaml").decode("utf-8")
    config = yaml.safe_load(config_text)

    assert config["client"] == {"id": "__enroll__", "name": "__enroll__"}
    assert config["knowledge"]["node_id"] == "__enroll__"
    assert config["credentials"] == {"token_store": "inline", "token": ""}
    assert CLIENT_ID not in config_text
    assert CLIENT_TOKEN not in config_text

    manifest = json.loads(_zip_read(archive, f"{prefix}manifest.json").decode("utf-8"))
    assert manifest["secrets"] == {"embedded": False, "rotation": "enrollment"}
    for name in _zip_entries(archive):
        if name.endswith((".yaml", ".json", ".txt", ".crt")):
            text = _zip_read(archive, name).decode("utf-8", errors="replace")
            assert CLIENT_ID not in text
            assert CLIENT_TOKEN not in text
    checksum_lines = _zip_read(archive, f"{prefix}SHA256SUMS").decode("utf-8").splitlines()
    covered = set()
    for line in checksum_lines:
        digest, relative = line.split("  ", 1)
        data = _zip_read(archive, f"{prefix}{relative}")
        assert digest == hashlib.sha256(data).hexdigest()
        covered.add(relative)
    assert covered == {
        name.removeprefix(prefix)
        for name in _zip_entries(archive)
        if not name.endswith("/SHA256SUMS")
    }


@pytest.mark.parametrize("platform", list(PLATFORM_PATHS))
@pytest.mark.parametrize(
    "tokens", [None, {}, {"client_id": CLIENT_ID}], ids=["absent", "empty", "legacy"]
)
@pytest.mark.parametrize(
    "token_free_flags", [[], ["--require-token-free"]], ids=["template", "strict"]
)
def test_cli_enrollment_template_with_token_free_input(
    exporter: ModuleType,
    tmp_path: Path,
    elf_binary: Path,
    pe_binary: Path,
    platform: str,
    tokens: dict[str, str] | None,
    token_free_flags: list[str],
) -> None:
    payload = _center_info_payload()
    if tokens is None:
        del payload["tokens"]
    else:
        payload["tokens"] = tokens
    center_info = _write_center_info(tmp_path / "center-info.yaml", payload)
    out = tmp_path / "template-cli-out"
    code = exporter.main(
        [
            "--center-info",
            str(center_info),
            "--version",
            VERSION,
            "--platform",
            platform,
            "--binary",
            str(_binary_for(platform, elf_binary, pe_binary)),
            "--out",
            str(out),
            "--enrollment-template",
            *token_free_flags,
        ]
    )

    archive = out / f"CogLink-Client-MCP-{VERSION}-{platform}.zip"
    assert code == 0
    config = yaml.safe_load(
        _zip_read(archive, f"{archive.stem}/config/client.yaml").decode("utf-8")
    )
    assert config["client"]["id"] == "__enroll__"
    assert config["knowledge"]["node_id"] == "__enroll__"
    assert config["credentials"]["token"] == ""
    with zipfile.ZipFile(archive) as bundle:
        for name in bundle.namelist():
            assert not re.search(
                rb"edge_enroll-|admin-[0-9a-f]{32}|client_token|BEGIN .*PRIVATE KEY",
                bundle.read(name),
            ), name


@pytest.mark.parametrize(
    "tokens", [None, {}, {"client_token": CLIENT_TOKEN}], ids=["absent", "empty", "token-only"]
)
def test_cli_non_template_requires_client_id(
    exporter: ModuleType,
    tmp_path: Path,
    elf_binary: Path,
    capsys: pytest.CaptureFixture[str],
    tokens: dict[str, str] | None,
) -> None:
    payload = _center_info_payload()
    if tokens is None:
        del payload["tokens"]
    else:
        payload["tokens"] = tokens
    center_info = _write_center_info(tmp_path / "center-info.yaml", payload)
    out = tmp_path / "out"

    code = exporter.main(
        [
            "--center-info",
            str(center_info),
            "--version",
            VERSION,
            "--platform",
            "linux-x86_64",
            "--binary",
            str(elf_binary),
            "--out",
            str(out),
        ]
    )

    assert code == 1
    assert "非模板模式必须提供 center-info.tokens.client_id" in capsys.readouterr().err
    assert not list(out.glob("*.zip"))


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("client_token", "CENTER_INFO_PUBLIC_B64.*EDGE_ENROLL_B64"),
        ("edge_enroll_token", "CENTER_INFO_PUBLIC_B64.*EDGE_ENROLL_B64"),
        ("admin_token", "CENTER_INFO_PUBLIC_B64.*EDGE_ENROLL_B64"),
        ("extra_key", "CENTER_INFO_PUBLIC_B64.*EDGE_ENROLL_B64"),
        ("null_tokens", "center-info.tokens必须是映射"),
        ("blank_client_id", "center-info.tokens.client_id必须是非空字符串"),
        ("numeric_client_id", "center-info.tokens.client_id必须是非空字符串"),
        ("no_template", "--enrollment-template"),
        ("version", "center-info.version"),
        ("tls", "center-info.tls.verify"),
        ("embedded_token", "包内不得包含令牌或私钥"),
    ],
)
def test_require_token_free_rejects_invalid_input_or_package(
    exporter: ModuleType, tmp_path: Path, elf_binary: Path, case: str, message: str
) -> None:
    payload = _center_info_payload()
    tokens: dict[str, object] | None = {"client_id": CLIENT_ID}
    if case in {"client_token", "edge_enroll_token", "admin_token", "extra_key"}:
        tokens[case] = ""
    elif case == "null_tokens":
        tokens = None
    elif case == "blank_client_id":
        tokens["client_id"] = " "
    elif case == "numeric_client_id":
        tokens["client_id"] = 42
    elif case == "version":
        payload["version"] = "1.0.0"
    elif case == "tls":
        payload["tls"]["verify"] = False
    elif case == "embedded_token":
        with elf_binary.open("ab") as binary:
            binary.write(ADMIN_TOKEN.encode("ascii"))
    payload["tokens"] = tokens
    info = _write_center_info(tmp_path / "center-info.yaml", payload)
    out = tmp_path / "out"

    with pytest.raises(exporter.ExportError, match=message):
        _export(
            exporter,
            info,
            out,
            platform="linux-x86_64",
            binary=elf_binary,
            enrollment_template=case != "no_template",
            require_token_free=True,
        )
    assert not list(out.glob("*.zip"))


def test_exported_enrollment_template_can_be_consumed_by_init(
    exporter: ModuleType,
    center_info: Path,
    tmp_path: Path,
    elf_binary: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _center_info_payload()
    tokens = payload["tokens"]
    assert isinstance(tokens, dict)
    del tokens["client_token"]
    tls = payload["tls"]
    assert isinstance(tls, dict)
    tls["ca_pem"] = REPO_CA_PEM
    info = _write_center_info(tmp_path / "valid-center-info.yaml", payload)
    archive = _export(
        exporter,
        info,
        tmp_path / "out",
        platform="linux-x86_64",
        binary=elf_binary,
        enrollment_template=True,
    )
    prefix = f"{archive.stem}/"
    config = tmp_path / "client.yaml"
    config.write_bytes(_zip_read(archive, f"{prefix}config/client.yaml"))
    code_file = tmp_path / "code.txt"
    code = "client_enroll-" + "d" * 32
    code_file.write_text(code + "\n", encoding="utf-8")
    node_id = "01ARZ3NDEKTSV4RRFFQ69G5FAX"
    token = "client-" + "e" * 32
    captured: dict[str, object] = {}

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            captured["url"] = url
            captured["json"] = json
            return httpx.Response(
                201,
                json={"node_id": node_id, "client_token": token, "name": "门店 B"},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(enroll_module.httpx, "Client", FakeClient)

    rc = client_entry.main(
        [
            "init",
            "--config",
            str(config),
            "--enrollment-code-file",
            str(code_file),
        ]
    )

    assert rc == 0
    assert captured["url"] == "https://center.example:10083/api/v1/client/enroll"
    raw = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert raw["client"] == {"id": node_id, "name": "门店 B"}
    assert raw["knowledge"]["node_id"] == node_id
    assert raw["credentials"]["token"] == token
    assert not code_file.exists()


@pytest.mark.parametrize("platform", ["linux-x86_64", "windows-x86_64"])
def test_manifest_fields_and_checksums(
    exporter: ModuleType,
    center_info: Path,
    tmp_path: Path,
    platform: str,
    elf_binary: Path,
    pe_binary: Path,
) -> None:
    binary = _binary_for(platform, elf_binary, pe_binary)
    archive = _export(
        exporter, center_info, tmp_path / "out", platform=platform, binary=binary
    )
    prefix = f"{archive.stem}/"
    manifest = json.loads(_zip_read(archive, f"{prefix}manifest.json").decode("utf-8"))

    assert manifest["schema"] == "coglink.package/v2"
    assert manifest["component"] == "client-mcp"
    assert manifest["version"] == VERSION
    assert manifest["center_id"] == CENTER_ID
    assert manifest["api_version"] == "v1"
    assert manifest["platform"] == platform
    assert isinstance(manifest["built_at"], str) and manifest["built_at"]
    assert manifest["commit"]
    assert manifest["reproducible"] is False
    assert manifest["secrets"] == {"embedded": True, "rotation": "edit-yaml"}

    config_binary = PLATFORM_PATHS[platform]["binary"]
    payload_files = {
        config_binary: "0755",
        "config/client.yaml": "0600",
        "certs/coglink-center-ca.crt": "0644",
    }
    listed = {entry["path"]: entry for entry in manifest["files"]}
    assert set(listed) == set(payload_files)
    for relative, expected_mode in payload_files.items():
        data = _zip_read(archive, f"{prefix}{relative}")
        assert listed[relative]["size"] == len(data)
        assert listed[relative]["sha256"] == hashlib.sha256(data).hexdigest()
        assert listed[relative]["mode"] == expected_mode

    lines = _zip_read(archive, f"{prefix}SHA256SUMS").decode("utf-8").splitlines()
    assert lines
    checksums: dict[str, str] = {}
    for line in lines:
        digest, relative = line.split("  ", 1)
        assert len(digest) == 64 and digest == digest.lower()
        assert not Path(relative).is_absolute()
        data = _zip_read(archive, f"{prefix}{relative}")
        assert hashlib.sha256(data).hexdigest() == digest
        checksums[relative] = digest
    assert set(checksums) == set(payload_files) | {"manifest.json"}


def test_no_forbidden_files(
    exporter: ModuleType,
    center_info: Path,
    tmp_path: Path,
    elf_binary: Path,
) -> None:
    archive = _export(
        exporter, center_info, tmp_path / "out", platform="linux-x86_64", binary=elf_binary
    )
    prefix = f"{archive.stem}/"
    names = _zip_entries(archive)
    relative_names = {name.removeprefix(prefix) for name in names}

    for forbidden in ("skills", "mcp", "openapi", "connect", "prompts"):
        assert not any(Path(name).parts[0] == forbidden for name in relative_names)
    for forbidden in ("center-info.yaml", "edge.yaml", "client.json", "client.toml"):
        assert forbidden not in relative_names
    assert not any(name.endswith((".json", ".toml")) for name in relative_names - {"manifest.json"})
    assert all(not name.endswith((".pem", ".key", ".log")) for name in relative_names)

    for name in names:
        if name.endswith((".yaml", ".crt", ".json", ".txt")):
            assert PRIVATE_KEY not in _zip_read(archive, name).decode("utf-8", errors="replace")


@pytest.mark.parametrize(
    ("platform", "magic"),
    [("linux-x86_64", b"MZ" + b"\x00" * 16), ("windows-x86_64", b"\x7fELF" + b"\x00" * 16)],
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


def test_version_mismatch_fails(
    exporter: ModuleType, center_info: Path, tmp_path: Path, elf_binary: Path
) -> None:
    with pytest.raises(exporter.ExportError):
        _export(
            exporter,
            center_info,
            tmp_path / "out",
            platform="linux-x86_64",
            binary=elf_binary,
            version="1.2.3",
        )


@pytest.mark.parametrize(
    "mutate",
    [
        "schema",
        "center_id",
        "version",
        "public_url",
        "client_ws_url",
        "api_url",
        "tls_verify",
        "ca_pem",
        "client_id",
        "client_token",
    ],
)
def test_bad_center_info_fails(
    exporter: ModuleType,
    tmp_path: Path,
    elf_binary: Path,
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
    elif mutate == "client_ws_url":
        payload["server"]["client_ws_url"] = "https://center.example/ws"
    elif mutate == "api_url":
        payload["server"]["api_url"] = "wss://center.example/api"
    elif mutate == "tls_verify":
        payload["tls"]["verify"] = False
    elif mutate == "ca_pem":
        payload["tls"]["ca_pem"] = "not a certificate"
    elif mutate == "client_id":
        payload["tokens"].pop("client_id")
    elif mutate == "client_token":
        payload["tokens"].pop("client_token")

    info = _write_center_info(tmp_path / f"bad-{mutate}.yaml", payload)
    with pytest.raises(exporter.ExportError):
        _export(
            exporter,
            info,
            tmp_path / "out",
            platform="linux-x86_64",
            binary=elf_binary,
        )


def test_missing_center_info_fails(
    exporter: ModuleType, tmp_path: Path, elf_binary: Path
) -> None:
    with pytest.raises(exporter.ExportError):
        _export(
            exporter,
            tmp_path / "missing.yaml",
            tmp_path / "out",
            platform="linux-x86_64",
            binary=elf_binary,
        )


def test_existing_output_requires_force(
    exporter: ModuleType,
    center_info: Path,
    tmp_path: Path,
    elf_binary: Path,
) -> None:
    out = tmp_path / "out"
    archive = _export(
        exporter, center_info, out, platform="linux-x86_64", binary=elf_binary
    )
    with pytest.raises(exporter.ExportError):
        _export(exporter, center_info, out, platform="linux-x86_64", binary=elf_binary)

    replaced = _export(
        exporter,
        center_info,
        out,
        platform="linux-x86_64",
        binary=elf_binary,
        force=True,
    )
    assert replaced == archive
    assert replaced.is_file()
    _assert_zip_shape(replaced)


def test_cli_prints_zip_path_only_and_does_not_leak_secrets(
    exporter: ModuleType,
    center_info: Path,
    tmp_path: Path,
    elf_binary: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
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
            str(elf_binary),
            "--out",
            str(out),
        ]
    )
    captured = capsys.readouterr()

    expected = out / f"CogLink-Client-MCP-{VERSION}-linux-x86_64.zip"
    assert code == 0
    assert captured.err == ""
    assert captured.out.strip() == f"client-mcp: {expected}"
    assert expected.is_file()
    _assert_text_absent(
        captured.out + captured.err,
        (CLIENT_TOKEN, EDGE_TOKEN, ADMIN_TOKEN, CA_PEM.strip()),
    )


def test_client_name_is_rendered(
    exporter: ModuleType,
    center_info: Path,
    tmp_path: Path,
    elf_binary: Path,
) -> None:
    archive = _export(
        exporter,
        center_info,
        tmp_path / "out",
        platform="linux-x86_64",
        binary=elf_binary,
        client_name="lab-node-1",
    )
    prefix = f"{archive.stem}/"
    config = yaml.safe_load(_zip_read(archive, f"{prefix}config/client.yaml"))
    assert config["client"]["name"] == "lab-node-1"
