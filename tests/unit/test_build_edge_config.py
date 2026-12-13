"""Edge build hooks and Windows entry points without running PyInstaller."""

from __future__ import annotations

import base64
import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
import yaml

from coglink.edge import bundled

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


def _fake_run(commands: list[list[str]], dist: Path, suffix: str = "") -> object:
    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(list(command))
        name = command[command.index("--name") + 1]
        artifact = dist / f"{name}{suffix}"
        artifact.write_bytes(b"\x7fELF" + b"\x00" * 16)
        artifact.chmod(0o755)
        return subprocess.CompletedProcess(command, 0, "", "")

    return run


def _embeds_yaml(command: list[str]) -> bool:
    """2.1.0（CORE-59）：edge 二进制不得内嵌任何 YAML 配置。"""
    return any(arg.endswith(".yaml" + os.pathsep + ".") for arg in _add_data_args(command))


def _add_data_args(command: list[str]) -> list[str]:
    return [
        command[index + 1]
        for index, item in enumerate(command)
        if item == "--add-data" and index + 1 < len(command)
    ]


def test_build_rejects_missing_token_before_pyinstaller(build_module, monkeypatch, capsys):
    monkeypatch.delenv("EDGE_ENROLL", raising=False)
    assert build_module.main(["--v2", "--only", "edge", "--edge-example"]) == 2
    assert capsys.readouterr().err == "[build] EDGE_ENROLL is required to build Edge\n"


def test_build_one_compiles_constant_into_runtime_hook(build_module, tmp_path, monkeypatch):
    token = "edge_enroll-" + "a1" * 16
    monkeypatch.setenv("EDGE_ENROLL", token)
    monkeypatch.setattr(build_module, "DIST", tmp_path / "dist")
    monkeypatch.setattr(build_module, "BUILD", tmp_path / "build")
    commands = []
    fake_run = _fake_run(commands, build_module.DIST)

    def run(command, **kwargs):
        assert "--onefile" in command
        assert "EDGE_ENROLL" not in kwargs["env"]
        hook = Path(command[command.index("--runtime-hook") + 1])
        text = hook.read_text(encoding="utf-8")
        assert "edge_enroll-" not in text
        assert not _embeds_yaml(command)
        exec(compile(text, str(hook), "exec"), {})
        payload = yaml.safe_load(base64.b64decode(bundled.EMBEDDED_CONFIG[-1], validate=True))
        assert payload["tokens"]["edge_token"] == token
        return fake_run(command)

    monkeypatch.setattr(bundled, "EMBEDDED_CONFIG", None)
    monkeypatch.setattr(build_module.subprocess, "run", run)
    assert build_module.build_one("edge", edge_example=True).is_file()
    assert len(commands) == 1
    assert not Path(commands[0][commands[0].index("--runtime-hook") + 1]).exists()


@pytest.mark.parametrize("platform, suffix", [("linux", ""), ("win32", ".exe")])
def test_build_client_excludes_edge_only_modules(
    build_module: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    platform: str, suffix: str,
) -> None:
    dist = tmp_path / "dist"
    monkeypatch.setattr(build_module, "DIST", dist)
    monkeypatch.setattr(build_module, "BUILD", tmp_path / "build")
    commands: list[list[str]] = []
    monkeypatch.setattr(build_module, "EXE_SUFFIX", suffix)
    monkeypatch.setattr(build_module, "sys", SimpleNamespace(
        platform=platform, executable=sys.executable, base_prefix=sys.base_prefix,
    ))
    monkeypatch.setattr(build_module.subprocess, "run", _fake_run(commands, dist, suffix))
    build_module.build_one("client")
    command = commands[0]
    excludes = {
        command[index + 1] for index, item in enumerate(command) if item == "--exclude-module"
    }
    expected = {*build_module.ONEFILE_EXCLUDES, "PySide6", "shiboken6"}
    if platform == "linux":
        expected.update({"distutils", "setuptools"})
    assert excludes == expected
    assert "--noupx" in command
    assert "--strip" not in command


