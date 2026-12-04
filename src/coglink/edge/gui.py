"""edge 首启向导与设备信息页（`R14-P14` §1 E-3）。

Qt 只在真正要开窗口时才导入：无头环境只会调用 `has_display()`，因此 CLI 启动路径
不产生任何 PySide6 副作用。窗口只做展示，不回传、不落盘设备凭据。
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from PySide6.QtWidgets import (
        QApplication,
        QFrame,
        QMainWindow,
        QPushButton,
        QVBoxLayout,
        QWidget,
    )

__all__ = ["GuiState", "build_window", "has_display", "mask_center_url", "run_gui"]

NO_GUI_ENV: Final = "COGLINK_EDGE_NO_GUI"

_LIGHT: Final[dict[str, str]] = {
    "bg": "#f6f8fa",
    "card": "#ffffff",
    "text": "#1f2328",
    "muted": "#656d76",
    "border": "#d0d7de",
    "primary": "#0969da",
    "primary_hover": "#0550ae",
}
_DARK: Final[dict[str, str]] = {
    "bg": "#0d1117",
    "card": "#161b22",
    "text": "#e6edf3",
    "muted": "#8b949e",
    "border": "#30363d",
    "primary": "#2f81f7",
    "primary_hover": "#1f6feb",
}
_STATUS: Final[dict[str, str]] = {
    "online": "#2ea043",
    "offline": "#8b949e",
    "error": "#d1242f",
}


@dataclass(slots=True)
class GuiState:
    """窗口要展示的设备信息；不含 `device_id`，页面也不回传任何数据。"""

    device_code: str
    device_secret: str
    center_url: str
    online: bool
    enrolled_at: str
    #: 最近一次连接/注册失败的原因（来自 `runtime.json`）。窗口直接显示，
    #: 否则用户只能看到“正在重连”，没有任何可排查的信息。
    last_error: str = ""


def gui_disabled_by_env() -> bool:
    return os.environ.get(NO_GUI_ENV, "").strip().lower() in {"1", "true", "yes"}


def has_display() -> bool:
    """允许窗口时，Linux 检查显示变量，Windows/macOS 默认有显示环境。"""
    if gui_disabled_by_env():
        return False
    if sys.platform.startswith("win") or sys.platform == "darwin":
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def xcb_available() -> bool:
    """在 Qt 创建 QApplication 前检查 Linux X11 平台插件的本机依赖。"""
    if not sys.platform.startswith("linux"):
        return True
    platform = os.environ.get("QT_QPA_PLATFORM", "").partition(":")[0]
    if not platform and os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        platform = "xcb"
    if platform != "xcb":
        return True

    from PySide6.QtCore import QCoreApplication, QPluginLoader

    folders = [Path(path) / "platforms" for path in QCoreApplication.libraryPaths()]
    if extra := os.environ.get("QT_QPA_PLATFORM_PLUGIN_PATH"):
        folders.extend(Path(path) for path in extra.split(os.pathsep) if path)
    return any(QPluginLoader(str(folder / "libqxcb.so")).load() for folder in folders)


def mask_center_url(url: str) -> str:
    """中心地址只显示掩码：IP 中两段变 `***`，域名中间部分变 `***`，端口保留。"""
    text = url.strip()
    if not text:
        return ""
    prefix = ""
    rest = text
    if "://" in text:
        scheme, _, remainder = text.partition("://")
        prefix = f"{scheme}://"
        rest = remainder
    hostport, sep, tail = rest.partition("/")
    suffix = f"/{tail}" if sep else ""
    host, port = _split_port(hostport)
    masked = _mask_host(host)
    if port:
        masked = f"{masked}:{port}"
    return f"{prefix}{masked}{suffix}"


def _split_port(hostport: str) -> tuple[str, str]:
    if hostport.count(":") == 1:
        host, port = hostport.rsplit(":", 1)
        if port.isdigit():
            return host, port
    return hostport, ""


def _mask_host(host: str) -> str:
    labels = host.split(".")
    if len(labels) == 4 and all(part.isdigit() for part in labels):
        return f"{labels[0]}.***.***.{labels[3]}"
    if len(labels) >= 2:
        head = labels[0]
        keep = head[:2] if len(head) > 2 else head[:1]
        return f"{keep}***." + ".".join(labels[1:])
    return f"{host[:2]}***" if host else "***"


def _stylesheet(dark: bool) -> str:
    color = _DARK if dark else _LIGHT
    return f"""
    QMainWindow, QWidget#root {{ background: {color["bg"]}; }}
    QLabel {{ color: {color["text"]}; font-size: 13px; }}
    QFrame#cardDevice, QFrame#cardStatus {{
        background: {color["card"]};
        border: 1px solid {color["border"]};
        border-radius: 8px;
    }}
    QLabel#appTitle {{ font-size: 20px; font-weight: 600; }}
    QLabel#sectionTitle {{ font-size: 14px; font-weight: 600; }}
    QLabel#fieldLabel {{ color: {color["muted"]}; }}
    QLabel#centerAddress {{
        color: {color["muted"]};
        font-family: "DejaVu Sans Mono", "Consolas", monospace;
    }}
    QLabel#deviceCodeValue, QLabel#devicePasswordValue {{
        font-family: "JetBrains Mono", "DejaVu Sans Mono", "Consolas", monospace;
        font-size: 20px;
        font-weight: 600;
        color: {color["text"]};
    }}
    QLabel#statusDot[state="online"] {{ color: #2ea043; }}
    QLabel#statusDot[state="offline"] {{ color: #8b949e; }}
    QLabel#statusDot[state="error"] {{ color: #d1242f; }}
    QLabel#hintText {{ color: {color["muted"]}; }}
    QPushButton {{
        background: {color["primary"]};
        color: #ffffff;
        border: none;
        border-radius: 6px;
        padding: 4px 12px;
        font-size: 12px;
    }}
    QPushButton:hover {{ background: {color["primary_hover"]}; }}
    QPushButton:focus {{ border: 2px solid {color["text"]}; }}
    QProgressBar {{
        border: 1px solid {color["border"]};
        border-radius: 4px;
        max-height: 6px;
        background: {color["bg"]};
    }}
    QProgressBar::chunk {{ background: {color["primary"]}; border-radius: 3px; }}
    """


def _is_dark() -> bool:
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if not isinstance(app, QApplication):
        return False
    from PySide6.QtGui import QPalette

    palette = app.palette()
    return palette.color(QPalette.ColorRole.Window).lightness() < 128


def _ensure_app() -> QApplication:
    from PySide6.QtWidgets import QApplication

    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        return existing
    return QApplication([])


def _attach_copy(button: QPushButton, value: str) -> None:
    from PySide6.QtCore import QTimer
    from PySide6.QtGui import QGuiApplication

    def on_click() -> None:
        QGuiApplication.clipboard().setText(value)
        button.setText("已复制")
        QTimer.singleShot(2000, lambda: button.setText("复制"))

    button.clicked.connect(on_click)


def _info_row(caption_text: str, value: str, value_name: str, copy_name: str) -> QWidget:
    from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

    row = QWidget()
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(8)
    caption = QLabel(caption_text)
    caption.setObjectName("fieldLabel")
    caption.setFixedWidth(72)
    layout.addWidget(caption)
    value_label = QLabel(value)
    value_label.setObjectName(value_name)
    layout.addWidget(value_label, 1)
    button = QPushButton("复制")
    button.setObjectName(copy_name)
    _attach_copy(button, value)
    layout.addWidget(button)
    return row


def _card(title: str, object_name: str) -> tuple[QFrame, QVBoxLayout]:
    from PySide6.QtWidgets import QFrame, QLabel, QVBoxLayout

    card = QFrame()
    card.setObjectName(object_name)
    layout = QVBoxLayout(card)
    layout.setContentsMargins(16, 12, 16, 12)
    layout.setSpacing(8)
    heading = QLabel(title)
    heading.setObjectName("sectionTitle")
    layout.addWidget(heading)
    return card, layout


def build_window(state: GuiState) -> QMainWindow:
    """构造设备信息窗口；测试用 `QT_QPA_PLATFORM=offscreen` 直接检查内容。"""
    from PySide6.QtWidgets import (
        QHBoxLayout,
        QLabel,
        QMainWindow,
        QProgressBar,
        QVBoxLayout,
        QWidget,
    )

    window = QMainWindow()
    window.setWindowTitle("CogLink 被控端")
    window.resize(480, 360)
    window.setMinimumSize(420, 300)
    window.setStyleSheet(_stylesheet(_is_dark()))

    root = QWidget()
    root.setObjectName("root")
    outer = QVBoxLayout(root)
    outer.setContentsMargins(16, 16, 16, 16)
    outer.setSpacing(12)

    title_row = QHBoxLayout()
    title_row.setSpacing(8)
    title = QLabel("CogLink 被控端")
    title.setObjectName("appTitle")
    title_row.addWidget(title)
    title_row.addStretch(1)
    status_key = "online" if state.online else ("offline" if state.device_code else "error")
    dot = QLabel("●")
    dot.setObjectName("statusDot")
    dot.setProperty("state", status_key)
    dot.setStyleSheet(f"color: {_STATUS[status_key]}; font-size: 18px;")
    title_row.addWidget(dot)
    outer.addLayout(title_row)

    device_card, device_layout = _card("设备信息", "cardDevice")
    if state.device_code:
        device_layout.addWidget(
            _info_row("设备码", state.device_code, "deviceCodeValue", "copyDeviceCode")
        )
        device_layout.addWidget(
            _info_row("连接密码", state.device_secret, "devicePasswordValue", "copyPassword")
        )
        center = QLabel(f"控制中心  {mask_center_url(state.center_url)}")
        center.setObjectName("centerAddress")
        device_layout.addWidget(center)
    else:
        progress = QProgressBar()
        progress.setObjectName("enrollProgress")
        progress.setRange(0, 0)
        device_layout.addWidget(progress)
        hint = QLabel(
            "正在自动注册；完成后这里会显示设备码与连接密码。"
            if not state.last_error
            else f"注册未完成：{state.last_error}\n请检查控制中心地址与证书，日志见 edge.log。"
        )
        hint.setObjectName("hintText")
        hint.setWordWrap(True)
        device_layout.addWidget(hint)
    outer.addWidget(device_card)

    status_card, status_layout = _card("运行状态", "cardStatus")
    if state.online:
        status_text = "已连接，等待控制中心指令"
        detail = "设备在线；关闭本窗口将断开连接。"
    elif state.device_code:
        status_text = "当前离线：正在自动重连"
        if state.last_error:
            detail = (
                f"最近一次连接失败：{state.last_error}\n"
                "请检查控制中心地址与证书；恢复后会自动回到在线。"
            )
        else:
            detail = "请检查网络连接与控制中心地址；恢复后会自动回到在线。"
    else:
        status_text = "等待首次注册"
        detail = "完成注册后，这里会显示在线状态与设备信息。"
    # R15：状态必须是活的。此前窗口只在启动时拍一次快照，连上以后仍显示「当前离线」。
    # 注意只能建一次标签：早先这里还额外加过一对，导致界面上每个状态显示两遍。
    status_title = QLabel(status_text)
    status_title.setObjectName("statusTitle")
    status_detail = QLabel(detail)
    status_detail.setObjectName("statusDetail")
    status_detail.setWordWrap(True)
    status_layout.addWidget(status_title)
    status_layout.addWidget(status_detail)
    from PySide6.QtWidgets import QPushButton

    quit_button = QPushButton("断开连接并退出")
    quit_button.setObjectName("quitButton")
    status_layout.addWidget(quit_button)
    outer.addWidget(status_card)
    outer.addStretch(1)

    window.setCentralWidget(root)
    return window


def run_gui(state: GuiState, provider: Callable[[], GuiState] | None = None) -> int:
    """构造窗口并进入事件循环；**关窗即退出**（普通桌面软件直觉，R15 现场确认）。

    `provider` 给出时每 2 秒重读一次运行状态并刷新界面——否则窗口永远停在启动那一刻的
    快照上，连上中心也显示「当前离线」（R15 现场反馈）。
    """
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QLabel

    app = _ensure_app()
    app.setQuitOnLastWindowClosed(True)
    window = build_window(state)
    window.show()

    from PySide6.QtWidgets import QPushButton

    # 关窗即退出：用 `lastWindowClosed` 信号，比给实例赋 closeEvent 可靠
    # （PySide6 不会用 Python 属性覆盖 C++ 虚函数，之前那版实际没生效）。
    app.lastWindowClosed.connect(app.quit)

    quit_button = window.findChild(QPushButton, "quitButton")
    if quit_button is not None:
        # 关窗即退出（R15 现场确认）；按钮作为显式退出入口保留。
        quit_button.clicked.connect(app.quit)

    if provider is not None:
        title = window.findChild(QLabel, "statusTitle")
        detail = window.findChild(QLabel, "statusDetail")

        def _refresh() -> None:
            latest = provider()
            if latest.online:
                text = "已连接，等待控制中心指令"
                note = "设备在线；关闭本窗口将断开连接。"
            elif latest.device_code:
                text = "当前离线：正在自动重连"
                note = "请检查网络连接与控制中心地址；恢复后会自动回到在线。"
            else:
                text = "尚未注册"
                note = "正在尝试自动注册，请稍候。"
            if title is not None:
                title.setText(text)
            if detail is not None:
                detail.setText(note)

        timer = QTimer(window)
        timer.timeout.connect(_refresh)
        timer.start(2000)

    return int(app.exec())
