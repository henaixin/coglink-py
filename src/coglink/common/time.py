"""时间处理（`07` §2.3、`11` §一）。

后端一律 UTC，序列化为 RFC 3339、精确到毫秒、以 `Z` 结尾（例：`2026-11-10T09:00:00.123Z`）。
"""

from __future__ import annotations

from datetime import UTC, datetime

_MILLISECONDS = 1000


def utc_now() -> datetime:
    """当前 UTC 时间（带时区，精确到毫秒）。"""
    now = datetime.now(UTC)
    return now.replace(microsecond=now.microsecond // _MILLISECONDS * _MILLISECONDS)


def parse_rfc3339(value: str) -> datetime:
    """解析 RFC 3339 时间串，结果统一带上 UTC 时区。

    外部输入不接受「无时区」的裸时间，避免把本地时间当 UTC 存库。
    """
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError(f"时间必须带时区：{value!r}")
    return parsed.astimezone(UTC)


def to_rfc3339(moment: datetime) -> str:
    """序列化为 `YYYY-MM-DDTHH:MM:SS.mmmZ`。无时区的时间视为非法输入。"""
    if moment.tzinfo is None:
        raise ValueError("序列化前必须带时区，禁止把裸时间当 UTC")
    utc_moment = moment.astimezone(UTC)
    milliseconds = utc_moment.microsecond // _MILLISECONDS
    return f"{utc_moment:%Y-%m-%dT%H:%M:%S}.{milliseconds:03d}Z"


def utc_now_rfc3339() -> str:
    """一行取当前 UTC 时间的 RFC 3339 串（落库与日志的统一写法）。"""
    return to_rfc3339(utc_now())
