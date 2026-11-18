"""R12 / P12-021：`serial_exec` 走快车道。"""

from __future__ import annotations

from coglink.edge.runner import LANE_BY_ACTION, Lane


def test_serial_lane_fast() -> None:
    assert LANE_BY_ACTION["serial_exec"] is Lane.FAST
