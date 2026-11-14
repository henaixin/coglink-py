"""P5-PKG-10：edge 默认配置路径只认新落点（`12` §4.4、`09` §3.1）。

新路径 `/etc/coglink-edge/edge.yaml` 是唯一默认值。旧文件存在时只提示「请把
配置移到新路径」并以非零码退出，**不读取旧文件**——本版本不实现旧版兼容。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coglink.edge import __main__ as edge_main


def _point_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    current = tmp_path / "etc" / "coglink-edge" / "edge.yaml"
    retired = tmp_path / "etc" / "coglink-agent" / "config.yaml"
    monkeypatch.setattr(edge_main, "DEFAULT_CONFIG_PATH", str(current))
    monkeypatch.setattr(edge_main, "RETIRED_CONFIG_PATH", str(retired))
    return current, retired


def test_new_path_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    current, retired = _point_paths(monkeypatch, tmp_path)
    current.parent.mkdir(parents=True)
    current.write_text("version: 1\n", encoding="utf-8")
    retired.parent.mkdir(parents=True)
    retired.write_text("version: 1\n", encoding="utf-8")

    assert edge_main.resolve_default_config_path() == current
    assert capsys.readouterr().err == ""


def test_retired_path_is_refused_and_never_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    current, retired = _point_paths(monkeypatch, tmp_path)
    retired.parent.mkdir(parents=True)
    retired.write_text("version: 1\n", encoding="utf-8")

    with pytest.raises(SystemExit) as excinfo:
        edge_main.resolve_default_config_path()
    assert excinfo.value.code != 0

    err = capsys.readouterr().err
    assert "请把配置移到新路径" in err
    assert str(retired) in err
    assert str(current) in err


def test_neither_exists_returns_new_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    current, _ = _point_paths(monkeypatch, tmp_path)
    assert edge_main.resolve_default_config_path() == current
    assert capsys.readouterr().err == ""


def test_default_constant_matches_doc() -> None:
    assert edge_main.DEFAULT_CONFIG_PATH == "/etc/coglink-edge/edge.yaml"
    assert edge_main.RETIRED_CONFIG_PATH == "/etc/coglink-agent/config.yaml"
