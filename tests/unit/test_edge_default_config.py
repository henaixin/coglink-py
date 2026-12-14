"""源码入口在没有内嵌配置时需要显式提供路径。"""

from __future__ import annotations

from pathlib import Path

from coglink.edge import __main__ as edge_main
from coglink.edge import bundled


def test_source_without_explicit_config_fails_fast(tmp_path: Path, monkeypatch, capsys) -> None:
    config = tmp_path / "edge.yaml"
    config.write_text("tokens: [", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("COGLINK_EDGE_CONFIG", raising=False)
    monkeypatch.setenv("COGLINK_CONFIG", str(config))
    monkeypatch.setattr(bundled, "EMBEDDED_CONFIG", None)
    monkeypatch.setattr(edge_main, "install_bundled_ca", lambda: None)

    assert edge_main.main(["run"]) == 2
    error = capsys.readouterr().err
    assert "缺少内嵌配置" in error
    assert "--config" in error and "$COGLINK_EDGE_CONFIG" in error
    assert str(config) not in error
