"""P14-007：client 配置解析优先级 `--config` > `$COGLINK_CONFIG` > 包内默认。"""

from __future__ import annotations

from pathlib import Path

from coglink.client import __main__ as entry
from coglink.common.config import resolve_config_path


def test_default_then_override(monkeypatch, tmp_path: Path) -> None:
    bundled = tmp_path / "pack" / "config" / "client.yaml"
    bundled.parent.mkdir(parents=True)
    bundled.write_text("version: 1\n", encoding="utf-8")
    monkeypatch.setattr(entry, "_bundled_config", lambda: bundled)
    monkeypatch.delenv("COGLINK_CONFIG", raising=False)

    # 1) 默认：无 --config、无环境变量 → 包内 config/client.yaml
    assert entry._default_config_path() == bundled

    # 2) 环境变量覆盖包内默认
    env_path = tmp_path / "env.yaml"
    monkeypatch.setenv("COGLINK_CONFIG", str(env_path))
    assert resolve_config_path(None, entry._default_config_path) == env_path

    # 3) --config 覆盖环境变量
    explicit = tmp_path / "explicit.yaml"
    assert resolve_config_path(explicit, entry._default_config_path) == explicit
