"""P3-01：发布事务、完整 manifest 与版本分配（KB-001/002/004/005、PUB-001/002/003）。

按 `specs/R3-P3.md` §2 注 2，本轮没有管理端写路由，PUB 与 KB-001/002/004/005 全部按
**服务层**判定。草稿编辑属 P3-03，本文件只在夹具里直接落草稿行，不实现草稿状态机。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

from coglink.center.knowledge.release import ReleaseRecord, ReleaseService
from coglink.common.db import Database, SingleWriter, default_migrations_dir
from coglink.common.errors import CogLinkError
from coglink.common.time import utc_now_rfc3339
from coglink.protocol.errors import ErrorCode


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _canonical_manifest_md5(rows: Sequence[tuple[str, str, int]]) -> str:
    ordered = sorted(rows, key=lambda item: item[0].encode("utf-8"))
    payload = [{"path": path, "md5": md5, "size": size} for path, md5, size in ordered]
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return _md5(raw.encode("utf-8"))


@dataclass(frozen=True, slots=True)
class Kb:
    db: Database
    service: ReleaseService


@pytest.fixture
async def kb(tmp_path: Path) -> AsyncIterator[Kb]:
    database = Database(
        path=tmp_path / "knowledge.db",
        migrations_dir=default_migrations_dir("center_knowledge"),
    )
    database.migrate()
    writer = SingleWriter(database, name="kb-release-test")
    await writer.start()
    try:
        yield Kb(db=database, service=ReleaseService(writer))
    finally:
        await writer.close()


def _rows(db: Database, sql: str, params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
    conn = db.connect()
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _scalar(db: Database, sql: str, params: tuple[object, ...] = ()) -> object:
    rows = _rows(db, sql, params)
    return rows[0][0]


def _write_draft_rows(
    db: Database,
    files: Sequence[tuple[str, str, str | None, int | None]],
    *,
    base_version: str | None,
    revision: int,
) -> None:
    """直接落草稿行（P3-03 之前唯一的造状态方式，不经过服务层）。"""
    now = utc_now_rfc3339()
    conn = db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM kb_draft_file")
        for path, action, blob_md5, size in files:
            conn.execute(
                "INSERT INTO kb_draft_file(path, action, blob_md5, size, updated_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (path, action, blob_md5, size, now),
            )
        conn.execute(
            "INSERT INTO kb_draft(draft_id, base_version, revision, updated_by, updated_at)"
            " VALUES (1, ?, ?, 'fixture', ?)"
            " ON CONFLICT(draft_id) DO UPDATE SET"
            " base_version = excluded.base_version, revision = excluded.revision,"
            " updated_by = excluded.updated_by, updated_at = excluded.updated_at",
            (base_version, revision, now),
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


async def _set_draft(
    kb: Kb,
    files: Sequence[tuple[str, str, bytes | None]],
    *,
    base_version: str | None,
    revision: int = 1,
) -> None:
    """把内容写进 `kb_blob` 后再落草稿行；`content=None` 只用于 delete。"""
    prepared: list[tuple[str, str, str | None, int | None]] = []
    for path, action, content in files:
        if content is None:
            prepared.append((path, action, None, None))
        else:
            blob = await kb.service.store_blob(content)
            prepared.append((path, action, blob.md5, blob.size))
    _write_draft_rows(kb.db, prepared, base_version=base_version, revision=revision)


async def _edit_draft_file(kb: Kb, path: str, content: bytes) -> None:
    """并发修改单个草稿文件：内容换掉、revision 加 1。"""
    blob = await kb.service.store_blob(content)
    now = utc_now_rfc3339()
    conn = kb.db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE kb_draft_file SET action = 'modify', blob_md5 = ?, size = ?, updated_at = ?"
            " WHERE path = ?",
            (blob.md5, blob.size, now, path),
        )
        conn.execute(
            "UPDATE kb_draft SET revision = revision + 1, updated_at = ? WHERE draft_id = 1",
            (now,),
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


async def test_kb_001_first_release_has_complete_manifest(kb: Kb) -> None:
    """KB-001：空库首发 `V1.0`，manifest 完整，事务成功。"""
    bootstrap = "知识库/网络/板卡.md"
    other = "a.md"
    await _set_draft(
        kb,
        [(bootstrap, "add", b"# board\n"), (other, "add", b"# a\n")],
        base_version=None,
    )

    record = await kb.service.publish(summary="首次发布", created_by="fixture-admin")

    assert isinstance(record, ReleaseRecord)
    assert record.version == "V1.0"
    assert record.base_version is None
    assert record.file_count == 2
    assert record.size == len("# board\n") + len("# a\n")
    assert record.created_by == "fixture-admin"

    manifest = await kb.service.get_manifest("V1.0")
    assert manifest.version == "V1.0"
    assert [item.path for item in manifest.files] == [other, bootstrap]
    assert manifest.manifest_md5 == _canonical_manifest_md5(
        [(item.path, item.md5, item.size) for item in manifest.files]
    )
    assert manifest.manifest_md5 == record.manifest_md5

    rows = _rows(kb.db, "SELECT version, base_version, manifest_md5 FROM kb_release")
    assert [tuple(row) for row in rows] == [("V1.0", None, manifest.manifest_md5)]
    assert _scalar(kb.db, "SELECT COUNT(*) FROM kb_release_file") == 2
    assert _scalar(kb.db, "SELECT COUNT(*) FROM kb_blob") == 2
    assert _scalar(kb.db, "SELECT COUNT(*) FROM kb_draft_file") == 0
    assert _scalar(kb.db, "SELECT base_version FROM kb_draft WHERE draft_id = 1") == "V1.0"


async def test_kb_002_continuous_releases_do_not_skip_or_reuse(kb: Kb) -> None:
    """KB-002：连续发布得到 `V1.1`、`V1.2`；不跳号、不复用。"""
    await _set_draft(kb, [("a.md", "add", b"a0")], base_version=None)
    await kb.service.publish(summary="V1.0", created_by="fixture-admin")

    await _set_draft(
        kb,
        [("a.md", "modify", b"a1"), ("b.md", "add", b"b1")],
        base_version="V1.0",
    )
    await kb.service.publish(summary="V1.1", created_by="fixture-admin")

    await _set_draft(kb, [("b.md", "delete", None)], base_version="V1.1")
    await kb.service.publish(summary="V1.2", created_by="fixture-admin")

    versions = [
        row["version"]
        for row in _rows(kb.db, "SELECT version FROM kb_release ORDER BY major, minor")
    ]
    assert versions == ["V1.0", "V1.1", "V1.2"]

    latest = await kb.service.get_manifest("V1.2")
    assert [(item.path, item.size) for item in latest.files] == [("a.md", 2)]

    # 失败/成功都按当前最大版本 +1 分配，不按条数补洞、不重用旧号。
    await _set_draft(kb, [("c.md", "add", b"c")], base_version="V1.2")
    record = await kb.service.publish(summary="V1.3", created_by="fixture-admin")
    assert record.version == "V1.3"
    assert record.base_version == "V1.2"


async def test_kb_004_failed_release_leaves_no_partial_version(kb: Kb) -> None:
    """KB-004：发布事务失败不产生版本、不留下半个 release。"""
    await _set_draft(kb, [("a.md", "add", b"a")], base_version=None)

    conn = kb.db.connect()
    try:
        conn.execute(
            "CREATE TRIGGER fail_release_file BEFORE INSERT ON kb_release_file"
            " BEGIN SELECT RAISE(ABORT, 'injected release failure'); END"
        )
    finally:
        conn.close()

    with pytest.raises(sqlite3.IntegrityError):
        await kb.service.publish(summary="会失败", created_by="fixture-admin")

    assert _scalar(kb.db, "SELECT COUNT(*) FROM kb_release") == 0
    assert _scalar(kb.db, "SELECT COUNT(*) FROM kb_release_file") == 0
    assert _scalar(kb.db, "SELECT COUNT(*) FROM kb_draft_file") == 1
    assert _scalar(kb.db, "SELECT COUNT(*) FROM kb_blob") == 1

    conn = kb.db.connect()
    try:
        conn.execute("DROP TRIGGER fail_release_file")
    finally:
        conn.close()

    # 失败没有占用版本：下一次成功仍是 V1.0。
    record = await kb.service.publish(summary="重试", created_by="fixture-admin")
    assert record.version == "V1.0"


async def test_kb_005_concurrent_release_conflicts_on_same_base(
    kb: Kb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KB-005：同一 base 并发发布，一方成功，另一方 `E_KB_BASE_VERSION_CONFLICT`。"""
    await _set_draft(kb, [("a.md", "add", b"a0")], base_version=None)
    await kb.service.publish(summary="V1.0", created_by="fixture-admin")

    await _set_draft(kb, [("a.md", "modify", b"a1")], base_version="V1.0")

    original = kb.service._read_draft  # noqa: SLF001 - 只用于卡住双方快照时序
    both_snapshotted = asyncio.Event()
    snapshots = 0

    async def gated_snapshot():  # type: ignore[no-untyped-def]
        nonlocal snapshots
        snapshot = await original()
        snapshots += 1
        if snapshots == 2:
            both_snapshotted.set()
        await asyncio.wait_for(both_snapshotted.wait(), timeout=3)
        return snapshot

    monkeypatch.setattr(kb.service, "_read_draft", gated_snapshot)

    first = asyncio.create_task(kb.service.publish(summary="并发 A", created_by="admin-a"))
    second = asyncio.create_task(kb.service.publish(summary="并发 B", created_by="admin-b"))
    results = await asyncio.gather(first, second, return_exceptions=True)

    successes = [item for item in results if isinstance(item, ReleaseRecord)]
    failures = [item for item in results if isinstance(item, CogLinkError)]
    assert len(successes) == 1
    assert successes[0].version == "V1.1"
    assert len(failures) == 1
    assert failures[0].code is ErrorCode.E_KB_BASE_VERSION_CONFLICT
    assert failures[0].details == {"base_version": "V1.0", "latest_version": "V1.1"}

    versions = [
        row["version"]
        for row in _rows(kb.db, "SELECT version FROM kb_release ORDER BY major, minor")
    ]
    assert versions == ["V1.0", "V1.1"]


