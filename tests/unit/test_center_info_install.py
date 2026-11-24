"""安装期 center-info 生成：`ops/docker/center/gen-center-info.sh`。

部署机不保证有 python，生成器是纯 bash；这里直接跑真实脚本（Linux/macOS），
断言契约 v1 字段、派生 URL、令牌复用、权限、幂等/保留，以及不打印秘密。
"""

from __future__ import annotations

import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "ops" / "docker" / "center" / "gen-center-info.sh"
INSTALL = ROOT / "ops" / "docker" / "center" / "install.sh"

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
OTHER_CA_PEM = """-----BEGIN CERTIFICATE-----
MIIBszCCAVmgAwIBAgIUQ2VudGVySW5mb1Rlc3RDQTAxDQYJKoZIhvcNAQEL
-----END CERTIFICATE-----
"""

pytestmark = pytest.mark.skipif(
    sys.platform.startswith("win") or shutil.which("bash") is None,
    reason="gen-center-info.sh 是部署机（Linux/macOS）脚本",
)


def _write_center_yaml(path: Path, *, client_token: str = CLIENT_TOKEN) -> None:
    payload = {
        "version": 1,
        "server": {"public_url": PUBLIC_URL},
        "tokens": {
            "client_id": CLIENT_ID,
            "client": client_token,
            "edge_enroll": EDGE_TOKEN,
        },
    }
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")


def _stage(tmp_path: Path) -> tuple[Path, Path, Path]:
    center_yaml = tmp_path / "center.yaml"
    _write_center_yaml(center_yaml)
    ca_file = tmp_path / "coglink-center-ca.crt"
    ca_file.write_text(CA_PEM, encoding="utf-8")
    admin_file = tmp_path / "admin.token"
    admin_file.write_text(f"{ADMIN_TOKEN}\n", encoding="utf-8")
    return center_yaml, ca_file, admin_file


def _run(*args: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), *(str(arg) for arg in args)],
        capture_output=True,
        text=True,
        check=False,
    )


