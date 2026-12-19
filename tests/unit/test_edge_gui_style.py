"""P14-014 / P14-015 / P14-015b / P14-025：edge 设备信息页的视觉与内容。"""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from tests.unit.test_redact_center_url import CENTER_URL_CASES  # noqa: E402

from coglink.common.redact import mask_center_url as shared_mask_center_url  # noqa: E402
from coglink.edge.commands import _print_enrolled  # noqa: E402

try:
    pytest.importorskip("PySide6")

    from PySide6.QtWidgets import QApplication, QPushButton, QWidget  # noqa: E402

    from coglink.edge.gui import GuiState, build_window, mask_center_url  # noqa: E402
except ImportError as exc:
    pytest.skip(f"PySide6/libGL unavailable: {exc}", allow_module_level=True)

pytestmark = pytest.mark.gui

STATE = GuiState(
    device_code="7K2M-ABCD-EFGH",
    device_secret="482913",
    center_url="172.19.11.152:8081",
    online=True,
    enrolled_at="2026-11-18T10:00:00Z",
)


@pytest.fixture(scope="module")
def app() -> QApplication:
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        return existing
    return QApplication([])


def _all_text(window: QWidget) -> str:
    chunks: list[str] = []
    for widget in window.findChildren(QWidget):
        text = getattr(widget, "text", None)
        if callable(text):
            try:
                value = text()
            except TypeError:
                continue
            if isinstance(value, str):
                chunks.append(value)
    return "\n".join(chunks)


def test_styled_and_feedback(app: QApplication) -> None:
    window = build_window(STATE)
    stylesheet = window.styleSheet()
    assert stylesheet.strip()
    for token in ("cardDevice", "cardStatus", "#2ea043", "#8b949e", "#d1242f"):
        assert token in stylesheet, token

    button = window.findChild(QPushButton, "copyDeviceCode")
    assert button is not None
    button.click()
    assert button.text() == "已复制"
    assert QApplication.clipboard().text() == STATE.device_code


def test_gui_shows_code_and_password(app: QApplication) -> None:
    window = build_window(STATE)
    text = _all_text(window)
    assert STATE.device_code in text
    assert STATE.device_secret in text
    assert "device_id" not in text


def test_center_address_masked(app: QApplication) -> None:
    assert mask_center_url("172.19.11.152:8081") == "172.***.***.152:8081"
    assert mask_center_url("coglink.example.com") == "co***.example.com"
    assert mask_center_url("http://172.19.11.152:8081/api") == "http://172.***.***.152:8081/api"

    window = build_window(STATE)
    text = _all_text(window)
    assert "172.***.***.152:8081" in text
    assert "172.19.11.152" not in text


@pytest.mark.parametrize(("url", "masked"), CENTER_URL_CASES)
def test_qt_and_terminal_show_the_same_address(
    app: QApplication, capsys: pytest.CaptureFixture[str], url: str, masked: str
) -> None:
    assert mask_center_url is shared_mask_center_url
    window = build_window(replace(STATE, center_url=url))
    assert _print_enrolled(Path("device.json"), STATE.device_code, None, url, False, False) == 0
    assert f"center: {masked}" in capsys.readouterr().out.splitlines()
    text = _all_text(window)
    assert f"控制中心  {masked}" in text.splitlines()
    if url.strip() and url != masked:
        assert url not in text
