"""P14-001~003 / P14-005：`coglink-center init-config` 生成的 center.yaml。"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from coglink.center.__main__ import main
from coglink.common.config import ConfigError, load_center_config

#: 缩进后的 `key:`（含段名）——注释行以 `#` 开头，不会命中。
_KEY_LINE = re.compile(r"^(\s*)([a-z_][a-z0-9_]*):(?:\s|$)")
_TOKEN = re.compile(r"^edge_enroll-[0-9a-f]{32}$")


def _generate(path: Path, url: str = "https://center.example.com") -> int:
    return main(["init-config", "--out", str(path), "--public-url", url])


def test_generated_config_loads(tmp_path: Path) -> None:
    path = tmp_path / "center.yaml"
    assert _generate(path) == 0

    config = load_center_config(path)
    assert config.server.public_url == "https://center.example.com"
    assert config.server.port == 8080
    assert config.storage.admin_db.endswith("admin.db")
    assert config.tokens is not None
    assert _TOKEN.match(config.tokens.edge_enroll)


def test_refuses_overwrite(tmp_path: Path) -> None:
    path = tmp_path / "center.yaml"
    assert _generate(path, "https://first.example.com") == 0
    original = path.read_text(encoding="utf-8")

    assert _generate(path, "https://second.example.com") == 2
    assert path.read_text(encoding="utf-8") == original

    assert (
        main(
            [
                "init-config",
                "--out",
                str(path),
                "--public-url",
                "https://second.example.com",
                "--force",
            ]
        )
        == 0
    )
    assert load_center_config(path).server.public_url == "https://second.example.com"


def test_every_key_commented(tmp_path: Path) -> None:
    path = tmp_path / "center.yaml"
    assert _generate(path) == 0

    lines = path.read_text(encoding="utf-8").splitlines()
    checked = 0
    for index, line in enumerate(lines):
        if not _KEY_LINE.match(line):
            continue
        checked += 1
        previous = lines[index - 1] if index else ""
        assert previous.lstrip().startswith("#"), f"第 {index + 1} 行缺少注释：{line!r}"
    # 八个段 + 各段键；至少 40 个键位，防止模板只剩一个空壳。
    assert checked >= 40


def test_token_format(tmp_path: Path) -> None:
    path = tmp_path / "center.yaml"
    assert _generate(path) == 0
    text = path.read_text(encoding="utf-8")
    token = re.search(r"edge_enroll-[0-9a-f]{32}", text)
    assert token is not None

    broken = tmp_path / "broken.yaml"
    broken.write_text(text.replace(token.group(0), "edge_enroll-not-hex"), encoding="utf-8")
    with pytest.raises(ConfigError) as excinfo:
        load_center_config(broken)
    assert excinfo.value.field == "tokens.edge_enroll"

    # 只有 center 有 `tokens` 段；未知子键（例如管理页令牌）必须被 extra=forbid 拒绝。
    unknown = tmp_path / "unknown.yaml"
    unknown.write_text(
        text.replace("  edge_enroll:", "  admin_ui: x\n  edge_enroll:"), encoding="utf-8"
    )
    with pytest.raises(ConfigError) as unknown_excinfo:
        load_center_config(unknown)
    assert unknown_excinfo.value.field == "tokens.admin_ui"
