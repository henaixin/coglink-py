"""v2 Edge zip exporter."""

from __future__ import annotations

import base64
import hashlib
import ssl
import stat
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from PyInstaller.archive.writers import CArchiveWriter
from tools import export_edge_v2 as exporter
from tools import verify_v2_packages as verifier

ROOT = Path(__file__).resolve().parents[2]
VERSION = "9.9.9"
CENTER_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
EDGE_TOKEN = "edge_enroll-" + "b" * 32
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

@pytest.fixture
def site(monkeypatch):
    monkeypatch.setenv("CONFIG", yaml.safe_dump({
        "center_id": CENTER_ID,
        "server": {"public_url": PUBLIC_URL},
        "tokens": {"edge_enroll": "non-build-token-sentinel"},
        "version": "2.0.0",
    }))
    monkeypatch.setenv("CENTER_ID", CENTER_ID)
    monkeypatch.setenv("CA_CRT", "  \r\n" + CA_PEM.replace("\n", "\r\n") + "\r\n ")
    monkeypatch.delenv("CA_SHA256", raising=False)


@pytest.mark.parametrize(("key", "value", "error"), [
    ("CONFIG", "", "CONFIG is required"),
    ("CONFIG", "[broken", "CONFIG must be valid YAML"),
    ("CA_CRT", "broken", "PEM CERTIFICATE"),
    ("CA_CRT", "prefix\n" + CA_PEM, "PEM CERTIFICATE"),
    ("CA_SHA256", "0" * 64, "SHA256"),
    ("CENTER_ID", "01ARZ3NDEKTSV4RRFFQ69G5FAW", "does not match CENTER_ID"),
])
def test_environment_input_validation(site, monkeypatch, key, value, error):
    monkeypatch.setenv(key, value)
    with pytest.raises(exporter.ExportError, match=error):
        exporter.load_site_from_env(VERSION)


@pytest.mark.parametrize(("platform", "variant"), [
    ("linux-x86_64", ""),
    ("linux-arm64", ""),
    ("windows-x86_64", "gui"),
    ("windows-x86_64", "console"),
])
def test_embedded_base64_matches_previous_build(site, monkeypatch, platform, variant):
    monkeypatch.setenv("EDGE_ENROLL", EDGE_TOKEN)
    fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(CA_PEM)).hexdigest()
    monkeypatch.setenv("CA_SHA256", bytes.fromhex(fingerprint).hex(":").upper())
    metadata = exporter.build_constant(
        None, center_version=VERSION, from_env=True, platform=platform,
        version="9.9.10", variant=variant, edge_name="现场 Edge",
    )
    assert metadata[:4] == (CENTER_ID, platform, "9.9.10", variant)
    config = yaml.safe_load(base64.b64decode(metadata[-1], validate=True))
    assert config["center"]["ca_pem"] == CA_PEM


def test_environment_without_ca_omits_inline_certificate(site, monkeypatch):
    monkeypatch.delenv("CA_CRT", raising=False)
    monkeypatch.delenv("CA_SHA256", raising=False)
    info = exporter.load_site_from_env(VERSION)
    assert info.ca_pem is None
    monkeypatch.setenv("EDGE_ENROLL", EDGE_TOKEN)
    metadata = exporter.build_constant(
        None, center_version=VERSION, from_env=True, platform="linux-x86_64",
        version="9.9.10", variant="", edge_name="edge",
    )
    config = yaml.safe_load(base64.b64decode(metadata[-1], validate=True))
    assert "ca_pem" not in config["center"]


def test_center_info_without_ca_omits_inline_certificate(tmp_path):
    path = tmp_path / "center-info.yaml"
    path.write_text(yaml.safe_dump({
        "schema": exporter.SCHEMA,
        "center_id": CENTER_ID,
        "version": VERSION,
        "api_version": "v1",
        "server": {
            "public_url": PUBLIC_URL,
            "edge_ws_url": EDGE_WS_URL,
            "edge_enroll_url": EDGE_ENROLL_URL,
        },
        "tls": {"verify": True},
    }), encoding="utf-8")
    info = exporter._load_center_info(path, VERSION)
    assert info.ca_pem is None


@pytest.mark.parametrize("empty_ca", ["", " \r\n "])
def test_center_info_explicit_empty_ca_fails(tmp_path, empty_ca):
    path = tmp_path / "center-info.yaml"
    path.write_text(yaml.safe_dump({
        "schema": exporter.SCHEMA,
        "center_id": CENTER_ID,
        "version": VERSION,
        "api_version": "v1",
        "server": {
            "public_url": PUBLIC_URL,
            "edge_ws_url": EDGE_WS_URL,
            "edge_enroll_url": EDGE_ENROLL_URL,
        },
        "tls": {"verify": True, "ca_pem": empty_ca},
    }), encoding="utf-8")
    with pytest.raises(exporter.ExportError, match="不能为空"):
        exporter._load_center_info(path, VERSION)


