"""P3-02：知识库版本 `V<major>.<minor>` 的解析、比较与分配（KB-003）。"""

from __future__ import annotations

import pytest

from coglink.kb.version import (
    compare_versions,
    format_version,
    next_version,
    parse_version,
    version_key,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("V1.0", (1, 0)),
        ("V1.2", (1, 2)),
        ("V1.10", (1, 10)),
        ("V2.0", (2, 0)),
        ("V12.345", (12, 345)),
    ],
)
def test_parse_version_accepts_two_segment_numbers(text: str, expected: tuple[int, int]) -> None:
    assert parse_version(text) == expected
    assert version_key(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "1.0",
        "v1.0",
        "V1",
        "V1.",
        "V.1",
        "V1.0.0",
        "V1.-1",
        "V-1.0",
        "V01.0",
        "V1.00",
        " V1.0",
        "V1.0 ",
        "V1.0\n",
        "V１.０",
        "V1_0",
    ],
)
def test_parse_version_rejects_anything_else(text: str) -> None:
    with pytest.raises(ValueError, match="V<major>\\.<minor>"):
        parse_version(text)


def test_format_version_keeps_both_fields() -> None:
    assert format_version(1, 0) == "V1.0"
    assert format_version(1, 10) == "V1.10"
    assert format_version(12, 345) == "V12.345"


def test_compare_versions_is_numeric_not_lexical() -> None:
    assert compare_versions("V1.10", "V1.9") == 1
    assert compare_versions("V1.9", "V1.2") == 1
    assert compare_versions("V1.2", "V1.10") == -1
    assert compare_versions("V1.0", "V1.0") == 0
    assert compare_versions("V2.0", "V1.99") == 1
    assert compare_versions("V1.0", "V2.0") == -1


def test_version_key_sorts_in_semantic_order() -> None:
    versions = ["V1.10", "V1.2", "V2.0", "V1.9", "V1.0"]
    assert sorted(versions, key=version_key) == ["V1.0", "V1.2", "V1.9", "V1.10", "V2.0"]


@pytest.mark.parametrize(
    ("current", "expected"),
    [
        (None, "V1.0"),
        ("V1.0", "V1.1"),
        ("V1.1", "V1.2"),
        ("V1.2", "V1.3"),
        ("V1.9", "V1.10"),
        ("V1.10", "V1.11"),
        ("V2.0", "V2.1"),
    ],
)
def test_next_version_never_skips_or_reuses(current: str | None, expected: str) -> None:
    assert next_version(current) == expected


def test_next_version_rejects_invalid_current() -> None:
    with pytest.raises(ValueError, match="V<major>\\.<minor>"):
        next_version("V1")


def test_next_version_does_not_wrap_minor() -> None:
    assert next_version("V1.999") == "V1.1000"
