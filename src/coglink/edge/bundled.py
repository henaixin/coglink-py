"""构建期内置 `edge_token` 的读取端（`12` §9.6 / R5-P5 §1 P5-PKG-03）。

构建脚本把令牌写进一个临时文件，用 PyInstaller `--add-data` 打进二进制；运行时
只从资源根读取一次，读完立即删除，不落任何交付文本文件。
"""

from __future__ import annotations

from typing import Final

from coglink.common.resources import resource_root

__all__ = ["EDGE_TOKEN_FILENAME", "consume_bundled_token"]

#: PyInstaller `--add-data` 的目标文件名；构建脚本与运行期共用同一个常量。
EDGE_TOKEN_FILENAME = "edge_token.txt"

EDGE_CONFIG_HOOK: Final = "edge_embedded"
# Assigned by the PyInstaller runtime hook before the entry point runs.
EMBEDDED_CONFIG: tuple[str, str, str, str, str] | None = None


def consume_bundled_token() -> str | None:
    """读取并删除构建期内置令牌；不存在或不可读时返回 `None`。"""
    path = resource_root() / EDGE_TOKEN_FILENAME
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    path.unlink(missing_ok=True)
    return token or None
