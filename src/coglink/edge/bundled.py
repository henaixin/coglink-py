"""构建期内嵌的 Edge 配置，由 PyInstaller 运行时钩子注入。"""

from __future__ import annotations

from typing import Final

EDGE_CONFIG_HOOK: Final = "edge_embedded"
# Assigned by the PyInstaller runtime hook before the entry point runs.
EMBEDDED_CONFIG: tuple[str, str, str, str, str] | None = None
