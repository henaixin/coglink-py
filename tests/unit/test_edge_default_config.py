"""P5-PKG-10：edge 默认配置路径与新旧的兼容规则（`12` §4.4）。

新路径 `/etc/coglink-edge/edge.yaml` 是默认值；旧路径 `/etc/coglink-agent/config.yaml`
只在「旧存在且新不存在」时兜底读取，并且必须打一条可被看见的弃用警告——不静默。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coglink.edge import __main__ as edge_main


def _point_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    current = tmp_path / "etc" / "coglink-edge" / "edge.yaml"
    legacy = tmp_path / "etc" / "coglink-agent" / "config.yaml"
    monkeypatch.setattr(edge_main, "DEFAULT_CONFIG_PATH", str(current))
    monkeypatch.setattr(edge_main, "LEGACY_CONFIG_PATH", str(legacy))
    return current, legacy


def test_new_path_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    current, legacy = _point_paths(monkeypatch, tmp_path)
    current.parent.mkdir(parents=True)
    current.write_text("version: 1\n", encoding="utf-8")
    legacy.parent.mkdir(parents=True)
    legacy.write_text("version: 1\n", encoding="utf-8")

    assert edge_main.resolve_default_config_path() == current
    assert capsys.readouterr().err == ""


def test_legacy_path_falls_back_with_visible_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    current, legacy = _point_paths(monkeypatch, tmp_path)
    legacy.parent.mkdir(parents=True)
    legacy.write_text("version: 1\n", encoding="utf-8")

    assert edge_main.resolve_default_config_path() == legacy
    err = capsys.readouterr().err
    assert "DEPRECATED" in err
    assert str(legacy) in err
    assert str(current) in err


def test_neither_exists_returns_new_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    current, _ = _point_paths(monkeypatch, tmp_path)
    assert edge_main.resolve_default_config_path() == current
    assert capsys.readouterr().err == ""


def test_default_constant_matches_doc() -> None:
    assert edge_main.DEFAULT_CONFIG_PATH == "/etc/coglink-edge/edge.yaml"
    assert edge_main.LEGACY_CONFIG_PATH == "/etc/coglink-agent/config.yaml"