def test_build_windows_edge_variants(
    build_module: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EDGE_ENROLL", "edge_enroll-" + "a" * 32)
    dist = tmp_path / "dist"
    build = tmp_path / "build"
    monkeypatch.setattr(build_module, "DIST", dist)
    monkeypatch.setattr(build_module, "BUILD", build)
    monkeypatch.setattr(build_module.sys, "platform", "win32")
    monkeypatch.setattr(build_module, "EXE_SUFFIX", ".exe")
    commands: list[list[str]] = []
    monkeypatch.setattr(build_module.subprocess, "run", _fake_run(commands, dist, ".exe"))

    windowed = build_module.build_one("edge", edge_example=True)
    console = build_module.build_one("edge", edge_example=True, console=True)

    assert windowed == dist / "coglink-edge.exe"
    assert console == dist / "coglink-edge-console.exe"
    windowed_command, console_command = commands
    assert "--windowed" in windowed_command
    assert "--windowed" not in console_command
    for command, qt_excludes in (
        (windowed_command, build_module.EDGE_QT_EXCLUDES),
        (console_command, build_module.EDGE_HEADLESS_EXCLUDES),
    ):
        assert "--onefile" in command
        assert "--noupx" in command
        assert "--strip" not in command
        excludes = {
            command[index + 1] for index, item in enumerate(command) if item == "--exclude-module"
        }
        assert excludes == {*build_module.ONEFILE_EXCLUDES, *qt_excludes}
        assert excludes.isdisjoint({"distutils", "setuptools"})
        assert command[-1] == str(ROOT / "src/coglink/edge/__main__.py")
        assert not _embeds_yaml(command)


def test_windows_build_main_packs_both_variants_and_checks_console_version(
    build_module: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dist, build, packs = (tmp_path / name for name in ("dist", "build", "packs"))
    for name, path in (("DIST", dist), ("BUILD", build), ("PACKS", packs)):
        monkeypatch.setattr(build_module, name, path)
    rc = build_module.rc
    monkeypatch.setattr(rc, "BUILD", build)
    monkeypatch.setattr(rc, "EXE_SUFFIX", ".exe")
    monkeypatch.setattr(rc, "host_platform", lambda: "windows-x86_64")
    monkeypatch.setitem(rc.REQUIRED_BY_KIND, "edge", ("bin/coglink-edge.exe",))
    monkeypatch.delenv("COGLINK_TARGET_PLATFORM", raising=False)
    monkeypatch.setattr(build_module, "EXE_SUFFIX", ".exe")
    monkeypatch.setattr(
        build_module,
        "sys",
        SimpleNamespace(
            platform="win32",
            executable=sys.executable,
            base_prefix=sys.base_prefix,
            stderr=sys.stderr,
        ),
    )
    version = rc.load_release().version
    monkeypatch.setenv("EDGE_ENROLL", "edge_enroll-" + "a" * 32)
    commands: list[list[str]] = []
    version_commands: list[str] = []
    qt_checks: list[Path] = []
    monkeypatch.setattr(build_module, "_verify_no_qt", qt_checks.append)
    fake_build = _fake_run(commands, dist, ".exe")
    real_run = subprocess.run

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[1:3] == ["-m", "PyInstaller"] and "--onefile" in command:
            return fake_build(command)
        if len(command) == 2 and command[1] == "--version" and command[0].endswith(".exe"):
            name = Path(command[0]).name
            version_commands.append(name)
            output = version if name == "coglink-edge-console.exe" else ""
            return subprocess.CompletedProcess(command, 0, output, "")
        return real_run(command, **kwargs)

    monkeypatch.setattr(build_module.subprocess, "run", run)

    assert build_module.main(["--only", "edge", "--edge-example"]) == 0
    assert len(commands) == 2
    assert qt_checks == [dist / "coglink-edge-console.exe"]
    assert "coglink-edge-console.exe" in version_commands
    assert (dist / f"coglink-edge-{version}-windows-x86_64.zip").is_file()
