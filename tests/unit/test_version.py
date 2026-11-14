"""P5-PKG-02：三入口 `--version` 与 `__version__` 同源。"""

from __future__ import annotations

from collections.abc import Callable

import pytest

import coglink
from coglink.center.__main__ import main as center_main
from coglink.client.__main__ import main as client_main
from coglink.edge.__main__ import CLIENT_VERSION
from coglink.edge.__main__ import main as edge_main


@pytest.mark.parametrize("entry", [center_main, edge_main, client_main])
def test_version_flag_prints_package_version(
    entry: Callable[[list[str] | None], int], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        entry(["--version"])

    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == coglink.__version__


def test_edge_client_version_matches_package_version() -> None:
    """edge 上报的 `client_version` 不能另立一份版本号。"""
    assert coglink.__version__ == CLIENT_VERSION
