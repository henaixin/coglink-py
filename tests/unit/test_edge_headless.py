"""edge 无界面启动和受损身份文件的回归测试。"""

from __future__ import annotations

import argparse
import builtins
import os
import subprocess
import sys
import threading
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from coglink.common.config import EdgeConfig
from coglink.edge import __main__ as edge
from coglink.edge import gui
from coglink.edge.commands import enroll
from coglink.edge.state import DEVICE_FILENAME


@pytest.mark.parametrize(("platform", "has_stdout"), [("linux", False), ("win32", True)])
def test_attach_windows_console_skips_ctypes(
    monkeypatch: pytest.MonkeyPatch, platform: str, has_stdout: bool
) -> None:
    stdout = StringIO() if has_stdout else None
    stderr = StringIO()
    streams = SimpleNamespace(platform=platform, stdout=stdout, stderr=stderr)
    monkeypatch.setattr(edge, "sys", streams)
    monkeypatch.setitem(sys.modules, "ctypes", None)

    edge._attach_windows_console()

    assert streams.stdout is stdout
    assert streams.stderr is stderr


@pytest.mark.parametrize("result", [0, 1])
def test_attach_windows_console_uses_parent(monkeypatch: pytest.MonkeyPatch, result: int) -> None:
    stderr = StringIO()
    streams = SimpleNamespace(platform="win32", stdout=None, stderr=stderr)
    attach = Mock(return_value=result)
    ctypes = SimpleNamespace(windll=SimpleNamespace(kernel32=SimpleNamespace(AttachConsole=attach)))
    console = StringIO()
    open_console = Mock(return_value=console)
    monkeypatch.setattr(edge, "sys", streams)
    monkeypatch.setitem(sys.modules, "ctypes", ctypes)
    monkeypatch.setattr(edge, "open", open_console, raising=False)

    edge._attach_windows_console()

    attach.assert_called_once_with(-1)
    if result:
        open_console.assert_called_once_with("CONOUT$", "w", buffering=1)
        assert streams.stdout is console
        assert streams.stderr is console
    else:
        open_console.assert_not_called()
        assert streams.stdout is None
        assert streams.stderr is stderr


def test_main_continues_when_console_attachment_raises(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    attach = Mock(side_effect=OSError("控制台不可用"))
    original_build_parser = edge.build_parser

    def build_parser() -> argparse.ArgumentParser:
        attach.assert_called_once_with()
        return original_build_parser()

    monkeypatch.setattr(edge, "_attach_windows_console", attach)
    monkeypatch.setattr(edge, "build_parser", build_parser)

    with pytest.raises(SystemExit) as exc:
        edge.main(["--version"])

    assert exc.value.code == 0
    assert capsys.readouterr() == (f"{edge.__version__}\n", "")


def test_headless_no_qt() -> None:
    env = os.environ.copy()
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)
    env.pop(gui.NO_GUI_ENV, None)
    code = (
        "import sys\n"
        "import coglink.edge.__main__\n"
        "from coglink.edge.gui import has_display\n"
        "sys.platform = 'linux'\n"
        "assert has_display() is False\n"
        "bad = sorted(m for m in sys.modules if m.split('.')[0] == 'PySide6')\n"
        "assert not bad, bad\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("value", "disabled"),
    [("1", True), ("true", True), ("YES", True), ("0", False), ("", False), (None, False)],
)
def test_no_gui_env_does_not_import_qt(value: str | None, disabled: bool) -> None:
    env = os.environ.copy()
    env["DISPLAY"] = ":0"
    if value is None:
        env.pop(gui.NO_GUI_ENV, None)
    else:
        env[gui.NO_GUI_ENV] = value
    code = f"""
import sys
from coglink.edge.gui import gui_disabled_by_env, has_display

assert gui_disabled_by_env() is {disabled!r}
for platform in ('win32', 'linux'):
    sys.platform = platform
    assert has_display() is {not disabled!r}
assert not any(name.split('.')[0] == 'PySide6' for name in sys.modules)
"""
    result = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("error", [ImportError, OSError])
def test_qt_available_handles_native_import_failure(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    original_import = builtins.__import__

    def import_module(name: str, *args, **kwargs):
        if name == "PySide6.QtCore":
            raise error("QtCore load failed")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_module)
    assert edge._qt_available() is False


