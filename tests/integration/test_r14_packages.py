"""P14-006：client 包内的 `config/client.yaml` 与构建源逐字节一致。"""

from __future__ import annotations

import stat
from pathlib import Path

import pytest
from tools import assemble as assemble_mod

FAKE_BINARY = '#!/bin/sh\nif [ "$1" = "--version" ]; then echo 1.0.0; exit 0; fi\nexit 0\n'
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def fake_binary(tmp_path: Path) -> Path:
    path = tmp_path / "fake-coglink"
    path.write_text(FAKE_BINARY, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_client_config_shipped_verbatim(fake_binary: Path, tmp_path: Path) -> None:
    package = assemble_mod.assemble_pack(
        "client", binary=fake_binary, output_root=tmp_path / "packs"
    )
    shipped = package / "config" / "client.yaml"
    source = ROOT / "ops" / "packaging" / "client.yaml"
    assert shipped.is_file(), "client 包缺 config/client.yaml"
    assert shipped.read_bytes() == source.read_bytes(), "包内配置与构建源不是逐字节一致"
    # 样例仍需保留，供旧部署对照/迁移
    assert (package / "config" / "client.yaml").is_file()
    assert not (package / "config" / "client.example.yaml").exists()


def test_no_config_in_package(tmp_path: Path) -> None:
    """P14-020：edge 包内不存在 config/edge.yaml（配置已内嵌进二进制）。"""
    from tools import assemble as assemble_mod

    binary = tmp_path / "fake-coglink-edge"
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    binary.chmod(0o755)
    pack = assemble_mod.assemble_pack("edge", binary=binary, output_root=tmp_path / "packs")

    assert not (pack / "config" / "edge.yaml").exists()
    assert not any(path.name == "edge.yaml" for path in pack.rglob("*") if path.is_file())
