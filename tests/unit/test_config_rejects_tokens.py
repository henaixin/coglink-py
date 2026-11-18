"""P14-004（C-2）：client 配置出现 `tokens` 段必须校验失败。

R14 E-2 后 edge 例外：`tokens.edge_token` 是构建期内嵌令牌的唯一落点，
因此 edge 允许该段，但仍只接受定义过的键。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coglink.common.config import ConfigError, load_client_layers, load_edge_layers

ROOT = Path(__file__).resolve().parents[2]


def test_client_tokens_section_rejected(tmp_path: Path) -> None:
    example = ROOT / "ops" / "examples" / "client.yaml"
    raw = yaml.safe_load(example.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    raw["tokens"] = {"client_token": "client-" + "a" * 32}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    with pytest.raises(ConfigError) as excinfo:
        load_client_layers(path)
    fields = [field for field, _ in excinfo.value.errors]
    assert any(field == "tokens" for field in fields), fields


def test_edge_token_from_config_is_accepted(tmp_path: Path) -> None:
    example = ROOT / "ops" / "packaging" / "edge.example.yaml"
    raw = yaml.safe_load(example.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    raw["tokens"] = {"edge_token": "edge_enroll-" + "a" * 32}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    loaded = load_edge_layers(path)
    assert loaded.config.tokens is not None
    assert loaded.config.tokens.edge_token.get_secret_value().startswith("edge_enroll-")


def test_edge_token_format_is_validated(tmp_path: Path) -> None:
    example = ROOT / "ops" / "packaging" / "edge.example.yaml"
    raw = yaml.safe_load(example.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    raw["tokens"] = {"edge_token": "edge_enroll-not-hex"}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    with pytest.raises(ConfigError) as excinfo:
        load_edge_layers(path)
    fields = [field for field, _ in excinfo.value.errors]
    assert "tokens.edge_token" in fields, fields
