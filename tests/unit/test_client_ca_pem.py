"""v2 `client.yaml` inline center CA (`center.ca_pem`)."""

from __future__ import annotations

import ssl
from pathlib import Path

import pytest
import yaml

from coglink.client import runtime as runtime_module
from coglink.client import sync_tools as sync_tools_module
from coglink.client.runtime import ssl_context_for
from coglink.client.sync_tools import SyncTools
from coglink.common.config import ConfigError, load_client_config

WS_CLIENT_URL = "ws://127.0.0.1:18181/ws/v1/client"
WSS_CLIENT_URL = "wss://center.example.test/ws/v1/client"
TEST_CA_NAME = "CogLink Inline Test CA"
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


def _raw(*, ca_pem: object = None, tls_verify: bool = True) -> dict[str, object]:
    center: dict[str, object] = {
        "ws_url": WSS_CLIENT_URL,
        "api_url": "https://center.example.test/api/v1",
        "tls_verify": tls_verify,
    }
    if ca_pem is not None:
        center["ca_pem"] = ca_pem
    return {
        "version": 1,
        "client": {"id": "client-ca", "name": "ca"},
        "center": center,
        "credentials": {"token_store": "inline", "token": "test-token"},
        "knowledge": {"node_id": "client-ca"},
        "logging": {"file": "client.log"},
    }


def _write(tmp_path: Path, payload: dict[str, object], name: str = "client.yaml") -> Path:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8")
    return path


def _has_test_ca(context: ssl.SSLContext) -> bool:
    return any(
        TEST_CA_NAME in str(cert.get("subject", "")) for cert in context.get_ca_certs()
    )


def test_client_config_accepts_inline_ca(tmp_path: Path) -> None:
    config = load_client_config(_write(tmp_path, _raw(ca_pem=CA_PEM)))

    assert config.center.ca_pem == CA_PEM
    assert config.center.tls_verify is True


def test_client_config_ca_pem_is_optional(tmp_path: Path) -> None:
    config = load_client_config(_write(tmp_path, _raw()))

    assert config.center.ca_pem is None


def test_client_config_rejects_invalid_ca(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as exc:
        load_client_config(_write(tmp_path, _raw(ca_pem="not a certificate")))

    assert exc.value.field == "center.ca_pem"
    assert "center.ca_pem" in str(exc.value)
    assert "PEM" in str(exc.value)


def test_ssl_context_uses_inline_ca() -> None:
    context = ssl_context_for(WSS_CLIENT_URL, tls_verify=True, ca_pem=CA_PEM)

    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert _has_test_ca(context)


def test_ssl_context_without_ca_keeps_library_default() -> None:
    assert ssl_context_for(WSS_CLIENT_URL, tls_verify=True) is True


def test_ws_url_never_gets_a_context_even_with_ca() -> None:
    assert ssl_context_for(WS_CLIENT_URL, tls_verify=True, ca_pem=CA_PEM) is None


def test_tls_verify_false_disables_verification_with_ca() -> None:
    context = ssl_context_for(WSS_CLIENT_URL, tls_verify=False, ca_pem=CA_PEM)

    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_NONE
    assert context.check_hostname is False


def test_invalid_inline_ca_raises_clear_error() -> None:
    with pytest.raises(ValueError, match="center.ca_pem"):
        ssl_context_for(WSS_CLIENT_URL, tls_verify=True, ca_pem="not a certificate")


async def test_open_socket_passes_inline_ca_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = load_client_config(_write(tmp_path, _raw(ca_pem=CA_PEM)))
    captured: dict[str, object] = {}

    async def fake_connect(url: str, **kwargs: object) -> object:
        captured["url"] = url
        captured.update(kwargs)
        return object()

    class FakeAdapter:
        def __init__(self, connection: object) -> None:
            self.connection = connection

    monkeypatch.setattr(runtime_module.websockets, "connect", fake_connect)
    monkeypatch.setattr(runtime_module, "WebsocketsAdapter", FakeAdapter)

    adapter = await runtime_module._open_socket(config)

    assert isinstance(adapter, FakeAdapter)
    assert captured["url"] == WSS_CLIENT_URL
    context = captured["ssl"]
    assert isinstance(context, ssl.SSLContext)
    assert _has_test_ca(context)


@pytest.mark.parametrize("tls_verify", [True, False])
def test_sync_tools_passes_ca_context_to_httpx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tls_verify: bool
) -> None:
    captured: dict[str, object] = {}

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(sync_tools_module.httpx, "AsyncClient", FakeClient)
    tools = SyncTools(
        node_id="node-ca",
        workspace=tmp_path / "workspace",
        state_dir=tmp_path / "state",
        api_url="https://center.example.test/api/v1",
        tls_verify=tls_verify,
        ca_pem=CA_PEM,
    )

    assert isinstance(tools._client(), FakeClient)
    if tls_verify:
        verify = captured["verify"]
        assert isinstance(verify, ssl.SSLContext)
        assert verify.verify_mode == ssl.CERT_REQUIRED
        assert _has_test_ca(verify)
    else:
        assert captured["verify"] is False


def test_sync_tools_without_ca_keeps_default_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

    monkeypatch.setattr(sync_tools_module.httpx, "AsyncClient", FakeClient)
    tools = SyncTools(
        node_id="node-ca",
        workspace=tmp_path / "workspace",
        state_dir=tmp_path / "state",
        api_url="https://center.example.test/api/v1",
    )
    tools._client()

    assert captured["verify"] is True
