"""P3-09：受管镜像、暂存、校验与原子切换（KB-008/009/011）。

失败路径的判据不是「抛了错」，而是**旧 active.json、旧版本目录、旧索引字节全部没变**，
且没有留下半个新版本目录。成功路径的判据是 active.json 一次性指向完整的新版本，
工作区一个字节都不被写。
"""

from __future__ import annotations

import hashlib
import io
import json
import socket
import zipfile
from pathlib import Path

import pytest

from coglink.common.db import Database, default_migrations_dir
from coglink.common.errors import CogLinkError
from coglink.kb.index import IndexDocument, KnowledgeIndex
from coglink.kb.mirror import MirrorStore
from coglink.kb.workspace import read_workspace_bytes, scan_workspace
from coglink.protocol.errors import ErrorCode


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _compact(payload: object) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _bundle(
    version: str,
    files: dict[str, bytes],
    *,
    from_version: str | None = None,
    changes: list[tuple[str, str]] | None = None,
) -> bytes:
    ordered = sorted(files, key=lambda item: item.encode("utf-8"))
    rows = [{"path": path, "md5": _md5(files[path]), "size": len(files[path])} for path in ordered]
    manifest_md5 = _md5(_compact(rows))
    mode = "full" if changes is None else "delta"
    if changes is None:
        changes = [(path, "add") for path in ordered]

    change_rows: list[dict[str, object]] = []
    for path, action in changes:
        entry: dict[str, object] = {"path": path, "action": action}
        if action != "delete":
            entry["md5"] = _md5(files[path])
            entry["size"] = len(files[path])
        change_rows.append(entry)

    manifest = {"version": version, "manifest_md5": manifest_md5, "files": rows}
    changes_doc = {
        "from_version": from_version,
        "to_version": version,
        "mode": mode,
        "manifest_md5": manifest_md5,
        "changes": change_rows,
    }

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", _compact(manifest))
        archive.writestr("changes.json", _compact(changes_doc))
        for path, action in changes:
            if action == "delete":
                continue
            archive.writestr(f"files/{path}", files[path])
    return buffer.getvalue()


def _rewrite(payload: bytes, name: str, content: bytes) -> bytes:
    entries: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        for info in archive.infolist():
            entries[info.filename] = archive.read(info)
    entries[name] = content
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for entry_name, entry in entries.items():
            archive.writestr(entry_name, entry)
    return buffer.getvalue()


def _apply(
    store: MirrorStore,
    version: str,
    files: dict[str, bytes],
    *,
    from_version: str | None = None,
    changes: list[tuple[str, str]] | None = None,
    expected_bundle_md5: str | None = None,
) -> object:
    payload = _bundle(version, files, from_version=from_version, changes=changes)
    return store.apply_bundle(
        payload,
        expected_from=from_version,
        expected_to=version,
        expected_bundle_md5=expected_bundle_md5,
    )


def _tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_file():
            digest.update(path.relative_to(root).as_posix().encode())
            digest.update(b"\0")
            digest.update(path.read_bytes())
    return digest.hexdigest()


def _active_bytes(store: MirrorStore) -> bytes:
    return (store.mirror_dir / "active.json").read_bytes()


def _checkpoint_index(database: Database) -> bytes:
    conn = database.connect()
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    return database.path.read_bytes()


@pytest.fixture
def store(tmp_path: Path) -> MirrorStore:
    return MirrorStore(tmp_path / "state")


def test_full_apply_writes_complete_version_and_active_json(store: MirrorStore) -> None:
    result = _apply(store, "V1.0", {"docs/a.md": b"a", "知识库/网络/板卡.md": b"board"})

    assert result.applied is True  # type: ignore[attr-defined]
    assert result.version == "V1.0"  # type: ignore[attr-defined]
    assert (store.versions_dir / "V1.0" / "docs" / "a.md").read_bytes() == b"a"
    active = store.active()
    assert active is not None
    assert active.version == "V1.0"
    document = json.loads((store.mirror_dir / "active.json").read_text(encoding="utf-8"))
    assert set(document) == {"version", "generation"}
    assert document["version"] == "V1.0"
    assert document["generation"] == active.generation


