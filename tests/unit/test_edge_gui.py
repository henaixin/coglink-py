"""Qt 启动和定时刷新共用停止原因。"""

from __future__ import annotations

import os
from dataclasses import replace

import pytest

from coglink.edge import gui

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QLabel, QMainWindow
except ImportError as exc:
    pytest.skip(f"PySide6 unavailable: {exc}", allow_module_level=True)

pytestmark = pytest.mark.gui


@pytest.mark.parametrize(
    ("device_code", "reason"),
    [
        ("", "未找到设备身份：请一并拷贝 state/ 目录，或用新令牌显式登记"),
        ("ABCD-EFGH-JKLM", "本设备已被注销，请向管理员索取新令牌"),
    ],
)
def test_stopped_reason_at_startup_and_after_refresh(
    device_code: str, reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = gui._ensure_app()
    stopped = gui.GuiState(device_code, "", "", False, "", reason, stopped=True)
    initial_window = gui.build_window(stopped)
    assert initial_window.findChild(QLabel, "statusTitle").text() == "设备连接已停止"
    assert initial_window.findChild(QLabel, "statusDetail").text() == reason
    initial_window.close()

    starting = replace(stopped, last_error="", stopped=False)
    build_window = gui.build_window
    observed: list[tuple[str, str]] = []

    def capture_window(state: gui.GuiState) -> QMainWindow:
        window = build_window(state)

        def refresh_and_capture() -> None:
            timer = window.findChild(QTimer)
            timer.timeout.emit()
            observed.append(
                (
                    window.findChild(QLabel, "statusTitle").text(),
                    window.findChild(QLabel, "statusDetail").text(),
                )
            )
            window.close()
            app.quit()

        QTimer.singleShot(0, refresh_and_capture)
        return window

    monkeypatch.setattr(gui, "build_window", capture_window)
    assert gui.run_gui(starting, provider=lambda: stopped) == 0
    assert observed == [("设备连接已停止", reason)]
