"""R5-06：edge 身份只能来自 `<state_dir>/device.json`（`06` S19、`05` §3.2）。

没有 `device.json` 时 `run` 必须失败，并且**不得发起任何 WS 连接**；环境变量
不能提供身份，也不能绕开落盘。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coglink.common.config import EdgeConfig
from coglink.edge import __main__ as edge_main

DEVICE_ID = "dev-0123456789abcdef0123456789abcdef"
DEVICE_SECRET = "device-secret-from-file"


def write_edge_config(tmp_path: Path) -> tuple[Path, EdgeConfig]:
    config = EdgeConfig.model_validate(
        {
            "version": 1,
            "agent": {
                "name": "显示名-不是身份",
                "state_dir": (tmp_path / "state").as_posix(),
            },
            "center": {
                "ws_url": "ws://127.0.0.1:1/ws/v1/edge",
                "enroll_url": "http://127.0.0.1:1/api/v1/edge/enroll",
            },
            "logging": {"dir": (tmp_path / "log").as_posix()},
        }
    )
    path = tmp_path / "edge.yaml"
    path.write_text(
        yaml.safe_dump(config.model_dump(mode="json"), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path, config


def write_device(state_dir: Path) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "device.json"
    path.write_text(
        json.dumps(
            {
                "device_id": DEVICE_ID,
                "device_code": "7K2M-9QX4-RBDV",
                "device_secret": DEVICE_SECRET,
                "center_url": "http://127.0.0.1:1",
                "enrolled_at": "2026-11-14T00:00:00.000Z",
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


def test_credentials_come_from_device_file(tmp_path: Path) -> None:
    _, config = write_edge_config(tmp_path)
    write_device(Path(config.agent.state_dir))

    assert edge_main.agent_credentials(config) == (DEVICE_ID, DEVICE_SECRET)


def test_run_without_device_file_fails_without_ws_connect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, _ = write_edge_config(tmp_path)
    connects: list[object] = []

    def forbidden_connect(*args: object, **kwargs: object) -> object:
        connects.append((args, kwargs))
        raise AssertionError("没有 device.json 时不得建立 WS 连接")

    monkeypatch.setattr(edge_main.websockets, "connect", forbidden_connect)

    with pytest.raises(SystemExit) as excinfo:
        edge_main.main(["run", "--config", str(config_path)])
    assert excinfo.value.code not in (0, None)
    assert connects == []


def test_env_cannot_supply_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, _ = write_edge_config(tmp_path)
    monkeypatch.setenv("COGLINK_EDGE_SECRET", DEVICE_SECRET)
    monkeypatch.setenv("COGLINK_EDGE_ENTITY_ID", DEVICE_ID)
    connects: list[object] = []

    def forbidden_connect(*args: object, **kwargs: object) -> object:
        connects.append((args, kwargs))
        raise AssertionError("env 不得提供身份并建立 WS 连接")

    monkeypatch.setattr(edge_main.websockets, "connect", forbidden_connect)

    with pytest.raises(SystemExit) as excinfo:
        edge_main.main(["run", "--config", str(config_path)])
    assert excinfo.value.code not in (0, None)
    assert connects == []


def test_alias_function_removed() -> None:
    assert not hasattr(edge_main, "agent_secret")
