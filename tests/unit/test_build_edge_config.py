"""`tools/build.py --edge-config` selection without running PyInstaller."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_build_module() -> ModuleType:
    path = ROOT / "tools" / "build.py"
    spec = importlib.util.spec_from_file_location("coglink_tools_build_edge_config", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def build_module() -> ModuleType:
    return _load_build_module()


def _fake_run(commands: list[list[str]], dist: Path) -> object:
    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(list(command))
        artifact = dist / "coglink-edge"
        artifact.write_bytes(b"\x7fELF" + b"\x00" * 16)
        artifact.chmod(0o755)
        return subprocess.CompletedProcess(command, 0, "", "")

    return run


def _add_data_args(command: list[str]) -> list[str]:
    return [
        command[index + 1]
        for index, item in enumerate(command)
        if item == "--add-data" and index + 1 < len(command)
    ]


def test_edge_config_argument_default_and_custom(
    build_module: ModuleType, tmp_path: Path
) -> None:
    parser = build_module.build_parser(["edge", "client"])

    assert parser.parse_args([]).edge_config == build_module.EDGE_CONFIG
    custom = tmp_path / "center-edge.yaml"
    assert parser.parse_args(["--edge-config", str(custom)]).edge_config == custom


def test_build_one_uses_custom_edge_config(
    build_module: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom = tmp_path / "center-edge.yaml"
    custom.write_text("version: 1\n", encoding="utf-8")
    dist = tmp_path / "dist"
    build = tmp_path / "build"
    monkeypatch.setattr(build_module, "DIST", dist)
    monkeypatch.setattr(build_module, "BUILD", build)
    commands: list[list[str]] = []
    monkeypatch.setattr(build_module.subprocess, "run", _fake_run(commands, dist))

    artifact = build_module.build_one("edge", edge_config=custom)

    assert artifact == dist / "coglink-edge"
    assert commands
    add_data = _add_data_args(commands[0])
    expected = f"{custom.resolve()}{os.pathsep}."
    assert expected in add_data
    assert f"{build_module.EDGE_CONFIG}{os.pathsep}." not in add_data


def test_build_one_omitted_uses_default_edge_config(
    build_module: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    default = tmp_path / "edge.yaml"
    default.write_text("version: 1\n", encoding="utf-8")
    dist = tmp_path / "dist"
    build = tmp_path / "build"
    monkeypatch.setattr(build_module, "EDGE_CONFIG", default)
    monkeypatch.setattr(build_module, "DIST", dist)
    monkeypatch.setattr(build_module, "BUILD", build)
    commands: list[list[str]] = []
    monkeypatch.setattr(build_module.subprocess, "run", _fake_run(commands, dist))

    build_module.build_one("edge")

    assert f"{default.resolve()}{os.pathsep}." in _add_data_args(commands[0])


def test_build_one_skips_strip_on_windows(
    build_module: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom = tmp_path / "center-edge.yaml"
    custom.write_text("version: 1\n", encoding="utf-8")
    dist = tmp_path / "dist"
    build = tmp_path / "build"
    monkeypatch.setattr(build_module, "DIST", dist)
    monkeypatch.setattr(build_module, "BUILD", build)
    monkeypatch.setattr(build_module.sys, "platform", "win32")
    commands: list[list[str]] = []
    monkeypatch.setattr(build_module.subprocess, "run", _fake_run(commands, dist))

    build_module.build_one("edge", edge_config=custom)

    assert commands
    assert "--windowed" in commands[0]
    assert "--strip" not in commands[0]
    assert "PySide6.QtWebEngineCore" in commands[0]


def test_missing_edge_config_fails_clearly(
    build_module: ModuleType, tmp_path: Path
) -> None:
    missing = tmp_path / "missing-edge.yaml"

    with pytest.raises(SystemExit) as exc:
        build_module._resolve_edge_config(missing)

    assert "不存在" in str(exc.value)
    assert str(missing) in str(exc.value)


def test_directory_as_edge_config_fails_clearly(
    build_module: ModuleType, tmp_path: Path
) -> None:
    with pytest.raises(SystemExit) as exc:
        build_module._resolve_edge_config(tmp_path)

    assert "不存在" in str(exc.value)
