"""工作区快照与提交基线（P3-10；`03` §3.4.1、`11` §3.4）。

快照口径与 P3-07 的扫描完全一致：只统计 `workspace/**` 下的 `.md` 与受支持附件，
忽略隐藏文件/目录、`.DS_Store`、`*.tmp`、`*.swp` 与 `ignore_file` 命中的路径；
判定变化只看「路径 + MD5」，时间戳不参与。

基线文件是 `state_dir/submit-baseline.json`，只在 `sync_submit` 成功后按本次提交
涉及的文件合并更新。`sync_download` 门禁（P3-13）消费 `diff_snapshot` 的结果，
本模块不实现门禁、不改任何下载路径。
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final

from coglink.common.ids import new_ulid
from coglink.common.time import utc_now_rfc3339
from coglink.kb.workspace import (
    DEFAULT_MAX_FILES,
    DEFAULT_MAX_TOTAL_BYTES,
    scan_workspace,
)

__all__ = [
    "BASELINE_FILENAME",
    "SnapshotDelta",
    "SnapshotEntry",
    "SubmitBaseline",
    "WorkspaceSnapshot",
    "baseline_path",
    "diff_snapshot",
    "first_sync_blocked",
    "load_baseline",
    "save_baseline",
    "take_snapshot",
    "update_baseline",
]

BASELINE_FILENAME: Final = "submit-baseline.json"
_DEFAULT_MAX_FILE_MB: Final = 5
_COMPACT_SEPARATORS: Final = (",", ":")


@dataclass(frozen=True, slots=True)
class SnapshotEntry:
    path: str
    md5: str
    size: int


@dataclass(frozen=True, slots=True)
class WorkspaceSnapshot:
    entries: tuple[SnapshotEntry, ...]
    taken_at: str
    truncated: bool = False

    @property
    def count(self) -> int:
        return len(self.entries)

    @property
    def total_bytes(self) -> int:
        return sum(entry.size for entry in self.entries)

    @property
    def is_empty(self) -> bool:
        return not self.entries

    def md5s(self) -> Mapping[str, str]:
        """路径 → MD5 的只读视图，供基线与差异计算使用。"""
        return MappingProxyType({entry.path: entry.md5 for entry in self.entries})

    def md5_of(self, path: str) -> str | None:
        for entry in self.entries:
            if entry.path == path:
                return entry.md5
        return None


@dataclass(frozen=True, slots=True)
class SubmitBaseline:
    files: Mapping[str, str]
    baseline_at: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "files", MappingProxyType(dict(self.files)))

    @property
    def count(self) -> int:
        return len(self.files)

    @property
    def is_empty(self) -> bool:
        return not self.files


@dataclass(frozen=True, slots=True)
class SnapshotDelta:
    added: tuple[SnapshotEntry, ...]
    modified: tuple[SnapshotEntry, ...]
    deleted: tuple[str, ...]

    @property
    def count(self) -> int:
        return len(self.added) + len(self.modified) + len(self.deleted)

    @property
    def is_empty(self) -> bool:
        return self.count == 0


def take_snapshot(
    root: str | Path,
    *,
    ignore_file: str = ".coglinkignore",
    at: str | None = None,
    max_files: int = DEFAULT_MAX_FILES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    max_file_mb: int = _DEFAULT_MAX_FILE_MB,
) -> WorkspaceSnapshot:
    """按 `03` §3.4.1 的口径扫描工作区，只读。"""
    scan = scan_workspace(
        root,
        ignore_file=ignore_file,
        max_files=max_files,
        max_total_bytes=max_total_bytes,
        max_file_mb=max_file_mb,
    )
    entries = tuple(
        SnapshotEntry(path=item.path, md5=item.md5, size=item.size) for item in scan.files
    )
    return WorkspaceSnapshot(
        entries=entries,
        taken_at=at if at is not None else utc_now_rfc3339(),
        truncated=scan.truncated,
    )


def diff_snapshot(snapshot: WorkspaceSnapshot, baseline: SubmitBaseline) -> SnapshotDelta:
    """返回相对基线的 added / modified / deleted；`touch` 不产生差异。"""
    added: list[SnapshotEntry] = []
    modified: list[SnapshotEntry] = []
    baseline_files = baseline.files
    for entry in snapshot.entries:
        previous = baseline_files.get(entry.path)
        if previous is None:
            added.append(entry)
        elif previous != entry.md5:
            modified.append(entry)
    current_paths = {entry.path for entry in snapshot.entries}
    deleted = tuple(
        path
        for path in sorted(baseline_files, key=lambda item: item.encode("utf-8"))
        if path not in current_paths
    )
    return SnapshotDelta(added=tuple(added), modified=tuple(modified), deleted=deleted)


def update_baseline(
    baseline: SubmitBaseline,
    *,
    submitted: Mapping[str, str],
    deleted: Iterable[str] = (),
    at: str | None = None,
) -> SubmitBaseline:
    """`sync_submit` 成功后合并基线：只改本次提交的路径，其他条目原样保留。

    `submitted` 是 add/modify 的「路径 → 提交时的 MD5」；`deleted` 是本次提交删除的路径。
    两者都为空时基线不变（时间戳也不动）。
    """
    deleted_paths = tuple(deleted)
    if not submitted and not deleted_paths:
        return baseline
    merged = dict(baseline.files)
    merged.update(submitted)
    for path in deleted_paths:
        merged.pop(path, None)
    return SubmitBaseline(
        files=merged,
        baseline_at=at if at is not None else utc_now_rfc3339(),
    )


def baseline_path(state_dir: str | Path) -> Path:
    return Path(state_dir) / BASELINE_FILENAME


def load_baseline(state_dir: str | Path) -> SubmitBaseline:
    """读取基线；文件不存在、损坏或形状不对时按空集处理（`03` §3.4.1）。"""
    path = baseline_path(state_dir)
    if not path.is_file():
        return _empty_baseline()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _empty_baseline()
    if not isinstance(raw, dict):
        return _empty_baseline()
    baseline_at = raw.get("baseline_at")
    files = raw.get("files")
    if not isinstance(baseline_at, str) or not isinstance(files, dict):
        return _empty_baseline()
    parsed: dict[str, str] = {}
    for path_key, md5 in files.items():
        if not isinstance(path_key, str) or not isinstance(md5, str):
            return _empty_baseline()
        parsed[path_key] = md5
    return SubmitBaseline(files=parsed, baseline_at=baseline_at)


def save_baseline(state_dir: str | Path, baseline: SubmitBaseline) -> None:
    """原子写入基线；同目录临时文件 + `os.replace`，失败不留下半个文件。"""
    path = baseline_path(state_dir)
    payload = {
        "baseline_at": baseline.baseline_at,
        "files": dict(baseline.files),
    }
    _write_json(path, payload)


def first_sync_blocked(local_version: str | None, snapshot: WorkspaceSnapshot) -> bool:
    """从未同步（`local_version is None`）且工作区非空时返回 True（§2 注 5）。

    仅提供判据，不在这里抛 `E_KB_UNCOMMITTED`；门禁属 P3-13。
    """
    return local_version is None and not snapshot.is_empty


def _empty_baseline() -> SubmitBaseline:
    return SubmitBaseline(files={}, baseline_at=None)


def _write_json(path: Path, payload: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, sort_keys=True, separators=_COMPACT_SEPARATORS).encode("utf-8")
    temporary = path.with_name(f".{path.name}.{new_ulid()}.tmp")
    with temporary.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
