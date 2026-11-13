"""知识库版本 `V<major>.<minor>` 的解析、比较与分配（P3-02；`04` §四）。

只做两段十进制整数，禁止字符串比较。`V1.10 > V1.9 > V1.2` 由
`(major, minor)` 元组保证；前导零一律拒绝，避免 `V01.0` 与 `V1.0` 被当成两个版本。
"""

from __future__ import annotations

import re

__all__ = [
    "compare_versions",
    "format_version",
    "next_version",
    "parse_version",
    "version_key",
]

_VERSION_PATTERN = re.compile(r"V(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
_INVALID_HINT = "版本必须是 V<major>.<minor>（两段十进制整数）"


def parse_version(value: str) -> tuple[int, int]:
    """把 `V1.10` 解析成 `(1, 10)`；不符合格式一律抛 `ValueError`。"""
    matched = _VERSION_PATTERN.fullmatch(value)
    if matched is None:
        raise ValueError(f"{_INVALID_HINT}，实际 {value!r}")
    return int(matched.group(1)), int(matched.group(2))


def format_version(major: int, minor: int) -> str:
    """把两个非负整数格式化为唯一文本形式 `V<major>.<minor>`。"""
    if major < 0 or minor < 0:
        raise ValueError(f"版本号不能为负：{major}.{minor}")
    return f"V{major}.{minor}"


def version_key(value: str) -> tuple[int, int]:
    """排序键：直接返回 `(major, minor)`，禁止调用方退回字符串比较。"""
    return parse_version(value)


def compare_versions(left: str, right: str) -> int:
    """按数值比较两个版本：左大返回 1、相等返回 0、左小返回 -1。"""
    left_key = parse_version(left)
    right_key = parse_version(right)
    if left_key > right_key:
        return 1
    if left_key < right_key:
        return -1
    return 0


def next_version(current: str | None) -> str:
    """分配下一个版本：空库固定 `V1.0`，否则 `minor + 1`。

    分配只依赖当前最大版本，不依赖历史条数——删除过版本也不会把旧号补回来。
    `major` 只在快照格式/同步语义不兼容时人工提升，普通内容发布不触发。
    """
    if current is None:
        return format_version(1, 0)
    major, minor = parse_version(current)
    return format_version(major, minor + 1)
