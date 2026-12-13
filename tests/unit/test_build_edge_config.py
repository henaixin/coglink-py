"""`tools/build.py --edge-config` selection without running PyInstaller."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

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


def _fake_run(commands: list[list[str]], dist: Path, suffix: str = "") -> object:
    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(list(command))
        name = command[command.index("--name") + 1]
        artifact = dist / f"{name}{suffix}"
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

    artifact = build_module.build_one("edge", edge_config=custom, embed_edge_config=True)

    assert artifact == dist / "coglink-edge"
    assert commands
    add_data = _add_data_args(commands[0])
    expected = f"{custom.resolve()}{os.pathsep}."
    assert expected in add_data
    assert f"{build_module.EDGE_CONFIG}{os.pathsep}." not in add_data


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

    build_module.build_one("edge", embed_edge_config=True)

    assert f"{default.resolve()}{os.pathsep}." in _add_data_args(commands[0])


def test_build_windows_edge_variants(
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
    monkeypatch.setattr(build_module, "EXE_SUFFIX", ".exe")
    commands: list[list[str]] = []
    monkeypatch.setattr(build_module.subprocess, "run", _fake_run(commands, dist, ".exe"))

    windowed = build_module.build_one("edge", edge_config=custom)
    console = build_module.build_one("edge", edge_config=custom, console=True)

    assert windowed == dist / "coglink-edge.exe"
    assert console == dist / "coglink-edge-console.exe"
    windowed_command, console_command = commands
    assert "--windowed" in windowed_command
    assert "--windowed" not in console_command
    for command in commands:
        assert "--onefile" in command
        assert "--noupx" in command
        assert "--strip" not in command
        excludes = {
            command[index + 1] for index, item in enumerate(command) if item == "--exclude-module"
        }
        assert excludes == {*build_module.ONEFILE_EXCLUDES, *build_module.EDGE_QT_EXCLUDES}
        assert excludes.isdisjoint({"distutils", "setuptools"})
        assert command[-1] == str(ROOT / "src/coglink/edge/__main__.py")
        assert not any("center-edge.yaml" in path for path in _add_data_args(command))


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
    config = tmp_path / "edge.yaml"
    config.write_text("version: 1\n", encoding="utf-8")
    commands: list[list[str]] = []
    version_commands: list[str] = []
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

    assert build_module.main(["--only", "edge", "--edge-config", str(config)]) == 0
    assert len(commands) == 2
    assert "coglink-edge-console.exe" in version_commands
    assert (dist / f"coglink-edge-{version}-windows-x86_64.zip").is_file()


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
