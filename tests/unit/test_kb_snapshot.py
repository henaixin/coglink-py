"""P3-10：工作区快照与提交基线（KB-022/KB-023 的基线部分）。

判据是「路径 + MD5 集合差异」，不是时间戳：`touch` 不产生增量，改一个字节一定产生增量。
基线只在 `sync_submit` 成功后按「本次提交涉及的文件」合并更新，不重算整个工作区。
本包不实现 `sync_download` 门禁（P3-13），只提供快照、差异与基线读写。
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from coglink.kb.snapshot import (
    BASELINE_FILENAME,
    SubmitBaseline,
    WorkspaceSnapshot,
    baseline_path,
    diff_snapshot,
    first_sync_blocked,
    load_baseline,
    save_baseline,
    take_snapshot,
    update_baseline,
)

FM = "---\ntitle: 板卡手册\ntags: [网络, 硬件]\n---\n# 正文\n"


def _write(root: Path, path: str, content: str | bytes) -> Path:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        target.write_bytes(content)
    else:
        target.write_text(content, encoding="utf-8")
    return target


def _md5(content: str | bytes) -> str:
    data = content.encode("utf-8") if isinstance(content, str) else content
    return hashlib.md5(data).hexdigest()


def _baseline_of(snapshot: WorkspaceSnapshot) -> SubmitBaseline:
    return SubmitBaseline(files=dict(snapshot.md5s()), baseline_at=snapshot.taken_at)


def test_snapshot_collects_path_and_md5_of_managed_files(tmp_path: Path) -> None:
    _write(tmp_path, "notes/a.md", FM)
    _write(tmp_path, "assets/p.png", b"\x89PNG\r\n")
    _write(tmp_path, "assets/p.pdf", b"%PDF-1.4")
    _write(tmp_path, "assets/ignored.txt", "not managed")
    _write(tmp_path, "assets/ignored.docx", b"PK")

    snapshot = take_snapshot(tmp_path, at="2026-11-13T00:00:00.000Z")

    assert [entry.path for entry in snapshot.entries] == [
        "assets/p.pdf",
        "assets/p.png",
        "notes/a.md",
    ]
    assert dict(snapshot.md5s()) == {
        "assets/p.pdf": _md5(b"%PDF-1.4"),
        "assets/p.png": _md5(b"\x89PNG\r\n"),
        "notes/a.md": _md5(FM),
    }
    assert snapshot.md5_of("notes/a.md") == _md5(FM)
    assert snapshot.md5_of("notes/missing.md") is None
    assert snapshot.count == 3
    assert snapshot.total_bytes == len(b"%PDF-1.4") + len(b"\x89PNG\r\n") + len(FM.encode())
    assert snapshot.is_empty is False
    assert snapshot.truncated is False
    assert snapshot.taken_at == "2026-11-13T00:00:00.000Z"


def test_snapshot_md5_map_is_read_only(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", "# a\n")

    snapshot = take_snapshot(tmp_path)

    with pytest.raises(TypeError):
        snapshot.md5s()["a.md"] = "0" * 32  # type: ignore[index]


def test_snapshot_applies_ignore_file_and_builtin_skips(tmp_path: Path) -> None:
    _write(tmp_path, "notes/keep.md", "# keep\n")
    _write(tmp_path, "notes/drop.secret.md", "# drop\n")
    _write(tmp_path, "notes/back.md", "# back\n")
    _write(tmp_path, "drafts/wip.md", "# wip\n")
    _write(tmp_path, "notes/.hidden.md", "# hidden\n")
    _write(tmp_path, ".obsidian/app.md", "# obsidian\n")
    _write(tmp_path, "notes/a.tmp", "temp")
    _write(tmp_path, "notes/b.swp", "swap")
    _write(tmp_path, ".DS_Store", b"\x00")
    _write(
        tmp_path,
        ".coglinkignore",
        "# 注释\n\ndrafts/\n*.secret.md\n!notes/back.md\n",
    )

    snapshot = take_snapshot(tmp_path)

    assert [entry.path for entry in snapshot.entries] == ["notes/back.md", "notes/keep.md"]


def test_snapshot_uses_configured_ignore_file(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", "# a\n")
    _write(tmp_path, "b.md", "# b\n")
    _write(tmp_path, ".myignore", "b.md\n")

    snapshot = take_snapshot(tmp_path, ignore_file=".myignore")

    assert [entry.path for entry in snapshot.entries] == ["a.md"]


def test_snapshot_is_stable_and_touch_does_not_change_md5(tmp_path: Path) -> None:
    target = _write(tmp_path, "a.md", "# a\n")
    before = take_snapshot(tmp_path)
    os.utime(target, (1_700_000_000, 1_700_000_000))

    after = take_snapshot(tmp_path)

    assert dict(after.md5s()) == dict(before.md5s())
    assert diff_snapshot(after, _baseline_of(before)).is_empty


def test_snapshot_does_not_write_workspace(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", FM)
    _write(tmp_path, "p.png", b"\x89PNG\r\n")
    before = {
        path.relative_to(tmp_path).as_posix(): path.read_bytes() for path in tmp_path.rglob("*")
    }

    take_snapshot(tmp_path)

    after = {
        path.relative_to(tmp_path).as_posix(): path.read_bytes() for path in tmp_path.rglob("*")
    }
    assert after == before


def test_snapshot_reports_truncation(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", "# a\n")
    _write(tmp_path, "b.md", "# b\n")

    snapshot = take_snapshot(tmp_path, max_files=1)

    assert snapshot.truncated is True
    assert snapshot.count == 1


def test_empty_workspace_snapshot(tmp_path: Path) -> None:
    snapshot = take_snapshot(tmp_path)

    assert snapshot.is_empty is True
    assert snapshot.count == 0
    assert snapshot.total_bytes == 0


def test_diff_detects_added_modified_deleted_by_md5(tmp_path: Path) -> None:
    _write(tmp_path, "keep.md", "# keep\n")
    _write(tmp_path, "gone.md", "# gone\n")
    _write(tmp_path, "edit.md", "# before\n")
    baseline = _baseline_of(take_snapshot(tmp_path))

    _write(tmp_path, "added.md", "# added\n")
    (tmp_path / "gone.md").unlink()
    _write(tmp_path, "edit.md", "# after\n")
    snapshot = take_snapshot(tmp_path)

    delta = diff_snapshot(snapshot, baseline)

    assert [entry.path for entry in delta.added] == ["added.md"]
    assert [entry.path for entry in delta.modified] == ["edit.md"]
    assert [entry.md5 for entry in delta.modified] == [_md5("# after\n")]
    assert delta.modified[0].size == len(b"# after\n")
    assert delta.deleted == ("gone.md",)
    assert delta.count == 3
    assert delta.is_empty is False


def test_kb_022_baseline_reports_modified_path_and_md5(tmp_path: Path) -> None:
    _write(tmp_path, "notes/a.md", "# a\n")
    _write(tmp_path, "notes/b.md", "# b\n")
    baseline = _baseline_of(take_snapshot(tmp_path, at="2026-11-10T12:00:00.000Z"))

    _write(tmp_path, "notes/a.md", "# a changed\n")
    delta = diff_snapshot(take_snapshot(tmp_path), baseline)

    assert delta.count == 1
    assert [entry.path for entry in delta.modified] == ["notes/a.md"]
    assert delta.modified[0].md5 == _md5("# a changed\n")
    assert delta.added == ()
    assert delta.deleted == ()
    assert baseline.baseline_at == "2026-11-10T12:00:00.000Z"


def test_missing_baseline_is_empty(tmp_path: Path) -> None:
    baseline = load_baseline(tmp_path / "state")

    assert baseline.is_empty is True
    assert baseline.count == 0
    assert baseline.baseline_at is None
    assert dict(baseline.files) == {}


def test_save_and_load_baseline_roundtrip(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    baseline = SubmitBaseline(
        files={"a.md": _md5("# a\n")},
        baseline_at="2026-11-13T01:02:03.004Z",
    )

    save_baseline(state_dir, baseline)

    path = baseline_path(state_dir)
    assert path.name == BASELINE_FILENAME
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["baseline_at"] == "2026-11-13T01:02:03.004Z"
    assert document["files"] == {"a.md": _md5("# a\n")}
    assert load_baseline(state_dir) == baseline
    leftovers = [item.name for item in state_dir.iterdir() if item.name != BASELINE_FILENAME]
    assert leftovers == []


def test_corrupt_baseline_is_treated_as_empty(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / BASELINE_FILENAME).write_text("{not json", encoding="utf-8")

    baseline = load_baseline(state_dir)

    assert baseline.is_empty is True
    assert baseline.baseline_at is None


def test_baseline_with_wrong_shape_is_treated_as_empty(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / BASELINE_FILENAME).write_text(
        json.dumps({"baseline_at": "2026-11-13T00:00:00.000Z", "files": ["a.md"]}),
        encoding="utf-8",
    )

    assert load_baseline(state_dir).is_empty is True


@pytest.mark.parametrize(
    "document",
    [
        [],
        {"baseline_at": "2026-11-13T00:00:00.000Z", "files": {"a.md": 1}},
    ],
)
def test_malformed_baseline_documents_are_treated_as_empty(
    tmp_path: Path, document: object
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / BASELINE_FILENAME).write_text(json.dumps(document), encoding="utf-8")

    baseline = load_baseline(state_dir)

    assert baseline.is_empty is True
    assert baseline.baseline_at is None


def test_update_baseline_only_touches_submitted_paths(tmp_path: Path) -> None:
    baseline = SubmitBaseline(
        files={
            "a.md": _md5("# a\n"),
            "b.md": _md5("# b\n"),
            "c.md": _md5("# c\n"),
        },
        baseline_at="2026-11-10T12:00:00.000Z",
    )

    updated = update_baseline(
        baseline,
        submitted={"a.md": _md5("# a2\n"), "d.md": _md5("# d\n")},
        deleted=["b.md"],
        at="2026-11-13T09:00:00.000Z",
    )

    assert dict(updated.files) == {
        "a.md": _md5("# a2\n"),
        "c.md": _md5("# c\n"),
        "d.md": _md5("# d\n"),
    }
    assert updated.baseline_at == "2026-11-13T09:00:00.000Z"


def test_update_baseline_without_changes_keeps_timestamp() -> None:
    baseline = SubmitBaseline(files={"a.md": _md5("# a\n")}, baseline_at="2026-11-10T12:00:00.000Z")

    updated = update_baseline(baseline, submitted={}, deleted=[], at="2026-11-13T09:00:00.000Z")

    assert updated == baseline


def test_update_baseline_delete_only() -> None:
    baseline = SubmitBaseline(
        files={"a.md": _md5("# a\n"), "b.md": _md5("# b\n")},
        baseline_at="2026-11-10T12:00:00.000Z",
    )

    updated = update_baseline(
        baseline, submitted={}, deleted=["a.md", "missing.md"], at="2026-11-13T09:00:00.000Z"
    )

    assert dict(updated.files) == {"b.md": _md5("# b\n")}
    assert updated.baseline_at == "2026-11-13T09:00:00.000Z"


def test_kb_023_baseline_update_clears_uncommitted(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    state_dir = tmp_path / "state"
    _write(workspace, "notes/a.md", "# a\n")
    baseline = _baseline_of(take_snapshot(workspace, at="2026-11-10T12:00:00.000Z"))
    save_baseline(state_dir, baseline)

    changed = "# a changed\n"
    _write(workspace, "notes/a.md", changed)
    assert diff_snapshot(take_snapshot(workspace), load_baseline(state_dir)).count == 1

    # sync_submit 成功：只把本次提交的路径写回基线。
    updated = update_baseline(
        load_baseline(state_dir),
        submitted={"notes/a.md": _md5(changed)},
        at="2026-11-13T09:00:00.000Z",
    )
    save_baseline(state_dir, updated)

    assert diff_snapshot(take_snapshot(workspace), load_baseline(state_dir)).is_empty


def test_first_sync_requires_empty_workspace(tmp_path: Path) -> None:
    _write(tmp_path, "notes/a.md", "# a\n")

    assert first_sync_blocked(None, take_snapshot(tmp_path)) is True


def test_first_sync_allows_empty_workspace_and_synced_node(tmp_path: Path) -> None:
    empty = WorkspaceSnapshot(entries=(), taken_at="2026-11-13T00:00:00.000Z")
    _write(tmp_path, "a.md", "# a\n")
    non_empty = take_snapshot(tmp_path)

    assert first_sync_blocked(None, empty) is False
    assert first_sync_blocked("V1.0", non_empty) is False