def test_delta_apply_updates_adds_and_deletes_in_mirror(store: MirrorStore) -> None:
    _apply(store, "V1.0", {"docs/a.md": b"a0", "docs/c.md": b"c0"})

    result = _apply(
        store,
        "V1.1",
        {"docs/a.md": b"a1", "docs/b.md": b"b1"},
        from_version="V1.0",
        changes=[("docs/a.md", "modify"), ("docs/b.md", "add"), ("docs/c.md", "delete")],
    )

    assert result.mode == "delta"  # type: ignore[attr-defined]
    assert (store.versions_dir / "V1.1" / "docs" / "a.md").read_bytes() == b"a1"
    assert (store.versions_dir / "V1.1" / "docs" / "b.md").read_bytes() == b"b1"
    assert not (store.versions_dir / "V1.1" / "docs" / "c.md").exists()
    assert store.active() is not None
    assert store.active().version == "V1.1"  # type: ignore[union-attr]
    # 旧版本保留，供失败回退与「上一版」使用。
    assert (store.versions_dir / "V1.0" / "docs" / "a.md").read_bytes() == b"a0"


def test_full_apply_replaces_entire_mirror(store: MirrorStore) -> None:
    _apply(store, "V1.0", {"docs/a.md": b"a0", "docs/b.md": b"b0"})

    _apply(store, "V1.1", {"docs/c.md": b"c1"})

    root = store.versions_dir / "V1.1"
    assert (root / "docs" / "c.md").read_bytes() == b"c1"
    assert not (root / "docs" / "a.md").exists()
    assert not (root / "docs" / "b.md").exists()


def test_bad_package_hash_leaves_old_mirror_and_index_untouched(
    store: MirrorStore, tmp_path: Path
) -> None:
    _apply(store, "V1.0", {"docs/a.md": b"a0"})
    before_active = _active_bytes(store)
    before_tree = _tree_digest(store.versions_dir / "V1.0")

    database = Database(
        path=tmp_path / "state" / "index.db",
        migrations_dir=default_migrations_dir("client_knowledge"),
    )
    index = KnowledgeIndex(database)
    index.migrate()
    index.rebuild([IndexDocument("center", "docs/a.md", b"a0", "t")])
    before_index = _checkpoint_index(database)

    payload = _bundle(
        "V1.1", {"docs/a.md": b"a1"}, from_version="V1.0", changes=[("docs/a.md", "modify")]
    )
    with pytest.raises(CogLinkError) as raised:
        store.apply_bundle(
            payload,
            expected_from="V1.0",
            expected_to="V1.1",
            expected_bundle_md5="0" * 32,
        )

    assert raised.value.code is ErrorCode.E_KB_HASH_MISMATCH
    assert _active_bytes(store) == before_active
    assert _tree_digest(store.versions_dir / "V1.0") == before_tree
    assert not (store.versions_dir / "V1.1").exists()
    assert _checkpoint_index(database) == before_index
    assert store.active() is not None
    assert store.active().version == "V1.0"  # type: ignore[union-attr]


def test_single_file_hash_mismatch_is_not_partially_switched(store: MirrorStore) -> None:
    _apply(store, "V1.0", {"docs/a.md": b"a0", "docs/b.md": b"b0"})
    before_active = _active_bytes(store)
    before_tree = _tree_digest(store.versions_dir / "V1.0")

    payload = _bundle(
        "V1.1",
        {"docs/a.md": b"a1", "docs/b.md": b"b1"},
        from_version="V1.0",
        changes=[("docs/a.md", "modify"), ("docs/b.md", "modify")],
    )
    # 保持长度不变，专门触发单文件 MD5 分支（file_size 分支另有用例覆盖）。
    payload = _rewrite(payload, "files/docs/b.md", b"bX")

    with pytest.raises(CogLinkError) as raised:
        store.apply_bundle(payload, expected_from="V1.0", expected_to="V1.1")

    assert raised.value.code is ErrorCode.E_KB_HASH_MISMATCH
    assert raised.value.details is not None
    assert raised.value.details["reason"] == "file_md5"
    assert _active_bytes(store) == before_active
    assert _tree_digest(store.versions_dir / "V1.0") == before_tree
    assert not (store.versions_dir / "V1.1").exists()