@pytest.fixture
def config(tmp_path: Path) -> EdgeConfig:
    return EdgeConfig.model_validate(
        {
            "version": 1,
            "agent": {"name": "edge-test", "state_dir": str(tmp_path)},
            "center": {"ws_url": "ws://127.0.0.1:1/ws", "enroll_url": "http://127.0.0.1:1"},
            "logging": {"dir": str(tmp_path / "logs")},
        }
    )


@pytest.mark.parametrize("mode", ["flag", "env", "qt-import", "xcb-plugin"])
def test_run_falls_back_before_starting_worker(
    mode: str, config: EdgeConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("无界面运行不应打开窗口或启动服务线程")

    seen: list[EdgeConfig] = []

    async def run_forever(effective: EdgeConfig) -> None:
        seen.append(effective)

    monkeypatch.setattr(edge, "install_bundled_ca", lambda: None)
    monkeypatch.setattr(edge, "load_edge_config", lambda path: config)
    monkeypatch.setattr(edge, "configure_logging", lambda **kwargs: None)
    monkeypatch.setattr(edge, "run_forever", run_forever)
    monkeypatch.setattr(threading.Thread, "start", unexpected)
    monkeypatch.setattr(gui, "run_gui", unexpected)
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.delenv(gui.NO_GUI_ENV, raising=False)
    args = ["run"]
    if mode == "qt-import":
        monkeypatch.setattr(edge, "_qt_available", lambda: False)
        monkeypatch.setattr(edge, "_run_gui", unexpected)
    elif mode == "xcb-plugin":
        monkeypatch.setattr(edge, "_qt_available", lambda: True)
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setenv("QT_QPA_PLATFORM", "xcb")
        paths = []

        def plugin_loader(path: str) -> SimpleNamespace:
            paths.append(Path(path).name)
            return SimpleNamespace(load=lambda: False)

        monkeypatch.setitem(
            sys.modules,
            "PySide6.QtCore",
            SimpleNamespace(
                QCoreApplication=SimpleNamespace(libraryPaths=lambda: [config.agent.state_dir]),
                QPluginLoader=plugin_loader,
            ),
        )
        monkeypatch.delenv("QT_QPA_PLATFORM_PLUGIN_PATH", raising=False)
    else:
        monkeypatch.setattr(edge, "_qt_available", unexpected)
        if mode == "flag":
            args.append("--no-gui")
        else:
            monkeypatch.setenv(gui.NO_GUI_ENV, " YES ")

    assert edge.main(args) == 0
    assert seen == [config]
    if mode == "xcb-plugin":
        assert paths == ["libqxcb.so"]


@pytest.mark.parametrize(
    "kind", ["directory", "dangling-symlink", "empty", "broken-json", "missing-field", "bad-utf8"]
)
def test_enroll_preserves_invalid_identity(
    kind: str,
    config: EdgeConfig,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_dir = Path(config.agent.state_dir)
    path = state_dir / DEVICE_FILENAME
    if kind == "directory":
        path.mkdir()
    elif kind == "dangling-symlink":
        path.symlink_to(state_dir / "missing.json")
    else:
        path.write_bytes(
            {"empty": b"", "broken-json": b"{", "missing-field": b"{}", "bad-utf8": b"\xff"}[kind]
        )

    def contents() -> bytes | list[Path]:
        if path.is_symlink():
            return os.fsencode(os.readlink(path))
        if path.is_dir():
            return list(path.iterdir())
        return path.read_bytes()

    original_content = contents()
    original = path.lstat()

    def unexpected_http(*args: object, **kwargs: object) -> None:
        pytest.fail("已有受损身份文件时不应发出 HTTP 请求")

    monkeypatch.setattr(httpx, "Client", unexpected_http)
    assert enroll(config, token="test-enroll-value", center=None, as_json=False) != 0
    assert "先重命名为 .bak 备份，再重新 enroll" in capsys.readouterr().err
    after = path.lstat()
    assert after.st_mode == original.st_mode
    assert after.st_mtime_ns == original.st_mtime_ns
    assert contents() == original_content
    assert list(state_dir.iterdir()) == [path]
