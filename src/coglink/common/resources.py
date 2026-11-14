"""运行时资源定位（P5-PKG-01）。

迁移脚本在仓库里是根目录 `migrations/`，但装成 wheel 后在包内，PyInstaller onefile
打包后在 `sys._MEIPASS` 下。启动路径不能再假定「源码树的 `parents[3]`」这一种形态，
否则装完首次启动就会报「迁移目录不存在」。

优先级（高 → 低），四态都有单测覆盖（`tests/unit/test_resources.py`）：

1. `COGLINK_RESOURCE_ROOT`：显式覆盖，测试与自解压大包都靠它；
2. `sys._MEIPASS`：PyInstaller onefile 的解包目录；
3. `importlib.resources.files("coglink")` 下存在 `migrations/`：wheel 安装形态；
4. 仓库布局 `Path(__file__).resolve().parents[3]`：仅用于开发环境。

返回的是**资源根**，调用方自行拼 `migrations/<db>`。这样一份判定同时服务 center 的
三个库与 client 的两个本地库，不需要各自再猜一次路径。
"""

from __future__ import annotations

import importlib.resources
import os
import sys
from pathlib import Path
from typing import Final

__all__ = ["RESOURCE_ROOT_ENV", "resource_root"]

#: 显式覆盖资源根的环境变量（测试、安装器与自解压大包使用）。
RESOURCE_ROOT_ENV: Final = "COGLINK_RESOURCE_ROOT"


def resource_root() -> Path:
    """按模块文档里的四级优先级返回资源根目录。"""
    override = os.environ.get(RESOURCE_ROOT_ENV)
    if override:
        return Path(override).expanduser()

    meipass = getattr(sys, "_MEIPASS", None)
    if isinstance(meipass, str) and meipass:
        return Path(meipass)

    package = importlib.resources.files("coglink")
    if (package / "migrations").is_dir():
        return Path(str(package))

    return Path(__file__).resolve().parents[3]