def test_apply_bundle_file_package_hash_mismatch_is_not_switched(
    store: MirrorStore, tmp_path: Path
) -> None:
    _apply(store, "V1.0", {"docs/a.md": b"a0"})
    before_active = _active_bytes(store)
    before_tree = _tree_digest(store.versions_dir / "V1.0")

    path = tmp_path / "bundle.zip"
    path.write_bytes(
        _bundle(
            "V1.1",
            {"docs/a.md": b"a1"},
            from_version="V1.0",
            changes=[("docs/a.md", "modify")],
        )
    )

    with pytest.raises(CogLinkError) as raised:
        store.apply_bundle_file(
            path,
            expected_from="V1.0",
            expected_to="V1.1",
            expected_bundle_md5="0" * 32,
        )

    assert raised.value.code is ErrorCode.E_KB_HASH_MISMATCH
    assert raised.value.details is not None
    assert raised.value.details["reason"] == "package_md5"
    assert _active_bytes(store) == before_active
    assert _tree_digest(store.versions_dir / "V1.0") == before_tree
    assert not (store.versions_dir / "V1.1").exists()


def test_apply_bundle_file_single_file_hash_mismatch_is_not_switched(
    store: MirrorStore, tmp_path: Path
) -> None:
    _apply(store, "V1.0", {"docs/a.md": b"a0", "docs/b.md": b"b0"})
    before_active = _active_bytes(store)
    before_tree = _tree_digest(store.versions_dir / "V1.0")

    payload = _bundle(
        "V1.1",
        {"docs/a.md": b"a1", "docs/b.md": b"b1"},
        from_version="V1.0",
        changes=[("docs/a.md", "modify"), ("docs/b.md", "modify")],
    )
    path = tmp_path / "bundle.zip"
    path.write_bytes(_rewrite(payload, "files/docs/b.md", b"bX"))

    with pytest.raises(CogLinkError) as raised:
        store.apply_bundle_file(path, expected_from="V1.0", expected_to="V1.1")

    assert raised.value.code is ErrorCode.E_KB_HASH_MISMATCH
    assert raised.value.details is not None
    assert raised.value.details["reason"] == "file_md5"
    assert _active_bytes(store) == before_active
    assert _tree_digest(store.versions_dir / "V1.0") == before_tree
    assert not (store.versions_dir / "V1.1").exists()


def test_bundle_path_traversal_is_rejected_before_switch(store: MirrorStore) -> None:
    _apply(store, "V1.0", {"docs/a.md": b"a0"})
    before_active = _active_bytes(store)

    payload = _bundle("V1.1", {"../evil.md": b"evil"})

    with pytest.raises(CogLinkError) as raised:
        store.apply_bundle(payload, expected_from=None, expected_to="V1.1")

    assert raised.value.code is ErrorCode.E_INVALID_PATH
    assert _active_bytes(store) == before_active
    assert not (store.versions_dir / "V1.1").exists()


def test_oversized_single_file_is_rejected(tmp_path: Path) -> None:
    store = MirrorStore(tmp_path / "state", max_file_mb=1)
    _apply(store, "V1.0", {"docs/a.md": b"a0"})
    before_active = _active_bytes(store)

    with pytest.raises(CogLinkError) as raised:
        store.apply_bundle(
            _bundle("V1.1", {"docs/big.md": b"x" * (1024 * 1024 + 1)}),
            expected_from=None,
            expected_to="V1.1",
        )

    assert raised.value.code is ErrorCode.E_PAYLOAD_TOO_LARGE
    assert raised.value.details is not None
    assert raised.value.details["reason"] == "file_size"
    assert _active_bytes(store) == before_active


def test_active_recovers_to_latest_complete_version(store: MirrorStore) -> None:
    _apply(store, "V1.0", {"docs/a.md": b"a0"})
    (store.mirror_dir / "active.json").write_text(
        json.dumps({"version": "V9.9", "generation": "missing"}), encoding="utf-8"
    )

    active = store.active()

    assert active is not None
    assert active.version == "V1.0"
    rewritten = json.loads((store.mirror_dir / "active.json").read_text(encoding="utf-8"))
    assert rewritten["version"] == "V1.0"


def test_incomplete_active_version_falls_back_to_previous(store: MirrorStore) -> None:
    _apply(store, "V1.0", {"docs/a.md": b"a0"})
    _apply(
        store, "V1.1", {"docs/a.md": b"a1"}, from_version="V1.0", changes=[("docs/a.md", "modify")]
    )

    marker = store.versions_dir / "V1.1" / ".coglink-manifest.json"
    marker.unlink()

    active = store.active()

    assert active is not None
    assert active.version == "V1.0"


