"""v2 client-skill and admin package exporter."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import stat
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
VERSION = "9.9.9"
CENTER_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
CLIENT_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
CLIENT_TOKEN = "client-" + "a" * 32
EDGE_TOKEN = "edge_enroll-" + "b" * 32
ADMIN_TOKEN = "admin-" + "c" * 32
PUBLIC_URL = "https://center.example:10083"
CA_PEM = """-----BEGIN CERTIFICATE-----
MIIBszCCAVmgAwIBAgIUQ2VudGVySW5mb1Rlc3RDQTAwDQYJKoZIhvcNAQEL
-----END CERTIFICATE-----
"""
CLIENT_SKILL_SOURCE = ROOT / "ops" / "packaging" / "skills"
ADMIN_SKILL_SOURCE = ROOT / "ops" / "packaging" / "admin-skill"


def _load_exporter() -> ModuleType:
    path = ROOT / "tools" / "export_skills_v2.py"
    spec = importlib.util.spec_from_file_location("coglink_tools_export_skills_v2", path)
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
            "edge_ws_url": "wss://center.example:10083/ws/v1/edge",
            "api_url": "https://center.example:10083/api/v1",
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


def _export(
    exporter: ModuleType, center_info: Path, out: Path, **overrides: object
) -> tuple[Path, Path]:
    kwargs: dict[str, object] = {
        "center_info": center_info,
        "version": VERSION,
        "out": out,
    }
    kwargs.update(overrides)
    return exporter.export_skills(**kwargs)


def _files(root: Path) -> set[str]:
    return {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}


def _source_files(root: Path) -> set[str]:
    return {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}


def _load_yaml(path: Path) -> dict[str, object]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_client_skill_exact_tree(exporter: ModuleType, center_info: Path, tmp_path: Path) -> None:
    client, admin = _export(exporter, center_info, tmp_path / "out")

    assert client.name == f"CogLink-Client-Skill-{VERSION}"
    assert admin.name == f"CogLink-Admin-{VERSION}"
    assert {path.name for path in client.iterdir()} == {
        "skills",
        "manifest.json",
        "SHA256SUMS",
    }
    expected = {"manifest.json", "SHA256SUMS"}
    expected.update(f"skills/{relative}" for relative in _source_files(CLIENT_SKILL_SOURCE))
    assert _files(client) == expected
    skill_files = [relative for relative in _files(client) if relative.startswith("skills/")]
    assert all(relative.endswith((".md", ".json")) for relative in skill_files)


def test_client_skill_contains_no_secrets(
    exporter: ModuleType, center_info: Path, tmp_path: Path
) -> None:
    client, _ = _export(exporter, center_info, tmp_path / "out")
    texts = [
        path.read_text(encoding="utf-8")
        for path in (client / "skills").rglob("*")
        if path.is_file()
    ]
    texts.append((client / "manifest.json").read_text(encoding="utf-8"))
    joined = "\n".join(texts)

    for secret in (CLIENT_TOKEN, EDGE_TOKEN, ADMIN_TOKEN, CA_PEM.strip()):
        assert secret not in joined
    assert "-----BEGIN CERTIFICATE-----" not in joined


def test_admin_exact_tree_and_yaml(exporter: ModuleType, center_info: Path, tmp_path: Path) -> None:
    _, admin = _export(exporter, center_info, tmp_path / "out")

    assert {path.name for path in admin.iterdir()} == {
        "admin.yaml",
        "skills",
        "manifest.json",
        "SHA256SUMS",
    }
    expected = {"admin.yaml", "manifest.json", "SHA256SUMS"}
    expected.update(
        f"skills/coglink-admin/{relative}" for relative in _source_files(ADMIN_SKILL_SOURCE)
    )
    assert _files(admin) == expected

    admin_yaml = admin / "admin.yaml"
    assert stat.S_IMODE(admin_yaml.stat().st_mode) == 0o600
    assert _load_yaml(admin_yaml) == {
        "version": 1,
        "center": {
            "api_base": PUBLIC_URL,
            "api_version": "v1",
            "tls_verify": True,
            "ca_pem": CA_PEM,
        },
        "credentials": {"admin_token": ADMIN_TOKEN},
    }


def test_manifest_fields(exporter: ModuleType, center_info: Path, tmp_path: Path) -> None:
    client, admin = _export(exporter, center_info, tmp_path / "out")

    client_manifest = json.loads((client / "manifest.json").read_text(encoding="utf-8"))
    assert client_manifest["schema"] == "coglink.package/v2"
    assert client_manifest["component"] == "client-skill"
    assert client_manifest["platform"] == "any"
    assert client_manifest["center_id"] == CENTER_ID
    assert client_manifest["version"] == VERSION
    assert client_manifest["api_version"] == "v1"
    assert client_manifest["secrets"] == {"embedded": False, "rotation": "none"}
    assert client_manifest["reproducible"] is False

    admin_manifest = json.loads((admin / "manifest.json").read_text(encoding="utf-8"))
    assert admin_manifest["component"] == "admin"
    assert admin_manifest["platform"] == "any"
    assert admin_manifest["center_id"] == CENTER_ID
    assert admin_manifest["secrets"] == {"embedded": True, "rotation": "edit-yaml"}


@pytest.mark.parametrize("component", ["client", "admin"])
def test_manifest_files_and_checksums(
    exporter: ModuleType, center_info: Path, tmp_path: Path, component: str
) -> None:
    client, admin = _export(exporter, center_info, tmp_path / "out")
    package = client if component == "client" else admin

    manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
    payload_files = sorted(
        relative
        for relative in _files(package)
        if relative not in {"manifest.json", "SHA256SUMS"}
    )
    listed = {entry["path"]: entry for entry in manifest["files"]}
    assert sorted(listed) == payload_files
    for relative, entry in listed.items():
        target = package / relative
        assert entry["size"] == target.stat().st_size
        assert entry["sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()
        expected_mode = "0600" if relative == "admin.yaml" else "0644"
        assert entry["mode"] == expected_mode

    lines = (package / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    assert lines
    checksums: dict[str, str] = {}
    for line in lines:
        digest, relative = line.split("  ", 1)
        assert len(digest) == 64 and digest == digest.lower()
        assert not Path(relative).is_absolute()
        assert hashlib.sha256((package / relative).read_bytes()).hexdigest() == digest
        checksums[relative] = digest
    assert set(checksums) == set(_files(package)) - {"SHA256SUMS"}
    assert "manifest.json" in checksums
    if component == "admin":
        assert "admin.yaml" in checksums


def test_admin_skill_source_has_no_hardcoded_center_or_env() -> None:
    skill = (ADMIN_SKILL_SOURCE / "SKILL.md").read_text(encoding="utf-8")
    assert "../../admin.yaml" in skill
    for field in ("api_base", "api_version", "ca_pem", "admin_token"):
        assert field in skill
    for text in [skill] + [
        path.read_text(encoding="utf-8")
        for path in ADMIN_SKILL_SOURCE.rglob("*.md")
        if path.name != "SKILL.md"
    ]:
        assert "COGLINK_" not in text
        assert not re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", text)
        assert not re.search(r"https?://", text, re.IGNORECASE)


def test_no_install_scripts_binaries_or_forbidden_files(
    exporter: ModuleType, center_info: Path, tmp_path: Path
) -> None:
    client, admin = _export(exporter, center_info, tmp_path / "out")
    forbidden_names = {
        "center-info.yaml",
        "client.yaml",
        "edge.yaml",
        "install.sh",
        "install.ps1",
        "start.sh",
        "start.cmd",
        "credentials.txt",
    }
    forbidden_dirs = {"openapi", "connect", "prompts", "mcp"}
    forbidden_suffixes = {".exe", ".bin", ".pem", ".key", ".crt", ".dll", ".so"}

    for package in (client, admin):
        for path in package.rglob("*"):
            if path.is_dir():
                assert path.name not in forbidden_dirs
                continue
            assert path.name not in forbidden_names
            assert path.suffix.lower() not in forbidden_suffixes
    assert not (client / "admin.yaml").exists()
    assert (admin / "admin.yaml").is_file()


@pytest.mark.parametrize(
    "mutate",
    [
        "schema",
        "center_id",
        "version",
        "public_url",
        "ca_pem",
        "admin_token",
    ],
)
def test_bad_center_info_fails(
    exporter: ModuleType, tmp_path: Path, mutate: str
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
    elif mutate == "ca_pem":
        payload["tls"]["ca_pem"] = "not a certificate"
    elif mutate == "admin_token":
        payload["tokens"].pop("admin_token")

    info = _write_center_info(tmp_path / f"bad-{mutate}.yaml", payload)
    with pytest.raises(exporter.ExportError):
        _export(exporter, info, tmp_path / "out")


def test_missing_center_info_fails(exporter: ModuleType, tmp_path: Path) -> None:
    with pytest.raises(exporter.ExportError):
        _export(exporter, tmp_path / "missing.yaml", tmp_path / "out")


def test_install_script_in_client_source_is_rejected(
    exporter: ModuleType, center_info: Path, tmp_path: Path
) -> None:
    source = tmp_path / "skills"
    (source / "coglink").mkdir(parents=True)
    (source / "coglink" / "SKILL.md").write_text("# ok\n", encoding="utf-8")
    (source / "install.sh").write_text("#!/bin/sh\n", encoding="utf-8")

    with pytest.raises(exporter.ExportError):
        _export(exporter, center_info, tmp_path / "out", client_skills_source=source)


def test_cli_prints_paths_only_and_does_not_leak_secrets(
    exporter: ModuleType,
    center_info: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = tmp_path / "cli-out"
    code = exporter.main(
        [
            "--center-info",
            str(center_info),
            "--version",
            VERSION,
            "--out",
            str(out),
        ]
    )
    captured = capsys.readouterr()

    assert code == 0
    assert str(out / f"CogLink-Client-Skill-{VERSION}") in captured.out
    assert str(out / f"CogLink-Admin-{VERSION}") in captured.out
    for secret in (CLIENT_TOKEN, EDGE_TOKEN, ADMIN_TOKEN, CA_PEM.strip()):
        assert secret not in captured.out
        assert secret not in captured.err
