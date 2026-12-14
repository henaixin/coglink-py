"""Client `init` with one-time enrollment codes."""

from __future__ import annotations

import json
import ssl
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

import coglink
from coglink.client import __main__ as entry
from coglink.client import enroll as enroll_module
from coglink.common.config import load_client_config
from coglink.protocol.routes import CLIENT_ENROLL_PATH

ROOT = Path(__file__).resolve().parents[2]
CA_PEM = (ROOT / "ops" / "packaging" / "certs" / "coglink-center-ca.crt").read_text(
    encoding="utf-8"
)
API_URL = "https://center.example.test:10083/api/v1"
ENROLL_URL = "https://center.example.test:10083" + CLIENT_ENROLL_PATH
CODE = "client_enroll-" + "a" * 32
TOKEN = "client-" + "b" * 32
NODE_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAW"


def _config(
    *,
    client_id: str = "__enroll__",
    node_id: str = "__enroll__",
    token: str = "",
    client_name: str = "__enroll__",
) -> dict[str, object]:
    return {
        "version": 1,
        "client": {"id": client_id, "name": client_name},
        "center": {
            "ws_url": "wss://center.example.test:10083/ws/v1/client",
            "api_url": API_URL,
            "tls_verify": True,
            "ca_pem": CA_PEM,
            "connect_timeout_ms": 2500,
        },
        "credentials": {
            "token_store": "inline",
            "token": token,
            "client_token_ref": "keyring:coglink/client-token",
        },
        "knowledge": {"node_id": node_id, "state_dir": "~/.local/state/coglink"},
        "logging": {"file": "~/.local/state/coglink/logs/client.log"},
    }


def _write_config(path: Path, payload: dict[str, object] | None = None) -> Path:
    path.write_text(
        yaml.safe_dump(payload if payload is not None else _config(), allow_unicode=True),
        encoding="utf-8",
    )
    return path


def _write_code(path: Path, code: str = CODE) -> Path:
    path.write_text(code + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def _install_fake_http(
    monkeypatch: pytest.MonkeyPatch,
    *,
    status: int = 201,
    body: dict[str, object] | None = None,
) -> dict[str, Any]:
    captured: dict[str, Any] = {}
    response_body = (
        body
        if body is not None
        else {"node_id": NODE_ID, "client_token": TOKEN, "name": "门店 A"}
    )

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            captured["client_kwargs"] = kwargs

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            captured["url"] = url
            captured["json"] = json
            request = httpx.Request("POST", url)
            return httpx.Response(status, json=response_body, request=request)

    monkeypatch.setattr(enroll_module.httpx, "Client", FakeClient)
    return captured


def _assert_verified_context(context: object) -> None:
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


@pytest.mark.parametrize("placeholder_field", ["ws_url", "api_url"])
@pytest.mark.parametrize("command", ["init", "run", "mcp", "doctor"])
def test_placeholder_center_exits_before_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    placeholder_field: str,
    command: str,
) -> None:
    payload = _config()
    center = payload["center"]
    assert isinstance(center, dict)
    center[placeholder_field] = center[placeholder_field].replace(
        "center.example.test", "center.example.invalid"
    )
    config = _write_config(tmp_path / "client.yaml", payload)
    args = [command, "--config", str(config)]
    if command == "init":
        args += ["--enrollment-code-file", str(_write_code(tmp_path / "code.txt"))]

    def unexpected_network(*_args: object, **_kwargs: object) -> None:
        pytest.fail("placeholder configuration reached the network")

    monkeypatch.setattr(entry, "install_bundled_ca", lambda: None)
    monkeypatch.setattr(entry, "request_client_enrollment", unexpected_network)
    monkeypatch.setattr(entry, "_serve", unexpected_network)
    monkeypatch.setattr(entry, "_doctor", unexpected_network)
    monkeypatch.setattr("socket.getaddrinfo", unexpected_network)

    assert entry.main(args) == 2
    message = "请把 `client.yaml` 里的 `center.example.invalid` 改成你的域名"
    assert message in capsys.readouterr().err

    if command == "init":
        _write_config(config)
        monkeypatch.setattr(
            entry, "request_client_enrollment", enroll_module.request_client_enrollment
        )
        _install_fake_http(monkeypatch)
        assert entry.main(args) == 0