async def test_pub_001_publish_creates_version_and_clears_draft(kb: Kb) -> None:
    """PUB-001：新版本、旧版本不可变、草稿清空。"""
    await _set_draft(kb, [("a.md", "add", b"a0")], base_version=None)
    await kb.service.publish(summary="V1.0", created_by="fixture-admin")
    before = [
        tuple(row)
        for row in _rows(
            kb.db,
            "SELECT release_id, version, manifest_md5 FROM kb_release ORDER BY major, minor",
        )
    ]
    before_files = [
        tuple(row)
        for row in _rows(
            kb.db, "SELECT release_id, path, blob_md5, size FROM kb_release_file ORDER BY path"
        )
    ]

    await _set_draft(
        kb,
        [("a.md", "modify", b"a1"), ("b.md", "add", b"b1")],
        base_version="V1.0",
        revision=3,
    )
    record = await kb.service.publish(summary="V1.1", created_by="fixture-admin")

    assert record.version == "V1.1"
    assert record.base_version == "V1.0"

    after = [
        tuple(row)
        for row in _rows(
            kb.db,
            "SELECT release_id, version, manifest_md5 FROM kb_release"
            " ORDER BY major, minor LIMIT 1",
        )
    ]
    after_files = [
        tuple(row)
        for row in _rows(
            kb.db,
            "SELECT release_id, path, blob_md5, size FROM kb_release_file"
            " WHERE release_id = ? ORDER BY path",
            (before[0][0],),
        )
    ]
    assert after == before
    assert after_files == before_files

    old_manifest = await kb.service.get_manifest("V1.0")
    assert [(item.path, item.size) for item in old_manifest.files] == [("a.md", 2)]

    draft = _rows(kb.db, "SELECT base_version, revision FROM kb_draft WHERE draft_id = 1")[0]
    assert (draft["base_version"], draft["revision"]) == ("V1.1", 1)
    assert _scalar(kb.db, "SELECT COUNT(*) FROM kb_draft_file") == 0


