"""ID 与时间的基础约定（`07` §2.3、`11` §一）。"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, timezone

import pytest

from coglink.common.ids import (
    new_conn_id,
    new_device_id,
    new_release_id,
    new_request_id,
    new_submission_id,
    new_task_id,
    new_ulid,
    ulid_timestamp_ms,
)
from coglink.common.time import parse_rfc3339, to_rfc3339, utc_now, utc_now_rfc3339

ULID_PATTERN = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")


def test_ulid_shape() -> None:
    value = new_ulid()
    assert ULID_PATTERN.match(value) is not None
    assert len(value) == 26
    # Crockford 去掉了 I/L/O/U
    assert not set(value) & set("ILOU")


def test_ulid_is_unique() -> None:
    assert len({new_ulid() for _ in range(1000)}) == 1000


def test_ulid_round_trips_timestamp() -> None:
    stamp = 1_760_000_000_123
    assert ulid_timestamp_ms(new_ulid(timestamp_ms=stamp)) == stamp


def test_ulids_sort_by_time() -> None:
    earlier = new_ulid(timestamp_ms=1_760_000_000_000)
    later = new_ulid(timestamp_ms=1_760_000_001_000)
    assert earlier < later


def test_ulid_rejects_out_of_range_timestamp() -> None:
    with pytest.raises(ValueError):
        new_ulid(timestamp_ms=1 << 48)


def test_ulid_timestamp_rejects_bad_input() -> None:
    with pytest.raises(ValueError):
        ulid_timestamp_ms("SHORT")
    with pytest.raises(ValueError):
        ulid_timestamp_ms("I" * 26)


def test_prefixed_ids() -> None:
    """`11` §一 的前缀：task-/conn-/req-/rel_/sub_；`05` §3.1.1 的 dev- 是 32 位小写 hex。"""
    assert new_task_id().startswith("task-")
    assert new_conn_id().startswith("conn-")
    assert new_request_id().startswith("req-")
    assert new_release_id().startswith("rel_")
    assert new_submission_id().startswith("sub_")

    device_id = new_device_id()
    assert re.fullmatch(r"dev-[0-9a-f]{32}", device_id) is not None


def test_utc_now_is_aware_and_millisecond_precise() -> None:
    now = utc_now()
    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(0)
    assert now.microsecond % 1000 == 0


def test_to_rfc3339_format() -> None:
    moment = datetime(2026, 11, 10, 9, 0, 0, 123_000, tzinfo=UTC)
    assert to_rfc3339(moment) == "2026-11-10T09:00:00.123Z"


def test_to_rfc3339_converts_to_utc() -> None:
    beijing = timezone(timedelta(hours=8))
    moment = datetime(2026, 11, 10, 17, 0, 0, 0, tzinfo=beijing)
    assert to_rfc3339(moment) == "2026-11-10T09:00:00.000Z"


def test_to_rfc3339_rejects_naive_datetime() -> None:
    with pytest.raises(ValueError):
        to_rfc3339(datetime(2026, 11, 10, 9, 0, 0))


def test_parse_rfc3339_accepts_z_suffix() -> None:
    parsed = parse_rfc3339("2026-11-10T09:00:00.123Z")
    assert parsed == datetime(2026, 11, 10, 9, 0, 0, 123_000, tzinfo=UTC)


def test_parse_rfc3339_rejects_naive_input() -> None:
    with pytest.raises(ValueError):
        parse_rfc3339("2026-11-10T09:00:00")


def test_utc_now_rfc3339_round_trips() -> None:
    text = utc_now_rfc3339()
    assert text.endswith("Z")
    assert parse_rfc3339(text).tzinfo is not None
