"""P5-PKG-01：资源定位四态的优先级。

优先级（高 → 低）：`COGLINK_RESOURCE_ROOT` → `sys._MEIPASS` → 包内 `coglink/migrations`
→ 仓库布局。每个分支单独造环境，避免依赖本机真实安装形态。
"""

from __future__ import annotations

import importlib.resources
import sys
from pathlib import Path

import pytest

from coglink.common import resources
from coglink.common.db import default_migrations_dir


def _clear_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(resources.RESOURCE_ROOT_ENV, raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)


def test_env_override_wins_over_everything(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """环境变量是第一优先级：即使 `_MEIPASS` 也在，仍以它为准。"""
    _clear_overrides(monkeypatch)
    override = tmp_path / "override"
    monkeypatch.setenv(resources.RESOURCE_ROOT_ENV, str(override))
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "meipass"), raising=False)

    assert resources.resource_root() == override


def test_meipass_used_when_no_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """PyInstaller onefile 的解包目录是第二优先级。"""
    _clear_overrides(monkeypatch)
    bundle = tmp_path / "onefile"
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)

    assert resources.resource_root() == bundle


def test_package_data_used_when_migrations_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """wheel 装好后，`coglink/migrations` 是包内资源；此时用包所在目录。"""
    _clear_overrides(monkeypatch)
    package = tmp_path / "site-packages" / "coglink"
    (package / "migrations" / "center_admin").mkdir(parents=True)
    monkeypatch.setattr(importlib.resources, "files", lambda anchor: package)

    assert resources.resource_root() == package


def test_repo_layout_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """包内没有 `migrations` 时回退到仓库根（`parents[3]`），供开发环境使用。"""
    _clear_overrides(monkeypatch)
    package = tmp_path / "src" / "coglink"
    package.mkdir(parents=True)
    monkeypatch.setattr(importlib.resources, "files", lambda anchor: package)

    expected = Path(resources.__file__).resolve().parents[3]
    assert resources.resource_root() == expected


def test_default_migrations_dir_follows_resource_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """迁移目录统一由资源根拼出来，不再各自写 `parents[3]`。"""
    _clear_overrides(monkeypatch)
    override = tmp_path / "root"
    monkeypatch.setenv(resources.RESOURCE_ROOT_ENV, str(override))

    assert default_migrations_dir("center_forward") == override / "migrations" / "center_forward"
