"""Encryption and migration through the Edge state and CLI entry points."""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest
import yaml

from coglink.common.config import EdgeConfig
from coglink.common.credentials import Secret
from coglink.edge import __main__ as edge
from coglink.edge import bundled, commands, state

TOKEN = "edge_enroll-" + "12" * 16
OTHER_TOKEN = "edge_enroll-" + "34" * 16
DEVICE_ID = "dev-crypto-test-original"
DEVICE_SECRET = "device-crypto-test-secret"


def embedded_settings(tmp_path: Path, token: str) -> dict:
    return {
        "version": 1,
        "agent": {"name": "test-edge", "state_dir": str(tmp_path / "state")},
        "center": {
            "ws_url": "ws://center.example.invalid/ws/v1/edge",
            "enroll_url": "http://center.example.invalid/api/v1/edge/enroll",
        },
        "tokens": {"edge_token": token},
        "logging": {"dir": str(tmp_path / "logs")},
    }


def embed(monkeypatch: pytest.MonkeyPatch, settings: dict) -> None:
    encoded = base64.b64encode(yaml.safe_dump(settings).encode()).decode()
    monkeypatch.setattr(bundled, "EMBEDDED_CONFIG", ("", "", "", "", encoded))


@pytest.fixture
def encryption_key() -> Iterator[None]:
    state.set_device_key(state.derive_device_key(TOKEN))
    try:
        yield
    finally:
        state.set_device_key(None)


def write_identity(directory: Path, *, filename: str = state.DEVICE_FILENAME) -> Path:
    return state.write_device(
        directory,
        device_id=DEVICE_ID,
        device_secret=Secret(DEVICE_SECRET),
        device_code="TEST-EDGE-CODE",
        center_url="http://center.example.invalid",
        local_password=Secret("123456"),
        enrolled_at="2026-12-14T00:00:00Z",
        filename=filename,
    )


def test_automatic_enrollment_encrypts_and_uses_embedded_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    embed(monkeypatch, embedded_settings(tmp_path, TOKEN))
    config_path = tmp_path / "edge.yaml"
    config_path.write_text(yaml.safe_dump(embedded_settings(tmp_path, OTHER_TOKEN)))
    monkeypatch.setenv("COGLINK__TOKENS__EDGE_TOKEN", OTHER_TOKEN)
    attempts = []

    def post(client: httpx.Client, url: str, *, json: dict[str, object]) -> httpx.Response:
        assert json["edge_token"] == TOKEN
        attempts.append(url)
        return httpx.Response(
            201,
            json={
                "device_id": DEVICE_ID,
                "device_code": "TEST-EDGE-CODE",
                "device_secret": DEVICE_SECRET,
            },
        )

    async def serve(config: EdgeConfig, *, on_connected: Callable[[], None]) -> None:
        assert edge.agent_credentials(config) == (DEVICE_ID, DEVICE_SECRET)
        on_connected()
        raise KeyboardInterrupt

    monkeypatch.setattr(httpx.Client, "post", post)
    monkeypatch.setattr(edge, "serve_once", serve)
    assert edge.main(["run", "--no-gui", "--config", str(config_path)]) == 0
    path = tmp_path / "state" / state.DEVICE_FILENAME
    ciphertext = path.read_bytes()
    assert ciphertext.startswith(state.DEVICE_FILE_MAGIC)
    with pytest.raises(json.JSONDecodeError):
        json.loads(ciphertext)
    assert DEVICE_ID.encode() not in ciphertext
    assert DEVICE_SECRET.encode() not in ciphertext
    if os.name != "nt":
        assert state.file_mode(path) == 0o600
    assert edge.main(["run", "--no-gui"]) == 0
    assert len(attempts) == 1
    assert path.read_bytes() == ciphertext
    assert TOKEN not in capsys.readouterr().err


@pytest.mark.parametrize("change", ["ciphertext", "kcv", "kcv_nonce", "token", "malformed"])
def test_invalid_encrypted_state_fails_closed(
    change: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    encryption_key: None,
) -> None:
    path = write_identity(tmp_path / "state")
    if change in {"ciphertext", "kcv"}:
        blob = bytearray(
            base64.urlsafe_b64decode(path.read_bytes()[len(state.DEVICE_FILE_MAGIC) :])
        )
        blob[20 if change == "ciphertext" else 0] ^= 1
        path.write_bytes(state.DEVICE_FILE_MAGIC + base64.urlsafe_b64encode(blob))
    if change == "kcv_nonce":
        encoded = bytearray(path.read_bytes()[len(state.DEVICE_FILE_MAGIC) :])
        alphabet = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        # This Base64 character spans the final KCV byte and the first nonce byte.
        boundary = 10
        encoded[boundary] = alphabet[alphabet.index(encoded[boundary]) ^ 0b000101]
        path.write_bytes(state.DEVICE_FILE_MAGIC + encoded)
    if change == "malformed":
        path.write_bytes(state.DEVICE_FILE_MAGIC + b"!")
    token = OTHER_TOKEN if change == "token" else TOKEN
    embed(monkeypatch, embedded_settings(tmp_path, token))
    monkeypatch.delenv("COGLINK_EDGE_CONFIG", raising=False)
    original = path.read_bytes()

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("Encrypted state errors must stop before enrollment or connection")

    monkeypatch.setattr(httpx.Client, "post", unexpected)
    monkeypatch.setattr(edge, "serve_once", unexpected)
    assert edge.main(["run", "--no-gui"]) == 3
    stderr = capsys.readouterr().err
    if change in {"token", "kcv_nonce"}:
        assert "设备文件可能已损坏，或内嵌注册令牌可能已变更" in stderr
        assert "备份状态目录，再核对原交付包" in stderr
        assert "删除 state" not in stderr
    else:
        assert "设备文件损坏，无法解密" in stderr
    assert all(value not in stderr for value in (TOKEN, OTHER_TOKEN, DEVICE_SECRET, "Traceback"))
    assert path.read_bytes() == original


