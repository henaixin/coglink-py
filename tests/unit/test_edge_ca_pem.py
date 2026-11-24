"""v2 edge `center.ca_pem` runtime support."""

from __future__ import annotations

import asyncio
import ssl
from pathlib import Path

import pytest
import yaml
from websockets.exceptions import WebSocketException

from coglink.common.config import ConfigError, load_edge_config
from coglink.common.credentials import Secret
from coglink.edge import __main__ as edge_main
from coglink.edge import commands as edge_commands
from coglink.edge.state import DeviceIdentity

WSS_EDGE_URL = "wss://center.example.test/ws/v1/edge"
WS_EDGE_URL = "ws://127.0.0.1:18181/ws/v1/edge"
ENROLL_URL = "https://center.example.test/api/v1/edge/enroll"
TEST_CA_NAME = "CogLink Inline Test CA"
EDGE_TOKEN = "edge_enroll-" + "d" * 32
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


def _raw(
    *, ca_pem: object = None, tls_verify: bool = True, ws_url: str = WSS_EDGE_URL
) -> dict[str, object]:
    center: dict[str, object] = {
        "ws_url": ws_url,
        "enroll_url": ENROLL_URL,
        "tls_verify": tls_verify,
    }
    if ca_pem is not None:
        center["ca_pem"] = ca_pem
    return {
        "version": 1,
        "agent": {"name": "edge-ca", "state_dir": "state"},
        "center": center,
        "logging": {"level": "info", "dir": "logs"},
    }


def _write(tmp_path: Path, payload: dict[str, object], name: str = "edge.yaml") -> Path:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8")
    return path


def _device() -> DeviceIdentity:
    return DeviceIdentity(
        device_id="dev-test",
        device_code="ABCD-1234-5678",
        device_secret=Secret("device-secret"),
        center_url=None,
        enrolled_at=None,
    )


def _has_test_ca(context: ssl.SSLContext) -> bool:
    return any(
        TEST_CA_NAME in str(cert.get("subject", "")) for cert in context.get_ca_certs()
    )


def test_edge_config_accepts_inline_ca(tmp_path: Path) -> None:
    config = load_edge_config(_write(tmp_path, _raw(ca_pem=CA_PEM)))

    assert config.center.ca_pem == CA_PEM
    assert config.center.tls_verify is True


def test_edge_config_ca_pem_is_optional(tmp_path: Path) -> None:
    config = load_edge_config(_write(tmp_path, _raw()))

    assert config.center.ca_pem is None


def test_edge_config_rejects_invalid_ca(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as exc:
        load_edge_config(_write(tmp_path, _raw(ca_pem="not a certificate")))

    assert exc.value.field == "center.ca_pem"
    assert "center.ca_pem" in str(exc.value)
    assert "PEM" in str(exc.value)


def _fake_probe_connect(captured: dict[str, object]) -> object:
    class FakeConnect:
        def __init__(self, url: str, **kwargs: object) -> None:
            captured["url"] = url
            captured.update(kwargs)

        async def __aenter__(self) -> object:
            raise WebSocketException("stop before network")

        async def __aexit__(self, *_exc: object) -> bool:
            return False

    return FakeConnect


def test_probe_register_uses_inline_ca(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(edge_commands.websockets, "connect", _fake_probe_connect(captured))

    ok, _ = asyncio.run(
        edge_commands._probe_register(
            WSS_EDGE_URL, _device(), tls_verify=True, ca_pem=CA_PEM
        )
    )

    assert ok is False
    context = captured["ssl"]
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert _has_test_ca(context)


@pytest.mark.parametrize(
    ("tls_verify", "expected"),
    [(False, ssl.CERT_NONE), (True, ssl.CERT_REQUIRED)],
)
def test_probe_register_respects_tls_verify(
    monkeypatch: pytest.MonkeyPatch, tls_verify: bool, expected: ssl.VerifyMode
) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(edge_commands.websockets, "connect", _fake_probe_connect(captured))

    asyncio.run(
        edge_commands._probe_register(
            WSS_EDGE_URL, _device(), tls_verify=tls_verify, ca_pem=CA_PEM
        )
    )

    context = captured["ssl"]
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == expected


def test_probe_register_ws_url_omits_ssl(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(edge_commands.websockets, "connect", _fake_probe_connect(captured))

    asyncio.run(
        edge_commands._probe_register(
            WS_EDGE_URL, _device(), tls_verify=True, ca_pem=CA_PEM
        )
    )

    assert "ssl" not in captured


async def test_serve_once_passes_inline_ca(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = load_edge_config(_write(tmp_path, _raw(ca_pem=CA_PEM)))
    captured: dict[str, object] = {}

    class StopServe(Exception):
        pass

    class FakeConnect:
        def __init__(self, url: str, **kwargs: object) -> None:
            captured["url"] = url
            captured.update(kwargs)

        async def __aenter__(self) -> object:
            raise StopServe

        async def __aexit__(self, *_exc: object) -> bool:
            return False

    monkeypatch.setattr(edge_main, "agent_credentials", lambda _config: ("dev-test", "secret"))
    monkeypatch.setattr(edge_main.websockets, "connect", FakeConnect)

    with pytest.raises(StopServe):
        await edge_main.serve_once(config)

    assert captured["url"] == WSS_EDGE_URL
    context = captured["ssl"]
    assert isinstance(context, ssl.SSLContext)
    assert _has_test_ca(context)


def _fake_httpx_client(captured: dict[str, object], response: object | None = None) -> object:
    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_exc: object) -> bool:
            return False

        def get(self, _url: str) -> object | None:
            return response

        def post(self, _url: str, **_kwargs: object) -> object | None:
            return response

    return FakeClient


@pytest.mark.parametrize(
    ("tls_verify", "kind"),
    [(True, "context"), (False, "disabled"), (True, "default")],
)
def test_check_outbound_uses_inline_ca_or_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tls_verify: bool,
    kind: str,
) -> None:
    payload = _raw(
        ca_pem=CA_PEM if kind == "context" else None,
        tls_verify=tls_verify,
    )
    config = load_edge_config(_write(tmp_path, payload))
    captured: dict[str, object] = {}
    monkeypatch.setattr(edge_commands.httpx, "Client", _fake_httpx_client(captured))

    result = edge_commands._check_outbound("https://center.example.test", config)

    assert result["ok"] is True
    if kind == "context":
        verify = captured["verify"]
        assert isinstance(verify, ssl.SSLContext)
        assert verify.verify_mode == ssl.CERT_REQUIRED
        assert _has_test_ca(verify)
    elif kind == "disabled":
        assert captured["verify"] is False
    else:
        assert captured["verify"] is True


def test_enroll_uses_inline_ca_and_prints_no_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = load_edge_config(_write(tmp_path, _raw(ca_pem=CA_PEM)))
    captured: dict[str, object] = {}

    class FakeResponse:
        status_code = 500
        text = "{}"

    monkeypatch.setattr(edge_commands, "load_or_create_install_id", lambda _state: "install-1")
    monkeypatch.setattr(
        edge_commands.httpx,
        "Client",
        _fake_httpx_client(captured, FakeResponse()),
    )

    code = edge_commands.enroll(config, token=EDGE_TOKEN, center=None, as_json=True)
    output = capsys.readouterr()

    assert code == 1
    verify = captured["verify"]
    assert isinstance(verify, ssl.SSLContext)
    assert _has_test_ca(verify)
    assert output.out.count(EDGE_TOKEN) == 0
    assert output.err.count(EDGE_TOKEN) == 0
    assert output.out.count(CA_PEM.strip()) == 0
    assert output.err.count(CA_PEM.strip()) == 0
