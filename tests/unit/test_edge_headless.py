"""edge 无界面启动和受损身份文件的回归测试。"""

from __future__ import annotations

import asyncio
import builtins
import json
import logging
import os
import subprocess
import sys
import threading
from contextlib import asynccontextmanager
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from coglink.common.config import EdgeConfig
from coglink.common.log import JsonFormatter
from coglink.edge import __main__ as edge
from coglink.edge import gui
from coglink.edge.commands import enroll
from coglink.edge.state import DEVICE_FILENAME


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


@pytest.mark.parametrize("console", [True, False], ids=["console", "window"])
def test_startup_dispatches_by_stdout(
    console: bool, config: EdgeConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(edge, "install_bundled_ca", lambda: None)
    monkeypatch.setattr(edge, "_embedded_config_bytes", lambda: b"")
    monkeypatch.setattr(edge, "load_embedded_edge_config", lambda payload, executable: config)
    monkeypatch.setattr(edge, "configure_logging", lambda **kwargs: None)
    monkeypatch.setattr(gui, "has_display", lambda: True)
    monkeypatch.setattr(edge, "_qt_available", lambda: True)
    monkeypatch.setattr(edge, "_run_gui", lambda config: calls.append("gui") or 0)
    monkeypatch.setattr(edge, "_run_headless", lambda config: calls.append("headless") or 0)
    monkeypatch.setattr(sys, "stdout", StringIO() if console else None)
    argv = ["coglink-edge-console.exe", "run"] if console else ["coglink-edge.exe"]
    monkeypatch.setattr(sys, "argv", argv)

    assert edge.main() == 0
    assert calls == (["headless"] if console else ["gui"])


@pytest.mark.parametrize("mode", ["flag", "env", "qt-import", "xcb-plugin"])
def test_run_falls_back_before_starting_worker(
    mode: str,
    config: EdgeConfig,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("无界面运行不应打开窗口或启动服务线程")

    steps: list[str] = []

    def read_device(state_dir: Path) -> SimpleNamespace:
        assert state_dir == Path(config.agent.state_dir)
        return SimpleNamespace(device_code="TEST-EDGE-CODE", center_url=None, local_password=None)

    async def serve_once(effective: EdgeConfig, **_kwargs: object) -> None:
        assert effective == config
        steps.append("serve")
        raise KeyboardInterrupt

    monkeypatch.setattr(edge, "install_bundled_ca", lambda: None)
    monkeypatch.setattr(edge, "load_edge_config", lambda path: config)
    monkeypatch.setattr(edge, "configure_logging", lambda **kwargs: None)
    monkeypatch.setattr(edge, "read_device", read_device)
    monkeypatch.setattr(edge, "serve_once", serve_once)
    monkeypatch.setattr(threading.Thread, "start", unexpected)
    monkeypatch.setattr(gui, "run_gui", unexpected)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.delenv(gui.NO_GUI_ENV, raising=False)
    args = ["run", "--config", "edge.yaml"]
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
    assert steps == ["serve"]
    lines = capsys.readouterr().err.splitlines()
    assert (
        f"[edge] 设备码：TEST-EDGE-CODE  中心地址：http://127.***.***.1:1  "
        f"日志目录：{config.logging.dir}"
    ) in lines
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


@pytest.mark.asyncio
async def test_runtime_masks_center_in_banner_and_log_file(
    config: EdgeConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = config.model_copy(
        update={"center": config.center.model_copy(update={"reconnect_min_ms": 1})}
    )
    base = "http://127.0.0.1"
    device_path = Path(config.agent.state_dir) / DEVICE_FILENAME
    device_path.write_text(
        json.dumps(
            {
                "device_id": "device-id",
                "device_code": "7K2M-ABCD-EFGH",
                "device_secret": "fixture-secret",
                "center_url": base,
            }
        ),
        encoding="utf-8",
    )
    device_path.chmod(0o600)

    @asynccontextmanager
    async def connect(url: str, **kwargs: object):
        assert url == config.center.ws_url
        yield object()

    async def register(self: edge.EdgeWs, **kwargs: object) -> None:
        assert kwargs["entity_id"] == "device-id"

    attempts = 0

    async def run_until(*args: object) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError(f'cannot reach "{base}:80/?session=demo,private-part#hidden;value"')
        if attempts == 2:
            raise RuntimeError(f"unexpected response from {base}")
        raise asyncio.CancelledError

    monkeypatch.setattr(edge.websockets, "connect", connect)
    monkeypatch.setattr(edge.EdgeWs, "register", register)
    monkeypatch.setattr(edge, "_run_until", run_until)
    logger = logging.getLogger(edge.__name__)
    caplog.set_level(logging.INFO, logger=logger.name)
    log_path = tmp_path / "edge.log"
    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    try:
        with pytest.raises(asyncio.CancelledError):
            await edge.run_forever(config)
    finally:
        logger.removeHandler(handler)
        handler.close()

    console = capsys.readouterr().err
    log = log_path.read_text(encoding="utf-8")
    assert "中心地址：http://127.***.***.1  日志目录：" in console
    assert "127.0.0.1" not in console + log
    assert all(value not in console + log for value in ("session=demo", "private-part", "hidden"))
    records = [json.loads(line) for line in log.splitlines()]
    assert records[0]["ws_url"] == "ws://127.***.***.1:1/ws"
    assert records[1]["detail"] == 'cannot reach "http://127.***.***.1:80/"'
    assert "RuntimeError: unexpected response from http://127.***.***.1" in records[3]["error"]
