from __future__ import annotations

import importlib.util
import subprocess

import pytest
from PyInstaller.archive import readers
from PyInstaller.archive.writers import CArchiveWriter
from tools import build


@pytest.mark.parametrize("no_gui", [False, True])
def test_linux_edge_qt_excludes(monkeypatch, tmp_path, no_gui):
    monkeypatch.setattr(build.sys, "platform", "linux")
    monkeypatch.setattr(build, "EXE_SUFFIX", "")
    monkeypatch.setattr(build, "BUILD", tmp_path / "build")
    monkeypatch.setattr(build, "DIST", tmp_path / "dist")
    monkeypatch.setenv("EDGE_ENROLL", "edge_enroll-" + "a" * 32)

    def fake_pyinstaller(command, **kwargs):
        excludes = [command[index + 1] for index, arg in enumerate(command)
                    if arg == "--exclude-module"]
        assert tuple(excludes) == (
            build.ONEFILE_EXCLUDES + ("distutils", "setuptools") + ("PySide6", "shiboken6")
        )
        assert "--noupx" in command
        assert "--strip" in command
        (build.DIST / "coglink-edge").touch()
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(build.subprocess, "run", fake_pyinstaller)
    options = {"no_gui": True} if no_gui else {}
    assert build.build_one("edge", edge_example=True, **options).is_file()


@pytest.mark.parametrize("flags", [[], ["--no-gui"]])
def test_linux_cli_bypasses_qt_requirement(monkeypatch, flags):
    monkeypatch.setattr(build.sys, "platform", "linux")
    monkeypatch.setattr(importlib.util, "find_spec", lambda _: None)
    monkeypatch.setenv("EDGE_ENROLL", "edge_enroll-" + "a" * 32)

    class BuildStarted(Exception):
        pass

    def fake_build_one(target, *, no_gui, **kwargs):
        assert target == "edge"
        assert no_gui is True
        raise BuildStarted

    monkeypatch.setattr(build, "build_one", fake_build_one)
    with pytest.raises(BuildStarted):
        build.main(["--only", "edge", *flags])


@pytest.mark.parametrize("platform, target", [("linux", "client"), ("win32", "edge")])
def test_no_gui_requires_linux_edge(monkeypatch, platform, target):
    monkeypatch.setattr(build.sys, "platform", platform)
    with pytest.raises(SystemExit, match="2"):
        build.main(["--only", target, "--no-gui"])


def test_verify_no_qt_reads_onefile_archive(tmp_path):
    payload = tmp_path / "payload"
    payload.write_bytes(b"example")
    clean = tmp_path / "clean"
    CArchiveWriter(str(clean), [("libexample.so", str(payload), True, "b")], "python312.dll")
    build._verify_no_qt(clean)

    contaminated = tmp_path / "contaminated.exe"
    names = (
        r"PySide6\QtCore.pyd", "Shiboken6/sample.pyd", "libQt6Core.so.6",
        "OpenGL32SW.DLL", "pyi_rth_pyside6",
    )
    CArchiveWriter(
        str(contaminated), [(name, str(payload), True, "b") for name in names], "python312.dll"
    )
    with pytest.raises(SystemExit, match="含 Qt 归档条目") as exc:
        build._verify_no_qt(contaminated)
    assert all(name.replace("\\", "/") in str(exc.value).replace("\\", "/") for name in names)


@pytest.mark.parametrize("platform, suffix", [("linux", ""), ("win32", ".exe")])
def test_assemble_only_rejects_qt_in_headless_edge(monkeypatch, tmp_path, platform, suffix):
    monkeypatch.setattr(build.sys, "platform", platform)
    monkeypatch.setattr(build, "EXE_SUFFIX", suffix)
    monkeypatch.setattr(build, "DIST", tmp_path)
    (tmp_path / f"coglink-edge{suffix}").touch()
    name = "coglink-edge-console.exe" if platform == "win32" else "coglink-edge"
    binary = tmp_path / name
    payload = tmp_path / "payload"
    payload.write_bytes(b"example")
    CArchiveWriter(str(binary), [("PySide6/QtCore.pyd", str(payload), True, "b")], "python312.dll")

    with pytest.raises(SystemExit, match=r"PySide6[/\\]QtCore\.pyd"):
        build.main(["--only", "edge", "--assemble-only"])


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_onefile_version_checks_stdout_and_embedded_metadata(monkeypatch, tmp_path, newline):
    binary = tmp_path / "coglink-edge-console.exe"
    version = "2.0.2"
    output = version.encode() + newline
    result = subprocess.CompletedProcess([str(binary), "--version"], 0, output, b"")
    monkeypatch.setattr(build.subprocess, "run", lambda *args, **kwargs: result)

    class Archive:
        toc = {r"coglink-2.0.2.dist-info\METADATA": None}

        def extract(self, entry):
            return f"Name: coglink\nVersion: {version}\n".encode()

    monkeypatch.setattr(readers, "CArchiveReader", lambda _: Archive())
    build._verify_onefile_version(binary, version)

    result.returncode = 1
    with pytest.raises(SystemExit, match="--version"):
        build._verify_onefile_version(binary, version)
    with pytest.raises(SystemExit, match="METADATA"):
        build._verify_onefile_version(binary, "2.0.1", windowed=True)