@pytest.mark.parametrize("value", [None, "", "wrong-prefix", "edge_enroll-" + "0" * 32])
def test_build_constant_rejects_missing_and_invalid_enrollment(site, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("EDGE_ENROLL", raising=False)
    else:
        monkeypatch.setenv("EDGE_ENROLL", value)
    with pytest.raises(exporter.ExportError, match="EDGE_ENROLL") as result:
        exporter.build_constant(
            None, center_version=VERSION, from_env=True, platform="linux-x86_64",
            version="9.9.10", variant="", edge_name="edge",
        )
    assert "wrong-prefix" not in str(result.value)


def test_build_constant_renders_complete_yaml_in_memory(site, monkeypatch):
    monkeypatch.setenv("EDGE_ENROLL", EDGE_TOKEN)
    metadata = exporter.build_constant(
        None, center_version=VERSION, from_env=True, platform="linux-x86_64",
        version="9.9.10", variant="", edge_name="现场 Edge",
    )
    assert metadata[:4] == (CENTER_ID, "linux-x86_64", "9.9.10", "")
    assert "edge_enroll-" not in metadata[-1]
    config = yaml.safe_load(base64.b64decode(metadata[-1], validate=True))
    assert config["tokens"] == {"edge_token": EDGE_TOKEN}
    assert config["agent"]["name"] == "现场 Edge"
    assert config["center"]["ws_url"] == EDGE_WS_URL
    assert config["center"]["enroll_url"] == EDGE_ENROLL_URL
    assert config["center"]["ca_pem"] == CA_PEM
    for invalid_version in (None, "9..9"):
        with pytest.raises(exporter.ExportError, match="version|版本号"):
            exporter.load_site_from_env(invalid_version)


def _onefile(tmp_path, metadata, *, putty=True, plaintext=False):
    hook = tmp_path / "edge_embedded.py"
    hook.write_text(f"from coglink.edge import bundled\nbundled.EMBEDDED_CONFIG = {metadata!r}\n")
    entries = [("edge_embedded", str(hook), True, "s")]
    binary = tmp_path / "edge-binary"
    magic = b"\x7fELF"
    if metadata[1] == "windows-x86_64":
        magic = b"MZ"
        if putty:
            for filename in exporter.PUTTY_FILES:
                resource = tmp_path / filename
                resource.write_bytes(b"MZfixture" if filename.endswith(".exe") else b"MIT")
                entries.append((f"putty/{filename}", str(resource), True, "x"))
    pkg = tmp_path / "edge.pkg"
    CArchiveWriter(str(pkg), entries, "python")
    binary.write_bytes(magic + (EDGE_TOKEN.encode() if plaintext else b"") + pkg.read_bytes())
    return binary


@pytest.mark.parametrize(("key", "variant", "name"), [
    ("edge-linux", None, "coglink-edge"),
    ("edge-linux-arm64", None, "coglink-edge"),
    ("edge-windows", "gui", "coglink-edge.exe"),
    ("edge-windows-console", "console", "coglink-edge-console.exe"),
])
def test_export_and_verify_single_executable(site, monkeypatch, tmp_path, key, variant, name):
    release = verifier.load_release(verifier.DEFAULT_RELEASE)
    spec = replace(next(item for item in release.components if item.key == key), version="9.9.10")
    monkeypatch.setenv("EDGE_ENROLL", EDGE_TOKEN)
    metadata = exporter.build_constant(
        None, center_version=VERSION, from_env=True, platform=spec.platform,
        version=spec.version, variant=variant or "", edge_name="edge",
    )
    binary = _onefile(tmp_path, metadata)
    args = dict(binary=binary, out=tmp_path, version=spec.version, platform=spec.platform,
                windows_variant=variant, center_id=CENTER_ID)
    archive = exporter.export_edge(**args)
    assert archive.name == spec.artifact.replace("<version>", spec.version)
    with zipfile.ZipFile(archive) as bundle:
        assert {Path(member).name for member in bundle.namelist()}.isdisjoint(
            {"edge.yaml", "center-info.yaml", "client.yaml", "client.json", "client.toml"}
        )
        [entry] = bundle.infolist()
        assert entry.filename == f"{archive.stem}/{name}"
        assert stat.S_IMODE(entry.external_attr >> 16) == 0o755
        assert b"edge_enroll-" not in bundle.read(entry)
    fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(CA_PEM)).hexdigest()
    for pinned, expected_id in [(fingerprint, CENTER_ID), (None, None)]:
        assert verifier.verify_package(
            spec, release, tmp_path, expected_id, ca_sha256=pinned, edge_single_file=True,
        ) == CENTER_ID
    with pytest.raises(verifier.VerifyError, match="SHA256"):
        verifier.verify_package(spec, release, tmp_path, CENTER_ID, ca_sha256="0" * 64)
    with pytest.raises(exporter.ExportError, match="--force"):
        exporter.export_edge(**args)
    with zipfile.ZipFile(archive, "a") as bundle:
        bundle.writestr(f"{archive.stem}/edge.yaml", "unused")
    with pytest.raises(verifier.VerifyError, match="恰好包含一个"):
        verifier.verify_package(spec, release, tmp_path, CENTER_ID, edge_single_file=True)
    assert exporter.export_edge(**args, force=True) == archive


def test_export_rejects_wrong_site_plaintext_and_missing_putty(site, monkeypatch, tmp_path):
    monkeypatch.setenv("EDGE_ENROLL", EDGE_TOKEN)
    platform = "windows-x86_64"
    metadata = exporter.build_constant(
        None, center_version=VERSION, from_env=True, platform=platform, version=VERSION,
        variant="gui", edge_name="edge",
    )
    for message, options, center_id in [
        ("明文", {"plaintext": True}, CENTER_ID),
        ("PuTTY", {"putty": False}, CENTER_ID),
        ("站点 ID", {}, "01ARZ3NDEKTSV4RRFFQ69G5FAW"),
    ]:
        binary = _onefile(tmp_path, metadata, **options)
        with pytest.raises(exporter.ExportError, match=message):
            exporter.export_edge(
                version=VERSION, platform=platform, binary=binary,
                out=tmp_path, center_id=center_id,
            )
    assert not list(tmp_path.glob("*.zip"))