def test_cleanup_keeps_active_and_previous_only(store: MirrorStore) -> None:
    _apply(store, "V1.0", {"docs/a.md": b"a0"})
    _apply(
        store, "V1.1", {"docs/a.md": b"a1"}, from_version="V1.0", changes=[("docs/a.md", "modify")]
    )
    _apply(
        store, "V1.2", {"docs/a.md": b"a2"}, from_version="V1.1", changes=[("docs/a.md", "modify")]
    )

    versions = sorted(path.name for path in store.versions_dir.iterdir() if path.is_dir())
    assert versions == ["V1.1", "V1.2"]


def test_read_active_file_rejects_escape(store: MirrorStore) -> None:
    _apply(store, "V1.0", {"docs/a.md": b"a0"})

    with pytest.raises(CogLinkError) as raised:
        store.read_active_file("../secret")

    assert raised.value.code is ErrorCode.E_INVALID_PATH


def test_empty_store_has_no_active_and_reads_nothing(tmp_path: Path) -> None:
    store = MirrorStore(tmp_path / "state")

    assert store.active() is None
    assert store.active_version() is None
    assert store.read_active_file("any.md") is None
    assert list(store.iter_active_files()) == []


def test_applying_same_version_and_manifest_is_idempotent(store: MirrorStore) -> None:
    payload = _bundle("V1.0", {"docs/a.md": b"a0"})
    first = store.apply_bundle(payload, expected_from=None, expected_to="V1.0")
    second = store.apply_bundle(payload, expected_from=None, expected_to="V1.0")

    assert first.applied is True
    assert second.applied is False
    assert second.generation == first.generation
    assert second.previous_version is None


def test_delta_without_base_is_rejected(store: MirrorStore) -> None:
    _apply(store, "V1.0", {"docs/a.md": b"a0"})

    payload = _bundle(
        "V1.1",
        {"docs/a.md": b"a1"},
        from_version="V0.9",
        changes=[("docs/a.md", "modify")],
    )
    with pytest.raises(CogLinkError) as raised:
        store.apply_bundle(payload, expected_from="V0.9", expected_to="V1.1")

    assert raised.value.code is ErrorCode.E_KB_VERSION_NOT_FOUND
    assert raised.value.details is not None
    assert raised.value.details["reason"] == "base_missing"


def test_same_version_with_different_manifest_is_rejected(store: MirrorStore) -> None:
    _apply(store, "V1.0", {"docs/a.md": b"a0"})
    _apply(
        store,
        "V1.1",
        {"docs/a.md": b"a1"},
        from_version="V1.0",
        changes=[("docs/a.md", "modify")],
    )

    conflicting = _bundle("V1.1", {"docs/a.md": b"different"})
    with pytest.raises(CogLinkError) as raised:
        store.apply_bundle(conflicting, expected_from=None, expected_to="V1.1")

    assert raised.value.code is ErrorCode.E_KB_HASH_MISMATCH
    assert raised.value.details is not None
    assert raised.value.details["reason"] == "version_conflict"


def test_incomplete_target_directory_is_replaced(store: MirrorStore) -> None:
    _apply(store, "V1.0", {"docs/a.md": b"a0"})
    leftover = store.versions_dir / "V1.1"
    leftover.mkdir()
    (leftover / "junk.md").write_text("junk", encoding="utf-8")

    result = _apply(store, "V1.1", {"docs/a.md": b"a1"})

    assert result.applied is True  # type: ignore[attr-defined]
    assert not (store.versions_dir / "V1.1" / "junk.md").exists()
    assert (store.versions_dir / "V1.1" / "docs" / "a.md").read_bytes() == b"a1"


@pytest.mark.parametrize(
    "document",
    [
        "{not json",
        "[]",
        '{"version": "V1.0"}',
        '{"version": "not-a-version", "generation": "g"}',
    ],
)
def test_corrupt_active_document_falls_back(store: MirrorStore, document: str) -> None:
    _apply(store, "V1.0", {"docs/a.md": b"a0"})
    (store.mirror_dir / "active.json").write_text(document, encoding="utf-8")

    active = store.active()

    assert active is not None
    assert active.version == "V1.0"


