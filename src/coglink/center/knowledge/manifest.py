"""规范 manifest（P3-01；`11` §5.1）。

`files` 按 `path` 的 UTF-8 字节序升序；每个对象只含 `path` / `md5` / `size`，key 按
字典序（`json.dumps(sort_keys=True)`）；整体紧凑 UTF-8。`manifest_md5` 只对 `files`
数组计算，不包含外层 `version`——否则同一份清单换个版本号就会得到不同哈希。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass

__all__ = ["ManifestFile", "canonical_files_payload", "manifest_md5"]

_PAYLOAD_SEPARATORS = (",", ":")


@dataclass(frozen=True, slots=True)
class ManifestFile:
    """完整清单里的一行；字段名与 `11` §5.1 的对象键一致。"""

    path: str
    md5: str
    size: int


def canonical_files_payload(files: Sequence[ManifestFile]) -> bytes:
    """`files` 数组的规范 JSON 字节串（哈希的输入）。"""
    ordered = sorted(files, key=lambda item: item.path.encode("utf-8"))
    payload = [{"path": item.path, "md5": item.md5, "size": item.size} for item in ordered]
    return json.dumps(
        payload,
        sort_keys=True,
        separators=_PAYLOAD_SEPARATORS,
        ensure_ascii=False,
    ).encode("utf-8")


def manifest_md5(files: Sequence[ManifestFile]) -> str:
    """`11` §5.1 第 4 条：`files` 数组规范 JSON 的 MD5（32 字符小写 hex）。"""
    return hashlib.md5(canonical_files_payload(files)).hexdigest()