def test_pending_and_backup_preserve_encryption(tmp_path: Path, encryption_key: None) -> None:
    current = write_identity(tmp_path)
    pending = write_identity(tmp_path, filename=state.PENDING_DEVICE_FILENAME)
    ciphertext = current.read_bytes()
    assert pending.read_bytes().startswith(state.DEVICE_FILE_MAGIC)
    assert pending.read_bytes() != ciphertext  # Each write uses a fresh nonce.
    assert state.read_device(tmp_path, filename=pending.name).device_id == DEVICE_ID
    state.backup_device(tmp_path)
    assert current.with_suffix(".json.bak").read_bytes() == ciphertext
    assert not state.migrate_device_file(tmp_path)
    assert current.read_bytes() == ciphertext


@pytest.mark.parametrize("command", ["run", "enroll"])
@pytest.mark.parametrize("failure", ["replace", "lock"])
def test_migration_failure_stops_command_and_preserves_identity_for_retry(
    command: str,
    failure: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_dir = tmp_path / "state"
    path = write_identity(state_dir)
    original = path.read_bytes()
    embed(monkeypatch, embedded_settings(tmp_path, TOKEN))
    monkeypatch.delenv("COGLINK_EDGE_CONFIG", raising=False)
    args = [command, "--no-gui" if command == "run" else "--json"]
    connections = []

    def unexpected_enrollment(*args: object, **kwargs: object) -> None:
        pytest.fail("An existing identity must not trigger a new enrollment")

    async def serve(config: EdgeConfig, *, on_connected: Callable[[], None]) -> None:
        connections.append(edge.agent_credentials(config))
        on_connected()
        raise KeyboardInterrupt

    def deny_replace(source: Path, destination: Path) -> None:
        assert destination == path
        raise PermissionError("simulated read-only state directory")

    monkeypatch.setattr(httpx.Client, "post", unexpected_enrollment)
    monkeypatch.setattr(edge, "serve_once", serve)
    if failure == "lock":
        with state.lock_enrollment(state_dir):
            result = edge.main(args)
    else:
        with monkeypatch.context() as patch:
            patch.setattr(state.os, "replace", deny_replace)
            result = edge.main(args)

    output = capsys.readouterr()
    if command == "enroll":
        payload = json.loads(output.out)
        assert payload["status"] == "blocked"
        message = payload["error"]["message"]
    else:
        message = output.err
    assert result != 0
    assert "device.json 加密迁移失败" in message
    assert all(value not in message for value in (TOKEN, DEVICE_SECRET, "Traceback"))
    assert not connections
    assert path.read_bytes() == original
    assert not list(state_dir.glob(".device.json.*.tmp"))

    assert edge.main(args) == 0
    assert path.read_bytes().startswith(state.DEVICE_FILE_MAGIC)
    assert connections == ([(DEVICE_ID, DEVICE_SECRET)] if command == "run" else [])
    with monkeypatch.context() as patch:
        patch.setattr(state, "_device_key", state.derive_device_key(TOKEN))
        assert state.read_device(state_dir).device_id == DEVICE_ID


@pytest.mark.skipif(os.name == "nt", reason="status/doctor 的 POSIX 权限检查")
@pytest.mark.parametrize("command", ["status", "doctor"])
def test_diagnostics_read_encrypted_identity_and_report_corruption(
    command: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    encryption_key: None,
) -> None:
    path = write_identity(tmp_path / "state")
    embed(monkeypatch, embedded_settings(tmp_path, TOKEN))
    monkeypatch.delenv("COGLINK_EDGE_CONFIG", raising=False)
    monkeypatch.setattr(
        commands, "_check_outbound", lambda *args: {"id": "outbound_center", "ok": False}
    )

    assert edge.main([command, "--json"]) == 0
    good = json.loads(capsys.readouterr().out)
    if command == "status":
        assert good["registered"] is True
    else:
        assert next(check for check in good["checks"] if check["id"] == "device_file")["ok"]

    damaged = state.DEVICE_FILE_MAGIC + b"!"
    path.write_bytes(damaged)
    assert edge.main([command, "--json"]) == 0
    bad = capsys.readouterr().out
    assert json.loads(bad)["status"] == "blocked"
    assert "设备文件损坏，无法解密" in bad
    assert DEVICE_SECRET not in bad
    assert path.read_bytes() == damaged
