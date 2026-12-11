"""P5-PKG-02：三入口 `--version` 与 `__version__` 同源。"""

from __future__ import annotations

import tomllib
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

import coglink
from coglink.center.__main__ import main as center_main
from coglink.client.__main__ import main as client_main
from coglink.edge import __main__ as edge_module
from coglink.edge.__main__ import CLIENT_VERSION
from coglink.edge.__main__ import main as edge_main


def test_center_version_matches_all_v2_version_sources() -> None:
    root = Path(__file__).resolve().parents[2]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    locked = next(package for package in lock["package"] if package["name"] == "coglink")
    v2 = yaml.safe_load((root / "release.yaml").read_text(encoding="utf-8"))
    assert coglink.__version__ == project["project"]["version"] == locked["version"]
    assert coglink.__version__ == v2["version"]
    assert {
        spec["version"] for spec in v2["components"].values() if spec["component"] == "center"
    } == {coglink.__version__}


@pytest.mark.parametrize("entry", [center_main, edge_main, client_main])
def test_version_flag_prints_package_version(
    entry: Callable[[list[str] | None], int],
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if entry is edge_main:
        config = tmp_path / "edge.yaml"
        config.write_text("version: 1\n", encoding="utf-8")
        monkeypatch.setattr(edge_module, "embedded_config_path", lambda: config)

    with pytest.raises(SystemExit) as exc:
        entry(["--version"])

    assert exc.value.code == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[0] == coglink.__version__
    # R14：`--version` 只出版本号；配置指纹在 `status`。
    assert len(lines) == 1


def test_edge_client_version_matches_package_version() -> None:
    """edge 上报的 `client_version` 不能另立一份版本号。"""
    assert coglink.__version__ == CLIENT_VERSION