def _generate(
    tmp_path: Path,
    center_yaml: Path,
    ca_file: Path,
    admin_file: Path,
    *extra: object,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    out = tmp_path / "data" / "center-info.yaml"
    result = _run(
        "--center-yaml",
        center_yaml,
        "--ca-file",
        ca_file,
        "--admin-token-file",
        admin_file,
        "--version",
        VERSION,
        "--center-id",
        CENTER_ID,
        "--out",
        out,
        *extra,
    )
    return result, out


def test_generates_contract_v1_and_reuses_center_tokens(tmp_path: Path) -> None:
    center_yaml, ca_file, admin_file = _stage(tmp_path)
    result, out = _generate(tmp_path, center_yaml, ca_file, admin_file)

    assert result.returncode == 0, result.stderr
    assert str(out) in result.stdout
    # 不允许把任何令牌打进 stdout/stderr。
    for secret in (CLIENT_TOKEN, EDGE_TOKEN, ADMIN_TOKEN):
        assert secret not in result.stdout
        assert secret not in result.stderr

    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert stat.S_IMODE(out.parent.stat().st_mode) == 0o700

    data = yaml.safe_load(out.read_text(encoding="utf-8"))
    assert data["schema"] == "coglink.center-info/v1"
    assert data["center_id"] == CENTER_ID
    assert data["version"] == VERSION
    assert data["api_version"] == "v1"
    assert data["server"] == {
        "public_url": PUBLIC_URL,
        "client_ws_url": "wss://center.example:10083/ws/v1/client",
        "edge_ws_url": "wss://center.example:10083/ws/v1/edge",
        "api_url": "https://center.example:10083/api/v1",
        "edge_enroll_url": "https://center.example:10083/api/v1/edge/enroll",
    }
    assert data["tls"]["verify"] is True
    assert data["tls"]["ca_pem"].strip() == CA_PEM.strip()
    assert data["tokens"] == {
        "client_id": CLIENT_ID,
        "client_token": CLIENT_TOKEN,
        "edge_enroll_token": EDGE_TOKEN,
        "admin_token": ADMIN_TOKEN,
    }


def test_existing_center_info_is_not_overwritten(tmp_path: Path) -> None:
    center_yaml, ca_file, admin_file = _stage(tmp_path)
    result, out = _generate(tmp_path, center_yaml, ca_file, admin_file)
    assert result.returncode == 0, result.stderr
    before = out.read_bytes()

    again = _run(
        "--center-yaml",
        center_yaml,
        "--ca-file",
        ca_file,
        "--admin-token-file",
        admin_file,
        "--version",
        VERSION,
        "--out",
        out,
    )
    assert again.returncode != 0
    assert "已存在" in again.stderr
    assert out.read_bytes() == before


def test_verify_accepts_same_inputs_and_rejects_token_change(tmp_path: Path) -> None:
    center_yaml, ca_file, admin_file = _stage(tmp_path)
    result, out = _generate(tmp_path, center_yaml, ca_file, admin_file)
    assert result.returncode == 0, result.stderr

    ok = _run("--verify", "--center-yaml", center_yaml, "--ca-file", ca_file, "--out", out)
    assert ok.returncode == 0, ok.stderr

    _write_center_yaml(center_yaml, client_token="client-" + "d" * 32)
    changed = _run("--verify", "--center-yaml", center_yaml, "--ca-file", ca_file, "--out", out)
    assert changed.returncode != 0
    assert "client_token" in changed.stderr


def test_verify_rejects_ca_change(tmp_path: Path) -> None:
    center_yaml, ca_file, admin_file = _stage(tmp_path)
    result, out = _generate(tmp_path, center_yaml, ca_file, admin_file)
    assert result.returncode == 0, result.stderr

    ca_file.write_text(OTHER_CA_PEM, encoding="utf-8")
    changed = _run("--verify", "--center-yaml", center_yaml, "--ca-file", ca_file, "--out", out)
    assert changed.returncode != 0
    assert "ca_pem" in changed.stderr


def test_verify_refresh_version_keeps_identity_and_tokens(tmp_path: Path) -> None:
    center_yaml, ca_file, admin_file = _stage(tmp_path)
    out = tmp_path / "data" / "center-info.yaml"
    first = _run(
        "--center-yaml",
        center_yaml,
        "--ca-file",
        ca_file,
        "--admin-token-file",
        admin_file,
        "--version",
        "1.0.0",
        "--center-id",
        CENTER_ID,
        "--out",
        out,
    )
    assert first.returncode == 0, first.stderr
    before = yaml.safe_load(out.read_text(encoding="utf-8"))

    refreshed = _run(
        "--verify",
        "--refresh-version",
        "--center-yaml",
        center_yaml,
        "--ca-file",
        ca_file,
        "--version",
        VERSION,
        "--out",
        out,
    )
    assert refreshed.returncode == 0, refreshed.stderr
    after = yaml.safe_load(out.read_text(encoding="utf-8"))

    assert after["version"] == VERSION
    assert after["center_id"] == before["center_id"] == CENTER_ID
    assert after["tokens"] == before["tokens"]
    assert after["tls"] == before["tls"]
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_verify_rejects_malformed_existing_center_id(tmp_path: Path) -> None:
    center_yaml, ca_file, admin_file = _stage(tmp_path)
    result, out = _generate(tmp_path, center_yaml, ca_file, admin_file)
    assert result.returncode == 0, result.stderr
    out.write_text(
        out.read_text(encoding="utf-8").replace(CENTER_ID, "not-a-ulid"),
        encoding="utf-8",
    )

    changed = _run("--verify", "--center-yaml", center_yaml, "--ca-file", ca_file, "--out", out)
    assert changed.returncode != 0
    assert "ULID" in changed.stderr


def test_validate_needs_no_admin_token_and_writes_nothing(tmp_path: Path) -> None:
    center_yaml, ca_file, _admin_file = _stage(tmp_path)
    out = tmp_path / "data" / "center-info.yaml"
    result = _run(
        "--validate",
        "--center-yaml",
        center_yaml,
        "--ca-file",
        ca_file,
        "--version",
        VERSION,
        "--out",
        out,
    )
    assert result.returncode == 0, result.stderr
    assert not out.exists()


def test_rejects_http_public_url(tmp_path: Path) -> None:
    center_yaml, ca_file, admin_file = _stage(tmp_path)
    result, _out = _generate(
        tmp_path, center_yaml, ca_file, admin_file, "--public-url", "http://center.example"
    )
    assert result.returncode != 0
    assert "https" in result.stderr


def test_rejects_private_key_in_ca_file(tmp_path: Path) -> None:
    center_yaml, ca_file, admin_file = _stage(tmp_path)
    ca_file.write_text(
        "-----BEGIN CERTIFICATE-----\nxx\n-----END CERTIFICATE-----\n"
        "-----BEGIN " + "PRIVATE KEY-----\n",
        encoding="utf-8",
    )
    result, _out = _generate(tmp_path, center_yaml, ca_file, admin_file)
    assert result.returncode != 0
    assert "私钥" in result.stderr


def test_admin_token_file_must_contain_one_line(tmp_path: Path) -> None:
    center_yaml, ca_file, admin_file = _stage(tmp_path)
    admin_file.write_text(f"{ADMIN_TOKEN}\n{ADMIN_TOKEN}\n", encoding="utf-8")
    result, _out = _generate(tmp_path, center_yaml, ca_file, admin_file)
    assert result.returncode != 0
    assert "一行" in result.stderr


def test_install_script_wires_generator_without_printing_tokens() -> None:
    text = INSTALL.read_text(encoding="utf-8")
    assert "gen-center-info.sh" in text
    assert "create-admin-token" in text
    assert "--json" in text
    assert "--verify" in text
    assert "SKIP_SECRETS" in text
    assert "client_token:" not in text
    assert "edge_token:" not in text
    assert "ADMIN_TOKEN_FILE" in text
