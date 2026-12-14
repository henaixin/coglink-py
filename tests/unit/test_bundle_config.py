"""Client bundle config and the Edge launcher shim."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from tools import make_bundle as mb

from coglink.client import __main__ as entry

CLIENT_YAML = """\
version: 1
client:
  id: "01M84H0000000000000000000A"
  name: "office-pc"
center:
  ws_url: "wss://10.0.0.9:10083/ws/v1/client"
  api_url: "https://10.0.0.9:10083/api/v1"
credentials:
  token_store: "inline"
  token: "client-aaaabbbbccccddddeeeeffff00001111"
knowledge:
  node_id: "01M84H0000000000000000000A"
"""


def _fake_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, text: str) -> Path:
    packaging = tmp_path / "ops" / "packaging"
    packaging.mkdir(parents=True, exist_ok=True)
    (packaging / f"{kind}.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setattr(mb, "ROOT", tmp_path)
    monkeypatch.setattr(mb, "PACKAGING", packaging)
    return tmp_path


def test_client_yaml_is_verbatim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_root(tmp_path, monkeypatch, "client", CLIENT_YAML)

    assert mb._client_yaml() == CLIENT_YAML


def test_doctor_reports_config_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundled = tmp_path / "config" / "client.yaml"
    bundled.parent.mkdir(parents=True)
    bundled.write_text("version: 1\n", encoding="utf-8")
    monkeypatch.setattr(entry, "_bundled_config", lambda: bundled)
    monkeypatch.delenv("COGLINK_CONFIG", raising=False)

    assert entry._config_origin(None, bundled) == "包内 config/client.yaml"
    monkeypatch.setenv("COGLINK_CONFIG", str(bundled))
    assert entry._config_origin(None, bundled) == "$COGLINK_CONFIG"
    assert entry._config_origin(Path("x.yaml"), bundled) == "--config"
    assert sys.version_info >= (3, 12)


def test_windows_edge_uses_onefile_export_for_each_variant(tmp_path, monkeypatch):
    config = tmp_path / "site.yaml"
    monkeypatch.setenv("EDGE_ENROLL", "edge_enroll-" + "a" * 32)
    monkeypatch.setattr(mb, "DIST", tmp_path / "dist")
    monkeypatch.setattr(mb.subprocess, "check_output", lambda *args, **kwargs: "2.1.0\n")
    commands = []
    monkeypatch.setattr(mb, "_run", lambda label, command, env: commands.append((command, env)))
    assert mb.main([
        "--kind", "edge", "--platform", "windows-x86_64", "--edge-center-info", str(config),
    ]) == 0
    [(build, build_env), (gui, gui_env), (console, console_env)] = commands
    assert "--edge-center-info" in build and "--putty-dir" in build
    assert "EDGE_ENROLL" in build_env
    assert "EDGE_ENROLL" not in gui_env and "EDGE_ENROLL" not in console_env
    assert gui[-2:] == ["--windows-variant", "gui"]
    assert console[-2:] == ["--windows-variant", "console"]
