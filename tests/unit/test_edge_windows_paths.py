"""R19：Windows 上不要把 `/var/...` 当成相对路径落到 onefile 临时目录。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from coglink.common import config as cfg

EDGE_YAML = """\
version: 1
agent:
  name: "edge-01"
  state_dir: "/var/lib/coglink-edge"
center:
  ws_url: "wss://example.test:10083/ws/v1/edge"
  enroll_url: "https://example.test:10083/api/v1/edge/enroll"
tokens:
  edge_token: "edge_enroll-0123456789abcdef0123456789abcdef"
logging:
  level: "info"
  dir: "/var/log/coglink-edge"
"""


def test_posix_system_path_detection() -> None:
    assert cfg._posix_system_path("/var/lib/coglink-edge")
    assert cfg._posix_system_path("/opt/coglink-edge")
    assert not cfg._posix_system_path("./state")
    assert not cfg._posix_system_path("//server/share")


def test_windows_maps_linux_paths_to_local_app_data(tmp_path: Path) -> None:
    state, logs = cfg._platform_edge_paths(
        "/var/lib/coglink-edge",
        "/var/log/coglink-edge",
        platform="win32",
        local_app_data=str(tmp_path),
    )

    assert state == str(tmp_path / "CogLink" / "edge" / "state")
    assert logs == str(tmp_path / "CogLink" / "edge" / "logs")


def test_windows_keeps_relative_paths(tmp_path: Path) -> None:
    state, logs = cfg._platform_edge_paths(
        "./state", "./logs", platform="win32", local_app_data=str(tmp_path)
    )

    assert (state, logs) == ("./state", "./logs")


def test_linux_paths_untouched() -> None:
    assert cfg._platform_edge_paths(
        "/var/lib/coglink-edge", "/var/log/coglink-edge", platform="linux", local_app_data=None
    ) == ("/var/lib/coglink-edge", "/var/log/coglink-edge")


def test_load_on_windows_uses_writable_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    appdata = tmp_path / "appdata"
    monkeypatch.setenv("LOCALAPPDATA", str(appdata))
    monkeypatch.setattr(sys, "platform", "win32")
    path = tmp_path / "edge.yaml"
    path.write_text(EDGE_YAML, encoding="utf-8")

    loaded = cfg.load_edge_layers(path)

    assert loaded.config.agent.state_dir == str(appdata / "CogLink" / "edge" / "state")
    assert loaded.config.logging.dir == str(appdata / "CogLink" / "edge" / "logs")
