from __future__ import annotations

import importlib.util
import subprocess

import pytest
from tools import build


@pytest.mark.parametrize("no_gui", [False, True])
def test_linux_edge_qt_excludes(monkeypatch, tmp_path, no_gui):
    monkeypatch.setattr(build.sys, "platform", "linux")
    monkeypatch.setattr(build, "EXE_SUFFIX", "")
    monkeypatch.setattr(build, "BUILD", tmp_path / "build")
    monkeypatch.setattr(build, "DIST", tmp_path / "dist")
    config = tmp_path / "edge.yaml"
    config.write_text("version: 1\n", encoding="utf-8")

    def fake_pyinstaller(command, **kwargs):
        excludes = [command[index + 1] for index, arg in enumerate(command)
                    if arg == "--exclude-module"]
        qt_excludes = ("PySide6", "shiboken6") if no_gui else build.EDGE_QT_EXCLUDES
        assert tuple(excludes) == build.ONEFILE_EXCLUDES + ("distutils", "setuptools") + qt_excludes
        assert "--noupx" in command
        assert "--strip" in command
        (build.DIST / "coglink-edge").touch()
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(build.subprocess, "run", fake_pyinstaller)
    options = {"no_gui": True} if no_gui else {}
    assert build.build_one("edge", edge_config=config, **options).is_file()


def test_headless_cli_bypasses_qt_requirement(monkeypatch, capsys):
    monkeypatch.setattr(build.sys, "platform", "linux")
    monkeypatch.setattr(importlib.util, "find_spec", lambda _: None)

    class BuildStarted(Exception):
        pass

    def fake_build_one(target, *, edge_config, console, no_gui, version):
        assert target == "edge"
        assert no_gui is True
        raise BuildStarted

    monkeypatch.setattr(build, "build_one", fake_build_one)
    assert build.main(["--only", "edge"]) == 2
    assert "需要 PySide6" in capsys.readouterr().err
    with pytest.raises(BuildStarted):
        build.main(["--only", "edge", "--no-gui"])


@pytest.mark.parametrize("args", [["--only", "client"], ["--only", "edge", "--assemble-only"]])
def test_linux_headless_requires_compiling_edge(monkeypatch, args):
    monkeypatch.setattr(build.sys, "platform", "linux")
    with pytest.raises(SystemExit, match="2"):
        build.main([*args, "--no-gui"])