async def test_pub_002_empty_draft_is_rejected(kb: Kb) -> None:
    """PUB-002：发布空草稿返回 `E_INVALID_PARAMS`（非首发）。"""
    await _set_draft(kb, [("a.md", "add", b"a")], base_version=None)
    await kb.service.publish(summary="V1.0", created_by="fixture-admin")

    await _set_draft(kb, [], base_version="V1.0")

    with pytest.raises(CogLinkError) as caught:
        await kb.service.publish(summary="空草稿", created_by="fixture-admin")

    assert caught.value.code is ErrorCode.E_INVALID_PARAMS
    assert caught.value.details == {"reason": "empty_draft"}
    assert _scalar(kb.db, "SELECT COUNT(*) FROM kb_release") == 1
    assert _scalar(kb.db, "SELECT version FROM kb_release") == "V1.0"


async def test_first_release_requires_bootstrap_document(kb: Kb) -> None:
    """§2 注 3：空库首发必须有 ≥1 个 bootstrap 文档；空 manifest 不算成功发布。"""
    await _set_draft(kb, [], base_version=None)

    with pytest.raises(CogLinkError) as caught:
        await kb.service.publish(summary="空库首发", created_by="fixture-admin")

    assert caught.value.code is ErrorCode.E_INVALID_PARAMS
    assert caught.value.details == {"reason": "bootstrap_required"}
    assert _scalar(kb.db, "SELECT COUNT(*) FROM kb_release") == 0


