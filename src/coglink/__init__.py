"""CogLink：本地 MCP 控制端、center 服务与 edge 执行器。"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

try:
    __version__ = version("coglink")
except PackageNotFoundError:
    # Source-only execution uses the same version as the shared distribution.
    import tomllib

    with (Path(__file__).resolve().parents[2] / "pyproject.toml").open("rb") as project:
        __version__ = tomllib.load(project)["project"]["version"]

__all__ = ["__version__"]
