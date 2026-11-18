"""P14-004（C-2）：client/edge 配置出现 `tokens` 段必须校验失败，不能被静默忽略。"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coglink.common.config import ConfigError, load_client_layers, load_edge_layers

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("example", "loader"),
    [
        (ROOT / "ops" / "examples" / "client.yaml", load_client_layers),
        (ROOT / "ops" / "packaging" / "edge.example.yaml", load_edge_layers),
    ],
)
def test_tokens_section_rejected(example: Path, loader, tmp_path: Path) -> None:
    raw = yaml.safe_load(example.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    raw["tokens"] = {"client_token": "client-" + "a" * 32}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    with pytest.raises(ConfigError) as excinfo:
        loader(path)
    fields = [field for field, _ in excinfo.value.errors]
    assert any(field == "tokens" for field in fields), fields
