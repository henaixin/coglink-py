"""R14 E-1：edge 默认配置来自内嵌 `edge.yaml`，不再读外部同名文件。"""

from __future__ import annotations

from pathlib import Path

from coglink.edge import __main__ as edge_main


def test_default_is_embedded(tmp_path: Path, monkeypatch) -> None:
    embedded = tmp_path / "edge.yaml"
    embedded.write_text("version: 1\n", encoding="utf-8")
    monkeypatch.delenv("COGLINK_CONFIG", raising=False)
    monkeypatch.setattr(edge_main, "embedded_config_path", lambda: embedded)

    assert edge_main.resolve_default_config_path() == embedded


def test_external_same_name_is_ignored(tmp_path: Path, monkeypatch) -> None:
    embedded = tmp_path / "embed" / "edge.yaml"
    embedded.parent.mkdir()
    embedded.write_text("version: 1\n", encoding="utf-8")
    external_dir = tmp_path / "external"
    external_dir.mkdir()
    (external_dir / "edge.yaml").write_text("version: 1\n", encoding="utf-8")
    monkeypatch.chdir(external_dir)
    monkeypatch.delenv("COGLINK_CONFIG", raising=False)
    monkeypatch.setattr(edge_main, "embedded_config_path", lambda: embedded)

    assert edge_main.resolve_default_config_path() == embedded
    assert edge_main.resolve_default_config_path() != external_dir / "edge.yaml"


def test_explicit_and_env_still_override(tmp_path: Path, monkeypatch) -> None:
    embedded = tmp_path / "edge.yaml"
    embedded.write_text("version: 1\n", encoding="utf-8")
    monkeypatch.setattr(edge_main, "embedded_config_path", lambda: embedded)

    env_path = tmp_path / "env.yaml"
    monkeypatch.setenv("COGLINK_CONFIG", str(env_path))
    assert edge_main.resolve_config_path(None, edge_main.resolve_default_config_path) == env_path

    explicit = tmp_path / "explicit.yaml"
    assert (
        edge_main.resolve_config_path(explicit, edge_main.resolve_default_config_path) == explicit
    )