@pytest.mark.parametrize(
    "metadata",
    [
        "{not json",
        "[]",
        '{"version": "V9.9", "manifest_md5": "m", "generation": "g", "files": []}',
        '{"version": "V1.0", "manifest_md5": "m", "generation": "g", "files": "bad"}',
        '{"version": "V1.0", "manifest_md5": "m", "generation": "g", "files": ["bad"]}',
        (
            '{"version": "V1.0", "manifest_md5": "m", "generation": "g",'
            ' "files": [{"path": "../x", "md5": "m", "size": 1}]}'
        ),
    ],
)
def test_corrupt_version_metadata_cannot_be_active(store: MirrorStore, metadata: str) -> None:
    _apply(store, "V1.0", {"docs/a.md": b"a0"})
    (store.versions_dir / "V1.0" / ".coglink-manifest.json").write_text(metadata, encoding="utf-8")

    assert store.active() is None


def test_cleanup_ignores_non_version_directories(store: MirrorStore) -> None:
    _apply(store, "V1.0", {"docs/a.md": b"a0"})
    (store.versions_dir / "not-a-version").mkdir()

    _apply(
        store, "V1.1", {"docs/a.md": b"a1"}, from_version="V1.0", changes=[("docs/a.md", "modify")]
    )

    assert (store.versions_dir / "not-a-version").is_dir()


def test_active_version_and_read_active_file(store: MirrorStore) -> None:
    _apply(store, "V1.0", {"docs/a.md": b"a0"})

    assert store.active_version() == "V1.0"
    assert store.read_active_file("docs/a.md") == b"a0"
    assert store.read_active_file("docs/missing.md") is None


def test_sync_download_never_writes_workspace_and_search_reports_conflict(
    store: MirrorStore, tmp_path: Path
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    local_file = workspace / "notes" / "板卡.md"
    local_file.parent.mkdir()
    local_content = "---\ntitle: 本地板卡\ntags: [本地]\n---\n本地记录的板卡\n".encode()
    local_file.write_bytes(local_content)
    before_md5 = _md5(local_file.read_bytes())

    center_content = "---\ntitle: 中心板卡\ntags: [中心]\n---\n中心记录的板卡\n".encode()
    _apply(store, "V1.0", {"notes/板卡.md": center_content})

    assert local_file.read_bytes() == local_content
    assert _md5(local_file.read_bytes()) == before_md5

    database = Database(
        path=tmp_path / "state" / "index.db",
        migrations_dir=default_migrations_dir("client_knowledge"),
    )
    index = KnowledgeIndex(database)
    index.migrate()
    scanned = scan_workspace(workspace)
    documents = [
        IndexDocument("local", item.path, read_workspace_bytes(workspace, item.path), item.mtime)
        for item in scanned.files
    ]
    documents.extend(
        IndexDocument("center", item.path, item.content, item.mtime)
        for item in store.iter_active_files()
    )
    index.rebuild(documents)

    result = index.search("板卡", limit=10)

    assert result.total == 2
    assert [hit.origin for hit in result.hits] == ["local", "center"]
    assert all(hit.conflict for hit in result.hits)
    assert all(hit.path == "notes/板卡.md" for hit in result.hits)


def test_delete_only_affects_mirror_not_workspace(store: MirrorStore, tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    local = workspace / "docs" / "c.md"
    local.parent.mkdir()
    local.write_text("本地内容", encoding="utf-8")
    before = local.read_bytes()

    _apply(store, "V1.0", {"docs/c.md": b"c0"})
    _apply(
        store,
        "V1.1",
        {},
        from_version="V1.0",
        changes=[("docs/c.md", "delete")],
    )

    assert not (store.versions_dir / "V1.1" / "docs" / "c.md").exists()
    assert local.read_bytes() == before


def test_index_rebuild_from_local_body_only_does_not_need_network(
    store: MirrorStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _apply(store, "V1.0", {"docs/a.md": b"board"})

    def explode(*args: object, **kwargs: object) -> None:
        raise AssertionError("镜像与索引不得联网")

    monkeypatch.setattr(socket, "socket", explode)
    monkeypatch.setattr(socket, "create_connection", explode)

    database = Database(
        path=tmp_path / "state" / "index.db",
        migrations_dir=default_migrations_dir("client_knowledge"),
    )
    index = KnowledgeIndex(database)
    index.migrate()
    index.rebuild(
        [
            IndexDocument("center", item.path, item.content, item.mtime)
            for item in store.iter_active_files()
        ]
    )
    assert index.search("board").total == 1
