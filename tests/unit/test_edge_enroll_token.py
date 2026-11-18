"""R14 E-2：首启注册使用配置里的 `tokens.edge_token`（P14-010）。"""

from __future__ import annotations

import json
import stat
from pathlib import Path

from coglink.common.config import EdgeConfig
from coglink.edge import commands

TOKEN = "edge_enroll-" + "0123456789abcdef" * 2
DEVICE = {
    "device_id": "dev-test-0001",
    "device_code": "ABCD-1234",
    "device_secret": "secret-value",
    "center_time": "2026-11-18T00:00:00Z",
}


def _config(tmp_path: Path) -> EdgeConfig:
    return EdgeConfig.model_validate(
        {
            "version": 1,
            "agent": {"name": "edge-01", "state_dir": (tmp_path / "state").as_posix()},
            "center": {
                "ws_url": "wss://example.test/ws/v1/edge",
                "enroll_url": "https://example.test/api/v1/edge/enroll",
            },
            "logging": {"level": "info", "dir": (tmp_path / "log").as_posix()},
            "tokens": {"edge_token": TOKEN},
        }
    )


class _Response:
    status_code = 201
    text = json.dumps(DEVICE)


class _EnrollClient:
    captured: dict[str, object] = {}

    def __init__(self, *args: object, **kwargs: object) -> None:
        pass

    def __enter__(self) -> _EnrollClient:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def post(self, url: str, json: dict[str, object] | None = None) -> _Response:
        _EnrollClient.captured = {"url": url, "json": json or {}}
        return _Response()


class _NoNetworkClient(_EnrollClient):
    def post(self, url: str, json: dict[str, object] | None = None) -> _Response:
        raise AssertionError("已有 device.json 时不得再次注册")


def test_first_run_enroll(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(commands.httpx, "Client", _EnrollClient)
    _EnrollClient.captured = {}
    config = _config(tmp_path)

    rc = commands.enroll(config, token=None, center=None, as_json=True)

    assert rc == 0
    assert _EnrollClient.captured["json"]["edge_token"] == TOKEN  # type: ignore[index]
    device_file = tmp_path / "state" / "device.json"
    assert device_file.is_file()
    assert stat.S_IMODE(device_file.stat().st_mode) == 0o600
    assert TOKEN not in capsys.readouterr().out


def test_second_start_no_enroll(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(commands.httpx, "Client", _EnrollClient)
    config = _config(tmp_path)
    assert commands.enroll(config, token=None, center=None, as_json=True) == 0

    monkeypatch.setattr(commands.httpx, "Client", _NoNetworkClient)
    assert commands.enroll(config, token=None, center=None, as_json=True) == 0
