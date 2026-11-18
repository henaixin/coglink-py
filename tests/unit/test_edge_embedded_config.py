"""R14 E-1：edge 配置内嵌与唯一来源（P14-008/009/021）。"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

import coglink
from coglink.edge import __main__ as entry

TOKEN = "edge_enroll-" + "0123456789abcdef" * 2
CONFIG = f"""version: 1
agent:
  name: "edge-01"
  state_dir: "/tmp/coglink-edge"
center:
  ws_url: "wss://example.test/ws/v1/edge"
  enroll_url: "https://example.test/api/v1/edge/enroll"
logging:
  level: "info"
  dir: "/tmp/log"
tokens:
  edge_token: "{TOKEN}"
"""


def _write(path: Path, text: str = CONFIG) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_version_reports_config_hash(tmp_path: Path, monkeypatch, capsys) -> None:
    """`--version` 只出版本号；配置指纹走 `status`（P14-008 修订）。"""
    config = _write(tmp_path / "edge.yaml")
    monkeypatch.setattr(entry, "embedded_config_path", lambda: config)

    with pytest.raises(SystemExit):
        entry.main(["--version"])

    out = capsys.readouterr().out.strip()
    assert out == coglink.__version__, out
    assert "config_sha256" not in out

    digest = hashlib.sha256(config.read_bytes()).hexdigest()[:12]
    assert entry.config_sha256()[:12] == digest


def test_external_config_ignored(tmp_path: Path, monkeypatch) -> None:
    embedded = _write(tmp_path / "embedded" / "edge.yaml")
    external_dir = tmp_path / "external"
    external = _write(external_dir / "edge.yaml", "version: 1\n")
    monkeypatch.chdir(external_dir)
    monkeypatch.delenv("COGLINK_CONFIG", raising=False)
    monkeypatch.setattr(entry, "embedded_config_path", lambda: embedded)

    # 当前目录里的同名文件不得被当成配置。
    assert entry.resolve_default_config_path() == embedded
    assert entry.resolve_default_config_path() != external
    assert entry.resolve_config_path(None, entry.resolve_default_config_path) == embedded


def test_only_one_file(tmp_path: Path, monkeypatch) -> None:
    embedded = _write(tmp_path / "edge.yaml")
    monkeypatch.delenv("COGLINK_CONFIG", raising=False)
    monkeypatch.setattr(entry, "embedded_config_path", lambda: embedded)

    resolved = entry.resolve_config_path(None, entry.resolve_default_config_path)
    assert resolved == embedded
    assert resolved.name == "edge.yaml"
    # 不再回退到 /etc 或源码树里的另一份。
    assert "/etc/" not in str(resolved)
