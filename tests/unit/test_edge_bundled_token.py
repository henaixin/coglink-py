"""R5-04：构建期内置 `edge_token` 的读取端（`12` §9.6）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from coglink.edge.bundled import EDGE_TOKEN_FILENAME, consume_bundled_token


def test_consume_reads_then_deletes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("COGLINK_RESOURCE_ROOT", str(tmp_path))
    path = tmp_path / EDGE_TOKEN_FILENAME
    path.write_text("  edge-token-from-build\n", encoding="utf-8")

    assert consume_bundled_token() == "edge-token-from-build"
    assert not path.exists()


def test_missing_token_returns_none(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("COGLINK_RESOURCE_ROOT", str(tmp_path))
    assert consume_bundled_token() is None
    assert not (tmp_path / EDGE_TOKEN_FILENAME).exists()
