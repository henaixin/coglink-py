"""P6-06：`licenses` 子命令与离线依赖清单。

判据：输出至少包含 pydantic / httpx / mcp；`--json` 可直接解析；不联网。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence

import pytest

from coglink.client.__main__ import main as client_main
from coglink.common.licenses import collect_entries
from coglink.edge.__main__ import main as edge_main

REQUIRED = {"pydantic", "httpx", "mcp"}
Main = Callable[[Sequence[str]], int]


def test_entries_come_from_installed_metadata() -> None:
    entries = collect_entries()
    names = {entry.name.lower() for entry in entries}
    assert names >= REQUIRED
    for entry in entries:
        assert entry.version
        assert entry.license


@pytest.mark.parametrize(
    ("main", "component"),
    [(client_main, "client"), (edge_main, "edge")],
)
def test_licenses_json_is_parseable(
    main: Main, component: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["licenses", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == "coglink.licenses/v1"
    assert payload["component"] == component
    names = {str(item["name"]).lower() for item in payload["packages"]}
    assert names >= REQUIRED


@pytest.mark.parametrize("main", [client_main, edge_main])
def test_licenses_human_table(main: Main, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["licenses"]) == 0
    output = capsys.readouterr().out.lower()
    for name in REQUIRED:
        assert name in output