def test_enrollment_init_writes_identity_token_and_private_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = _config()
    credentials = payload["credentials"]
    assert isinstance(credentials, dict)
    credentials["token_ref"] = "legacy-ref"
    config = _write_config(tmp_path / "client.yaml", payload)
    code_file = _write_code(tmp_path / "code.txt")
    captured = _install_fake_http(monkeypatch)
    captured_ssl: dict[str, object] = {}
    real_create_default_context = ssl.create_default_context

    def fake_create_default_context(*, cadata: str | None = None) -> ssl.SSLContext:
        captured_ssl["cadata"] = cadata
        return real_create_default_context()

    monkeypatch.setattr(
        enroll_module.ssl,
        "create_default_context",
        fake_create_default_context,
    )

    rc = entry.main(
        [
            "init",
            "--config",
            str(config),
            "--enrollment-code-file",
            str(code_file),
        ]
    )
    output = capsys.readouterr()

    assert rc == 0
    assert captured["url"] == ENROLL_URL
    assert captured["json"] == {"code": CODE, "client_version": coglink.__version__}
    assert captured["client_kwargs"]["timeout"] == 2.5
    assert captured_ssl["cadata"] == CA_PEM
    _assert_verified_context(captured["client_kwargs"]["verify"])

    raw = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert raw["client"] == {"id": NODE_ID, "name": "门店 A"}
    assert raw["knowledge"]["node_id"] == NODE_ID
    assert raw["credentials"]["token_store"] == "inline"
    assert raw["credentials"]["token"] == TOKEN
    assert "client_token_ref" not in raw["credentials"]
    assert "token_ref" not in raw["credentials"]
    assert load_client_config(config).client.id == NODE_ID
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert not code_file.exists()

    assert CODE not in output.out + output.err
    assert TOKEN not in output.out + output.err
    result = json.loads(output.out)
    assert result["node_id"] == NODE_ID
    assert result["name"] == "门店 A"


@pytest.mark.parametrize(
    ("label", "status", "needle"),
    [
        ("duplicate", 401, "已使用或已过期"),
        ("expired", 401, "已使用或已过期"),
        ("bad", 400, "HTTP 400"),
    ],
)
def test_enrollment_init_rejects_remote_errors_without_secret_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    label: str,
    status: int,
    needle: str,
) -> None:
    config = _write_config(tmp_path / f"{label}.yaml")
    before = config.read_text(encoding="utf-8")
    code_file = _write_code(tmp_path / f"{label}.txt")
    _install_fake_http(
        monkeypatch,
        status=status,
        body={"error": {"code": "E_AUTH_UNAUTHORIZED"}},
    )

    rc = entry.main(
        [
            "init",
            "--config",
            str(config),
            "--enrollment-code-file",
            str(code_file),
        ]
    )
    output = capsys.readouterr()

    assert rc != 0
    assert needle in output.err
    assert CODE not in output.out + output.err
    assert TOKEN not in output.out + output.err
    assert config.read_text(encoding="utf-8") == before
    assert code_file.is_file()


def test_enrollment_init_refuses_existing_identity_unless_forced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _write_config(
        tmp_path / "client.yaml",
        _config(client_id="client-existing", node_id="client-existing", client_name="old"),
    )
    code_file = _write_code(tmp_path / "code.txt")
    captured = _install_fake_http(monkeypatch)

    rc = entry.main(
        [
            "init",
            "--config",
            str(config),
            "--enrollment-code-file",
            str(code_file),
        ]
    )
    output = capsys.readouterr()

    assert rc == 2
    assert "--force" in output.err
    assert "url" not in captured
    assert CODE not in output.out + output.err
    assert TOKEN not in output.out + output.err

    rc = entry.main(
        [
            "init",
            "--config",
            str(config),
            "--enrollment-code-file",
            str(code_file),
            "--force",
        ]
    )
    assert rc == 0
    assert captured["url"] == ENROLL_URL
    raw = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert raw["client"] == {"id": NODE_ID, "name": "门店 A"}
    assert not code_file.exists()


def test_token_file_init_still_works(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _write_config(
        tmp_path / "client.yaml",
        _config(client_id="client-existing", node_id="client-existing", token="old"),
    )
    token_file = tmp_path / "token.txt"
    token_file.write_text(TOKEN + "\n", encoding="utf-8")

    rc = entry.main(
        [
            "init",
            "--config",
            str(config),
            "--token-file",
            str(token_file),
        ]
    )
    output = capsys.readouterr()

    assert rc == 0
    raw = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert raw["credentials"]["token"] == TOKEN
    assert "client_token_ref" not in raw["credentials"]
    assert not token_file.exists()
    assert TOKEN not in output.out + output.err


def test_init_sources_are_mutually_exclusive(tmp_path: Path) -> None:
    config = _write_config(tmp_path / "client.yaml")
    token_file = tmp_path / "token.txt"
    token_file.write_text(TOKEN, encoding="utf-8")
    code_file = _write_code(tmp_path / "code.txt")

    with pytest.raises(SystemExit) as exc:
        entry.main(
            [
                "init",
                "--config",
                str(config),
                "--token-file",
                str(token_file),
                "--enrollment-code-file",
                str(code_file),
            ]
        )

    assert exc.value.code == 2