async def test_pub_003_publish_is_a_consistent_snapshot(
    kb: Kb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PUB-003：发布同时修改草稿，版本仍是完整一致的快照，不混入未提交改动。"""
    await _set_draft(
        kb,
        [("a.md", "add", b"a0"), ("b.md", "add", b"b0")],
        base_version=None,
    )
    await kb.service.publish(summary="V1.0", created_by="fixture-admin")

    await _set_draft(
        kb,
        [("a.md", "modify", b"a1"), ("b.md", "modify", b"b1")],
        base_version="V1.0",
    )

    original = kb.service._read_draft  # noqa: SLF001 - 只用于制造快照后的并发修改
    snapshotted = asyncio.Event()
    proceed = asyncio.Event()

    async def gated_snapshot():  # type: ignore[no-untyped-def]
        snapshot = await original()
        snapshotted.set()
        await asyncio.wait_for(proceed.wait(), timeout=3)
        return snapshot

    monkeypatch.setattr(kb.service, "_read_draft", gated_snapshot)

    publishing = asyncio.create_task(kb.service.publish(summary="V1.1", created_by="fixture-admin"))
    await asyncio.wait_for(snapshotted.wait(), timeout=3)

    # 快照已经取走，此时修改草稿里的 a.md；发布事务不得看到这个后到的内容。
    await _edit_draft_file(kb, "a.md", b"a2")

    proceed.set()
    record = await asyncio.wait_for(publishing, timeout=3)
    assert record.version == "V1.1"

    manifest = await kb.service.get_manifest("V1.1")
    by_path = {item.path: item for item in manifest.files}
    assert set(by_path) == {"a.md", "b.md"}
    assert by_path["a.md"].md5 == _md5(b"a1")
    assert by_path["b.md"].md5 == _md5(b"b1")
    assert manifest.manifest_md5 == _canonical_manifest_md5(
        [(item.path, item.md5, item.size) for item in manifest.files]
    )

    # 已验证快照的清单完整落库；发布后清单里的行被清掉，快照之后的新改动保留。
    assert (
        _scalar(
            kb.db, "SELECT COUNT(*) FROM kb_release_file WHERE release_id = ?", (record.release_id,)
        )
        == 2
    )
    remaining = _rows(kb.db, "SELECT path, blob_md5 FROM kb_draft_file")
    assert [(row["path"], row["blob_md5"]) for row in remaining] == [("a.md", _md5(b"a2"))]


async def test_manifest_unknown_version(kb: Kb) -> None:
    with pytest.raises(CogLinkError) as caught:
        await kb.service.get_manifest("V9.9")

    assert caught.value.code is ErrorCode.E_KB_VERSION_NOT_FOUND
    assert caught.value.details == {"version": "V9.9"}


async def test_draft_blob_size_mismatch_rejected(kb: Kb) -> None:
    blob = await kb.service.store_blob(b"abc")
    _write_draft_rows(
        kb.db,
        [("a.md", "add", blob.md5, blob.size + 1)],
        base_version=None,
        revision=1,
    )

    with pytest.raises(CogLinkError) as caught:
        await kb.service.publish(summary="坏草稿", created_by="fixture-admin")

    assert caught.value.code is ErrorCode.E_INVALID_PARAMS
    assert caught.value.details == {"reason": "blob_size_mismatch", "path": "a.md"}
    assert _scalar(kb.db, "SELECT COUNT(*) FROM kb_release") == 0


async def test_first_publish_without_draft_meta_row(kb: Kb) -> None:
    """`kb_draft` 尚未建行时也能首发：服务自己补单例行，不依赖 P3-03 先跑。"""
    blob = await kb.service.store_blob(b"boot")
    conn = kb.db.connect()
    try:
        conn.execute(
            "INSERT INTO kb_draft_file(path, action, blob_md5, size, updated_at)"
            " VALUES ('boot.md', 'add', ?, ?, ?)",
            (blob.md5, blob.size, utc_now_rfc3339()),
        )
    finally:
        conn.close()

    record = await kb.service.publish(summary="首发", created_by="fixture-admin")
    assert record.version == "V1.0"
    assert _scalar(kb.db, "SELECT base_version FROM kb_draft WHERE draft_id = 1") == "V1.0"
    assert _scalar(kb.db, "SELECT COUNT(*) FROM kb_draft_file") == 0
