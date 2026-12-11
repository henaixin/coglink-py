"""Standalone v2 center-info.yaml generator."""

from __future__ import annotations

import datetime as dt
import importlib.util
import re
import stat
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

import pytest
import yaml
from tools import version_bump

ROOT = Path(__file__).resolve().parents[2]
VERSION = "9.9.9"
PUBLIC_URL = "https://center.example:10083"
CENTER_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
CLIENT_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
CLIENT_TOKEN = "client-" + "a" * 32
EDGE_TOKEN = "edge_enroll-" + "b" * 32
ADMIN_TOKEN = "admin-" + "c" * 32
CA_PEM = """-----BEGIN CERTIFICATE-----
MIIBszCCAVmgAwIBAgIUQ2VudGVySW5mb1Rlc3RDQTAwDQYJKoZIhvcNAQEL
-----END CERTIFICATE-----
"""


def _load_generator() -> ModuleType:
    path = ROOT / "tools" / "build_center_info.py"
    spec = importlib.util.spec_from_file_location("coglink_tools_build_center_info", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def builder() -> ModuleType:
    return _load_generator()


@dataclass(frozen=True)
class Inputs:
    center_yaml: Path
    ca_file: Path
    admin_token_file: Path


def _write_center_yaml(path: Path, tokens: dict[str, str] | None = None) -> None:
    payload = {
        "version": 1,
        "tokens": tokens
        if tokens is not None
        else {
            "client_id": CLIENT_ID,
            "client": CLIENT_TOKEN,
            "edge_enroll": EDGE_TOKEN,
        },
    }
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")


@pytest.fixture()
def inputs(tmp_path: Path) -> Inputs:
    center_yaml = tmp_path / "center.yaml"
    _write_center_yaml(center_yaml)
    ca_file = tmp_path / "ca.crt"
    ca_file.write_text(CA_PEM, encoding="utf-8")
    admin_token_file = tmp_path / "admin.token"
    admin_token_file.write_text(f"{ADMIN_TOKEN}\n", encoding="utf-8")
    return Inputs(center_yaml=center_yaml, ca_file=ca_file, admin_token_file=admin_token_file)


def _generate(builder: ModuleType, inputs: Inputs, out: Path, **overrides: object) -> Path:
    kwargs: dict[str, object] = {
        "center_yaml": inputs.center_yaml,
        "public_url": PUBLIC_URL,
        "ca_file": inputs.ca_file,
        "admin_token_file": inputs.admin_token_file,
        "out": out,
        "version": VERSION,
        "center_id": CENTER_ID,
    }
    kwargs.update(overrides)
    return builder.build_center_info(**kwargs)


def _load(path: Path) -> dict[str, object]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_center_info_is_stable_across_downstream_bumps(
    builder: ModuleType, inputs: Inputs, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("release.yaml", "pyproject.toml", "uv.lock"):
        (tmp_path / name).write_bytes((ROOT / name).read_bytes())
    out = tmp_path / "center-info.yaml"

    def generate(timestamp: str) -> None:
        monkeypatch.setattr(builder, "utc_now_rfc3339", lambda: timestamp)
        _generate(
            builder, inputs, out, center_id=None,
            version=builder.pyproject_version(tmp_path), force=True,
        )

    generate("2026-12-11T08:00:00Z")
    before = out.read_bytes()
    center_id = _load(out)["center_id"]
    for component in ("client", "edge"):
        version_bump.bump(tmp_path, component, "patch")
        generate("2026-12-11T09:00:00Z")
        assert out.read_bytes() == before

    updated = version_bump.bump(tmp_path, "center", "patch")
    generate("2026-12-11T10:00:00Z")
    assert _load(out)["version"] == updated["center"]
    assert _load(out)["center_id"] == center_id


def test_schema_fields_and_derived_urls(
    builder: ModuleType, inputs: Inputs, tmp_path: Path
) -> None:
    out = tmp_path / "out" / "center-info.yaml"
    _generate(builder, inputs, out)
    data = _load(out)

    assert set(data) == {
        "schema",
        "center_id",
        "version",
        "api_version",
        "generated_at",
        "server",
        "tls",
        "tokens",
    }
    assert data["schema"] == "coglink.center-info/v1"
    assert data["center_id"] == CENTER_ID
    assert data["version"] == VERSION
    assert data["api_version"] == "v1"
    assert isinstance(data["generated_at"], str)
    assert data["generated_at"].endswith("Z")
    dt.datetime.fromisoformat(data["generated_at"].replace("Z", "+00:00"))

    assert data["server"] == {
        "public_url": PUBLIC_URL,
        "client_ws_url": "wss://center.example:10083/ws/v1/client",
        "edge_ws_url": "wss://center.example:10083/ws/v1/edge",
        "api_url": "https://center.example:10083/api/v1",
        "edge_enroll_url": "https://center.example:10083/api/v1/edge/enroll",
    }
    assert data["tls"] == {"verify": True, "ca_pem": CA_PEM}
    assert data["tokens"] == {
        "client_id": CLIENT_ID,
        "client_token": CLIENT_TOKEN,
        "edge_enroll_token": EDGE_TOKEN,
        "admin_token": ADMIN_TOKEN,
    }


def test_output_and_created_parent_permissions(
    builder: ModuleType, inputs: Inputs, tmp_path: Path
) -> None:
    out = tmp_path / "nested" / "deeper" / "center-info.yaml"
    _generate(builder, inputs, out)

    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert stat.S_IMODE(out.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(out.parent.parent.stat().st_mode) == 0o700


def test_center_id_is_stable_and_generates_valid_ulid(
    builder: ModuleType, inputs: Inputs, tmp_path: Path
) -> None:
    fixed = tmp_path / "fixed.yaml"
    _generate(builder, inputs, fixed, center_id=CENTER_ID)
    assert _load(fixed)["center_id"] == CENTER_ID

    generated = tmp_path / "generated.yaml"
    _generate(builder, inputs, generated, center_id=None)
    value = _load(generated)["center_id"]
    assert isinstance(value, str)
    assert re.fullmatch(r"[0-7][0-9A-HJKMNP-TV-Z]{25}", value)


@pytest.mark.parametrize("center_id", ["not-a-ulid", "01ARZ3NDEKTSV4RRFFQ69G5FA"])
def test_invalid_center_id_fails(
    builder: ModuleType, inputs: Inputs, tmp_path: Path, center_id: str
) -> None:
    with pytest.raises(builder.CenterInfoError):
        _generate(builder, inputs, tmp_path / "bad-id.yaml", center_id=center_id)


@pytest.mark.parametrize("key", ["client_id", "client", "edge_enroll"])
@pytest.mark.parametrize("state", ["missing", "empty"])
def test_missing_or_empty_tokens_fail(
    builder: ModuleType,
    inputs: Inputs,
    tmp_path: Path,
    key: str,
    state: str,
) -> None:
    tokens = {
        "client_id": CLIENT_ID,
        "client": CLIENT_TOKEN,
        "edge_enroll": EDGE_TOKEN,
    }
    if state == "missing":
        tokens.pop(key)
    else:
        tokens[key] = "  "
    _write_center_yaml(inputs.center_yaml, tokens)

    with pytest.raises(builder.CenterInfoError, match=key):
        _generate(builder, inputs, tmp_path / "missing-token.yaml")


@pytest.mark.parametrize(
    "public_url",
    [
        "host:10083",
        "/relative",
        "http://center.example:10083",
        "ftp://center.example",
        "https:///missing-host",
        "https://user:" + "x" * 8 + "@center.example:10083",
        "https://center.example:10083/base",
        "https://center.example:10083?x=1",
        "https://center.example:99999",
    ],
)
def test_invalid_public_url_fails(
    builder: ModuleType, inputs: Inputs, tmp_path: Path, public_url: str
) -> None:
    with pytest.raises(builder.CenterInfoError):
        _generate(builder, inputs, tmp_path / "bad-url.yaml", public_url=public_url)


@pytest.mark.parametrize(
    "ca_text",
    [
        "not a certificate\n",
        "-----BEGIN CERTIFICATE-----\n",
        "-----BEGIN " + "PRIVATE KEY-----\n",
    ],
)
def test_bad_ca_fails(
    builder: ModuleType, inputs: Inputs, tmp_path: Path, ca_text: str
) -> None:
    inputs.ca_file.write_text(ca_text, encoding="utf-8")
    with pytest.raises(builder.CenterInfoError):
        _generate(builder, inputs, tmp_path / "bad-ca.yaml")


def test_empty_admin_token_file_fails(
    builder: ModuleType, inputs: Inputs, tmp_path: Path
) -> None:
    inputs.admin_token_file.write_text("\n", encoding="utf-8")
    with pytest.raises(builder.CenterInfoError, match="admin token"):
        _generate(builder, inputs, tmp_path / "bad-admin.yaml")


def test_cli_prints_path_only_and_does_not_leak_secrets(
    builder: ModuleType, inputs: Inputs, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "cli" / "center-info.yaml"
    code = builder.main(
        [
            "--center-yaml",
            str(inputs.center_yaml),
            "--public-url",
            PUBLIC_URL,
            "--ca-file",
            str(inputs.ca_file),
            "--admin-token-file",
            str(inputs.admin_token_file),
            "--version",
            VERSION,
            "--center-id",
            CENTER_ID,
            "--out",
            str(out),
        ]
    )
    captured = capsys.readouterr()

    assert code == 0
    assert str(out) in captured.out
    for secret in (CLIENT_TOKEN, EDGE_TOKEN, ADMIN_TOKEN, CA_PEM.strip()):
        assert secret not in captured.out
        assert secret not in captured.err
    assert _load(out)["tokens"]["admin_token"] == ADMIN_TOKEN


def test_cli_failure_does_not_leak_other_secrets(
    builder: ModuleType, inputs: Inputs, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    inputs.admin_token_file.write_text("\n", encoding="utf-8")
    code = builder.main(
        [
            "--center-yaml",
            str(inputs.center_yaml),
            "--public-url",
            PUBLIC_URL,
            "--ca-file",
            str(inputs.ca_file),
            "--admin-token-file",
            str(inputs.admin_token_file),
            "--version",
            VERSION,
            "--out",
            str(tmp_path / "cli-fail" / "center-info.yaml"),
        ]
    )
    captured = capsys.readouterr()

    assert code == 1
    for secret in (CLIENT_TOKEN, EDGE_TOKEN, ADMIN_TOKEN, CA_PEM.strip()):
        assert secret not in captured.out
        assert secret not in captured.err


def test_refuses_overwrite_without_force(
    builder: ModuleType, inputs: Inputs, tmp_path: Path
) -> None:
    out = tmp_path / "overwrite.yaml"
    _generate(builder, inputs, out, version="1.0.0")

    with pytest.raises(builder.CenterInfoError, match="--force"):
        _generate(builder, inputs, out, version="2.0.0")
    assert _load(out)["version"] == "1.0.0"

    _generate(builder, inputs, out, version="2.0.0", force=True)
    assert _load(out)["version"] == "2.0.0"


def test_version_defaults_to_pyproject(
    builder: ModuleType, inputs: Inputs, tmp_path: Path
) -> None:
    out = tmp_path / "derived-version.yaml"
    _generate(builder, inputs, out, version=None)

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert _load(out)["version"] == project["project"]["version"]
