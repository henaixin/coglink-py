"""R12 / MF-1：local-client 也必须有 `serial` 配置段。

`11` §2.1 要求 edge-agent 与 local-client **各自**配置、各自校验。此前 `serial`
只挂在 `EdgeConfig` 上，控制端设 `COGLINK__SERIAL__ALLOW` 会被 `extra=forbid`
拒绝，不设则本机串口永久「未配置白名单」。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coglink.common.config import ClientConfig, ConfigError, load_client_config


def _raw(**serial: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "version": 1,
        "client": {"id": "client-serial", "name": "serial"},
        "center": {
            "ws_url": "ws://127.0.0.1:8080/ws/v1/client",
            "api_url": "http://127.0.0.1:8080/api/v1",
        },
        "credentials": {"token_store": "inline", "token": "test-token"},
        "knowledge": {"node_id": "client-serial"},
        "logging": {"file": "client.log"},
    }
    if serial:
        payload["serial"] = serial
    return payload


def _write(tmp_path: Path, payload: dict[str, object]) -> Path:
    path = tmp_path / "client.yaml"
    path.write_text(yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8")
    return path


def test_client_config_accepts_serial_section(tmp_path: Path) -> None:
    config = load_client_config(_write(tmp_path, _raw(allow=["/dev/ttyUSB*"], max_read_bytes=1024)))

    assert isinstance(config, ClientConfig)
    assert config.serial.allow == ["/dev/ttyUSB*"]
    assert config.serial.max_read_bytes == 1024


def test_client_config_serial_defaults_to_empty_allow(tmp_path: Path) -> None:
    config = load_client_config(_write(tmp_path, _raw()))

    assert config.serial.allow == []
    assert config.serial.max_read_bytes == 65536


def test_client_config_rejects_wildcard(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as exc:
        load_client_config(_write(tmp_path, _raw(allow=["*"])))

    assert "serial.allow" in str(exc.value)


def test_serial_allow_can_come_from_env(tmp_path: Path) -> None:
    """运维常用的 `COGLINK__SERIAL__ALLOW` 是逗号分隔串，必须能落到列表字段。"""
    config = load_client_config(
        _write(tmp_path, _raw()),
        env={"COGLINK__SERIAL__ALLOW": "/dev/ttyUSB*, /dev/ttyS0"},
    )

    assert config.serial.allow == ["/dev/ttyUSB*", "/dev/ttyS0"]
