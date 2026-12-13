"""P3-05：增量包、full 降级与哈希/安全校验（KB-006~010、SEC-006）。

按 `specs/R3-P3.md` §2 注 2/注 7 与 §4.3，本文件在**服务层**判定：
`BundleService` 负责生成包并校验包，P3-09 才把校验通过的结果原子切换到受管镜像。
因此 KB-008/009 的「旧镜像仍可用」在这里用「校验失败前不产生任何可切换结果」判定。
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import random
import sqlite3
import subprocess
import sys
import warnings
import zipfile
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from coglink.center.app import create_app
from coglink.center.knowledge import bundle as bundle_module
from coglink.center.knowledge.bundle import (
    BuiltBundle,
    BundleService,
    VerifiedBundle,
    verify_bundle,
)
from coglink.center.knowledge.draft import DraftService
from coglink.center.knowledge.release import ReleaseRecord, ReleaseService
from coglink.center.knowledge.submission import SubmissionChange, SubmissionService
from coglink.center.knowledge.sync import NodeSyncService
from coglink.center.runtime import CenterRuntime
from coglink.client.kb_tools import KbTools
from coglink.client.sync_tools import SyncTools
from coglink.common.config import CenterConfig
from coglink.common.db import Database, SingleWriter, default_migrations_dir
from coglink.common.errors import CogLinkError
from coglink.kb.index import KnowledgeIndex
from coglink.kb.mirror import MirrorStore
from coglink.kb.workspace import document_id
from coglink.protocol.errors import ErrorCode
from coglink.protocol.routes import CLIENT_NODE_HEADER, KB_SUBMISSIONS_PATH

_BASE_FILES: tuple[tuple[str, bytes], ...] = (
    ("docs/a.md", b"a0"),
    ("docs/b.md", b"b0"),
    ("docs/c.md", b"c0"),
    ("docs/d.md", b"d0"),
    ("docs/e.md", b"e0"),
    ("docs/f.md", b"f0"),
)


@dataclass(frozen=True, slots=True)
class Kb:
    db: Database
    release: ReleaseService
    draft: DraftService
    sync: NodeSyncService
    bundle: BundleService

    def with_bundle(
        self,
        *,
        max_bundle_mb: int = 200,
        max_files: int = 100,
        max_unpacked_bytes: int | None = None,
    ) -> BundleService:
        return BundleService(
            self.release,
            self.sync,
            max_bundle_mb=max_bundle_mb,
            max_files=max_files,
            max_unpacked_bytes=max_unpacked_bytes,
        )


@pytest.fixture
async def kb(tmp_path: Path) -> AsyncIterator[Kb]:
    database = Database(
        path=tmp_path / "knowledge.db",
        migrations_dir=default_migrations_dir("center_knowledge"),
    )
    database.migrate()
    writer = SingleWriter(database, name="kb-flow-test")
    await writer.start()
    release = ReleaseService(writer)
    draft = DraftService(writer, release)
    sync = NodeSyncService(writer)
    bundle = BundleService(release, sync, max_bundle_mb=200, max_files=100)
    try:
        await _publish(release, draft, _BASE_FILES, summary="V1.0")
        yield Kb(db=database, release=release, draft=draft, sync=sync, bundle=bundle)
    finally:
        await writer.close()


async def _publish(
    release: ReleaseService,
    draft: DraftService,
    changes: Sequence[tuple[str, bytes | None]],
    *,
    summary: str,
) -> ReleaseRecord:
    current = await draft.get_draft()
    revision = current.revision
    for path, content in changes:
        if content is None:
            current = await draft.delete_file(
                path=path,
                expected_revision=revision,
                updated_by="fixture-admin",
            )
        else:
            current = await draft.put_file(
                path=path,
                content=content,
                expected_revision=revision,
                updated_by="fixture-admin",
            )
        revision = current.revision
    return await release.publish(summary=summary, created_by="fixture-admin")


async def _publish_v1_1(kb: Kb) -> ReleaseRecord:
    """V1.0 → V1.1：修改 1、删除 1、新增 1；目标 6 个文件，变更占比 50%。"""
    return await _publish(
        kb.release,
        kb.draft,
        [("docs/b.md", b"b1"), ("docs/f.md", None), ("docs/g.md", b"g1")],
        summary="V1.1",
    )


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _read_zip(payload: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _write_zip(entries: dict[str, bytes], *, mode: int = 0o644) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = mode << 16
            archive.writestr(info, content)
    return buffer.getvalue()


def _rewrite_zip(payload: bytes, overrides: dict[str, bytes]) -> bytes:
    entries = _read_zip(payload)
    entries.update(overrides)
    return _write_zip(entries)


def _json_bytes(payload: object) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _manifest_bytes(
    version: str,
    rows: Sequence[dict[str, object]],
    *,
    declared_md5: str | None = None,
) -> tuple[bytes, str]:
    digest = _md5(_json_bytes(rows))
    document = {
        "version": version,
        "manifest_md5": digest if declared_md5 is None else declared_md5,
        "files": rows,
    }
    return _json_bytes(document), digest


def _changes_bytes(
    *,
    to_version: str,
    manifest_md5: str,
    changes: Sequence[dict[str, object]],
    mode: str = "full",
    from_version: str | None = None,
    declared_md5: str | None = None,
) -> bytes:
    document = {
        "from_version": from_version,
        "to_version": to_version,
        "mode": mode,
        "manifest_md5": manifest_md5 if declared_md5 is None else declared_md5,
        "changes": changes,
    }
    return _json_bytes(document)


def _events(db: Database) -> list[sqlite3.Row]:
    conn = db.connect()
    try:
        return conn.execute(
            "SELECT kind, status, error_code, mode, to_version, bytes, duration_ms"
            " FROM kb_sync_event ORDER BY rowid"
        ).fetchall()
    finally:
        conn.close()


def _apply(
    mirror: dict[str, bytes], changes: Sequence[tuple[str, str]], files: dict[str, bytes]
) -> dict[str, bytes]:
    """按 changes 把校验后的文件应用到镜像（P3-09 之前的等价替身）。"""
    result = dict(mirror)
    for path, action in changes:
        if action == "delete":
            result.pop(path, None)
        else:
            result[path] = files[path]
    return result


async def test_kb_006_delta_bundle_only_contains_changed_files(kb: Kb) -> None:
    """KB-006：只下载新增/修改文件，删除按清单执行。"""
    await _publish_v1_1(kb)

    plan = await kb.bundle.plan("V1.1", "V1.0")
    assert plan.mode == "delta"
    assert [(item.path, item.action) for item in plan.changes] == [
        ("docs/b.md", "modify"),
        ("docs/f.md", "delete"),
        ("docs/g.md", "add"),
    ]

    built = await kb.bundle.build("V1.1", "V1.0")
    assert built.mode == "delta"
    assert built.reason is None
    entries = _read_zip(built.payload)
    assert set(entries) == {
        "manifest.json",
        "changes.json",
        "search-index.json",
        "files/docs/b.md",
        "files/docs/g.md",
    }
    assert entries["files/docs/b.md"] == b"b1"
    assert entries["files/docs/g.md"] == b"g1"

    verified = kb.bundle.verify(
        built.payload,
        expected_from="V1.0",
        expected_to="V1.1",
        expected_bundle_md5=built.bundle_md5,
    )
    assert isinstance(verified, VerifiedBundle)
    assert verified.mode == "delta"
    assert set(verified.files) == {"docs/b.md", "docs/g.md"}
    assert set(verified.index_terms) == set(verified.files)
    assert [(item.path, item.action) for item in verified.changes] == [
        ("docs/b.md", "modify"),
        ("docs/f.md", "delete"),
        ("docs/g.md", "add"),
    ]

    mirror = {path: content for path, content in _BASE_FILES}
    switched = _apply(
        mirror,
        [(item.path, item.action) for item in verified.changes],
        verified.files,
    )
    assert switched == {
        "docs/a.md": b"a0",
        "docs/b.md": b"b1",
        "docs/c.md": b"c0",
        "docs/d.md": b"d0",
        "docs/e.md": b"e0",
        "docs/g.md": b"g1",
    }


async def test_bundle_rejects_search_index_with_wrong_paths(kb: Kb) -> None:
    built = await kb.bundle.build("V1.0", None)
    entries = _read_zip(built.payload)
    index = json.loads(entries["search-index.json"])
    terms = index["entries"]
    terms["docs/other.md"] = terms.pop("docs/a.md")
    entries["search-index.json"] = json.dumps(index).encode()

    with pytest.raises(CogLinkError) as exc:
        verify_bundle(_write_zip(entries), expected_from=None, expected_to="V1.0")
    assert exc.value.details["reason"] == "search_index_entries"


async def test_kb_007_full_fallback_when_base_unavailable(kb: Kb) -> None:
    """KB-007：`from` 不在 `kb_release` → `mode=full`，完整替换镜像。"""
    await _publish_v1_1(kb)

    plan = await kb.bundle.plan("V1.1", "V9.9")
    assert plan.mode == "full"
    assert plan.reason == "base_unavailable"

    built = await kb.bundle.build("V1.1", "V9.9")
    assert isinstance(built, BuiltBundle)
    assert built.mode == "full"
    assert built.reason == "base_unavailable"
    assert built.changed_files == 6
    entries = _read_zip(built.payload)
    assert set(entries) == {
        "manifest.json",
        "changes.json",
        "search-index.json",
        "files/docs/a.md",
        "files/docs/b.md",
        "files/docs/c.md",
        "files/docs/d.md",
        "files/docs/e.md",
        "files/docs/g.md",
    }
    changes = json.loads(entries["changes.json"])
    assert changes["mode"] == "full"
    assert {item["action"] for item in changes["changes"]} == {"add"}

    verified = kb.bundle.verify(
        built.payload,
        expected_from="V9.9",
        expected_to="V1.1",
        expected_bundle_md5=built.bundle_md5,
    )
    assert set(verified.files) == {
        "docs/a.md",
        "docs/b.md",
        "docs/c.md",
        "docs/d.md",
        "docs/e.md",
        "docs/g.md",
    }
    # full 是完整替换：旧镜像里不存在于新清单的文件也必须消失。
    switched = dict(verified.files)
    assert "docs/f.md" not in switched


async def test_full_fallback_when_delta_exceeds_half(kb: Kb) -> None:
    """注 7 第二条：delta 变更文件数 > 目标文件数 50% → `mode=full`。"""
    await _publish(
        kb.release,
        kb.draft,
        [
            ("docs/a.md", b"a1"),
            ("docs/c.md", b"c1"),
            ("docs/d.md", b"d1"),
            ("docs/e.md", b"e1"),
        ],
        summary="V1.1",
    )

    plan = await kb.bundle.plan("V1.1", "V1.0")
    assert plan.mode == "full"
    assert plan.reason == "delta_too_large"
    built = await kb.bundle.build("V1.1", "V1.0")
    assert built.mode == "full"
    assert built.reason == "delta_too_large"


async def test_full_fallback_when_delta_bundle_exceeds_limit(kb: Kb) -> None:
    """注 7 第三条：delta 包 > `max_bundle_mb` → 重建完整包并标 `mode=full`。"""
    big = random.Random(7).randbytes(1_500_000)
    await _publish(kb.release, kb.draft, [("docs/a.md", big)], summary="V1.1")

    small = kb.with_bundle(max_bundle_mb=1)
    built = await small.build("V1.1", "V1.0")
    assert built.mode == "full"
    assert built.reason == "bundle_too_large"
    entries = _read_zip(built.payload)
    assert "files/docs/a.md" in entries
    assert entries["files/docs/a.md"] == big


async def test_kb_008_package_hash_mismatch_rejects_activation(kb: Kb) -> None:
    """KB-008：包 MD5 不符 → `E_KB_HASH_MISMATCH`，不产生可切换结果，旧镜像不变。"""
    await _publish_v1_1(kb)
    built = await kb.bundle.build("V1.1", "V1.0")
    mirror_before = {path: content for path, content in _BASE_FILES}

    with pytest.raises(CogLinkError) as caught:
        await kb.bundle.verify_download(
            node_id="node-home",
            request_id="req-kb-008",
            payload=built.payload,
            expected_from="V1.0",
            expected_to="V1.1",
            expected_bundle_md5="0" * 32,
        )

    assert caught.value.code is ErrorCode.E_KB_HASH_MISMATCH
    assert caught.value.details is not None
    assert caught.value.details["reason"] == "package_md5"
    assert mirror_before == {path: content for path, content in _BASE_FILES}

    events = _events(kb.db)
    assert [(row["kind"], row["status"], row["error_code"]) for row in events] == [
        ("download", "failed", "E_KB_HASH_MISMATCH")
    ]


async def test_kb_009_single_file_hash_mismatch_does_not_partially_switch(kb: Kb) -> None:
    """KB-009：单个文件哈希错误 → 拒绝整包，不得部分切换。"""
    built = await kb.bundle.build("V1.0", None)
    # 保持字节数不变，直接命中单文件哈希分支（长度分支另有 file_size 用例）。
    tampered = _rewrite_zip(built.payload, {"files/docs/a.md": b"XX"})

    with pytest.raises(CogLinkError) as caught:
        await kb.bundle.verify_download(
            node_id="node-home",
            request_id="req-kb-009",
            payload=tampered,
            expected_from=None,
            expected_to="V1.0",
            expected_bundle_md5=_md5(tampered),
        )

    assert caught.value.code is ErrorCode.E_KB_HASH_MISMATCH
    assert caught.value.details is not None
    assert caught.value.details["reason"] == "file_md5"
    # 校验只返回完整结果或抛错，不存在「切换了一半」的中间态。
    assert _events(kb.db)[0]["status"] == "failed"


async def test_kb_010_zip_path_traversal_is_rejected_and_recorded(kb: Kb) -> None:
    """KB-010：zip 路径穿越 → 拒绝整包并写 `kb_sync_event` 安全告警。"""
    payload = _write_zip(
        {
            "manifest.json": b"{}",
            "changes.json": b"{}",
            "files/../escape.md": b"escape",
        }
    )

    with pytest.raises(CogLinkError) as caught:
        await kb.bundle.verify_download(
            node_id="node-home",
            request_id="req-kb-010",
            payload=payload,
            expected_from="V1.0",
            expected_to="V1.1",
            expected_bundle_md5=_md5(payload),
        )

    assert caught.value.code is ErrorCode.E_INVALID_PATH
    assert caught.value.details is not None
    assert caught.value.details["reason"] == "traversal"
    events = _events(kb.db)
    assert len(events) == 1
    assert events[0]["status"] == "failed"
    assert events[0]["error_code"] == "E_INVALID_PATH"


@pytest.mark.parametrize(
    ("entries", "reason"),
    [
        ({"files//etc/passwd": b"x"}, "absolute"),
        ({"files/docs/../../x.md": b"x"}, "traversal"),
        ({"files/a\\b.md": b"x"}, "backslash"),
    ],
)
def test_sec_006_path_reasons_are_distinct(entries: dict[str, bytes], reason: str) -> None:
    """SEC-006：绝对路径、穿越、反斜杠分别用 `details.reason` 细分。"""
    payload = _write_zip({"manifest.json": b"{}", "changes.json": b"{}", **entries})
    with pytest.raises(CogLinkError) as caught:
        verify_bundle(
            payload,
            expected_from=None,
            expected_to="V1.0",
            expected_bundle_md5=_md5(payload),
        )
    assert caught.value.code is ErrorCode.E_INVALID_PATH
    assert caught.value.details is not None
    assert caught.value.details["reason"] == reason


def test_sec_006_manifest_nul_path_is_rejected() -> None:
    """SEC-006：清单里的 NUL 路径 → `E_INVALID_PATH`（Python zipfile 会截断条目名）。"""
    rows = [{"path": "docs/a\x00b.md", "md5": _md5(b"x"), "size": 1}]
    manifest, digest = _manifest_bytes("V1.0", rows)
    changes = _changes_bytes(
        to_version="V1.0",
        manifest_md5=digest,
        changes=[{"path": "docs/a\x00b.md", "action": "add", "md5": _md5(b"x"), "size": 1}],
    )
    payload = _write_zip(
        {
            "manifest.json": manifest,
            "changes.json": changes,
            "files/docs/a": b"x",
        }
    )
    with pytest.raises(CogLinkError) as caught:
        verify_bundle(
            payload,
            expected_from=None,
            expected_to="V1.0",
            expected_bundle_md5=_md5(payload),
        )
    assert caught.value.code is ErrorCode.E_INVALID_PATH
    assert caught.value.details is not None
    assert caught.value.details["reason"] == "nul"


def test_sec_006_duplicate_zip_entry_is_rejected() -> None:
    """SEC-006：重复路径 → `E_INVALID_PATH`，reason=duplicate。"""
    buffer = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("manifest.json", b"{}")
            archive.writestr("changes.json", b"{}")
            archive.writestr("files/docs/a.md", b"one")
            archive.writestr("files/docs/a.md", b"two")
    payload = buffer.getvalue()
    with pytest.raises(CogLinkError) as caught:
        verify_bundle(
            payload,
            expected_from=None,
            expected_to="V1.0",
            expected_bundle_md5=_md5(payload),
        )
    assert caught.value.code is ErrorCode.E_INVALID_PATH
    assert caught.value.details is not None
    assert caught.value.details["reason"] == "duplicate"


def test_verify_rejects_non_zip_payload() -> None:
    payload = b"not a zip at all"
    with pytest.raises(CogLinkError) as caught:
        verify_bundle(
            payload,
            expected_from=None,
            expected_to="V1.0",
            expected_bundle_md5=_md5(payload),
        )
    assert caught.value.code is ErrorCode.E_KB_HASH_MISMATCH
    assert caught.value.details is not None
    assert caught.value.details["reason"] == "zip_corrupt"


def test_verify_rejects_missing_metadata_and_unexpected_entries() -> None:
    missing = _write_zip({"files/docs/a.md": b"a"})
    with pytest.raises(CogLinkError) as caught:
        verify_bundle(
            missing,
            expected_from=None,
            expected_to="V1.0",
            expected_bundle_md5=_md5(missing),
        )
    assert caught.value.code is ErrorCode.E_KB_HASH_MISMATCH
    assert caught.value.details is not None
    assert caught.value.details["reason"] == "missing_metadata"

    unexpected = _write_zip({"manifest.json": b"{}", "changes.json": b"{}", "other.txt": b"x"})
    with pytest.raises(CogLinkError) as caught:
        verify_bundle(
            unexpected,
            expected_from=None,
            expected_to="V1.0",
            expected_bundle_md5=_md5(unexpected),
        )
    assert caught.value.code is ErrorCode.E_INVALID_PATH
    assert caught.value.details is not None
    assert caught.value.details["reason"] == "unexpected_entry"


def test_verify_rejects_symlink_entry() -> None:
    payload = _write_zip(
        {
            "manifest.json": b"{}",
            "changes.json": b"{}",
            "files/docs/a.md": b"a",
        },
        mode=0o120777,
    )
    with pytest.raises(CogLinkError) as caught:
        verify_bundle(
            payload,
            expected_from=None,
            expected_to="V1.0",
            expected_bundle_md5=_md5(payload),
        )
    assert caught.value.code is ErrorCode.E_INVALID_PATH
    assert caught.value.details is not None
    assert caught.value.details["reason"] == "symlink"


def test_verify_rejects_malformed_manifest_and_changes_json() -> None:
    manifest = _write_zip({"manifest.json": b"[]", "changes.json": b"{}"})
    with pytest.raises(CogLinkError) as caught:
        verify_bundle(
            manifest,
            expected_from=None,
            expected_to="V1.0",
            expected_bundle_md5=_md5(manifest),
        )
    assert caught.value.details is not None
    assert caught.value.details["reason"] == "manifest_json"

    rows = [{"path": "docs/a.md", "md5": _md5(b"a"), "size": 1}]
    good_manifest, digest = _manifest_bytes("V1.0", rows)
    bad_changes = _write_zip(
        {"manifest.json": good_manifest, "changes.json": b"[]", "files/docs/a.md": b"a"}
    )
    with pytest.raises(CogLinkError) as caught:
        verify_bundle(
            bad_changes,
            expected_from=None,
            expected_to="V1.0",
            expected_bundle_md5=_md5(bad_changes),
        )
    assert caught.value.details is not None
    assert caught.value.details["reason"] == "changes_json"


def test_verify_rejects_manifest_hash_mismatch() -> None:
    rows = [{"path": "docs/a.md", "md5": _md5(b"a"), "size": 1}]
    manifest, _ = _manifest_bytes("V1.0", rows, declared_md5="0" * 32)
    payload = _write_zip(
        {"manifest.json": manifest, "changes.json": b"{}", "files/docs/a.md": b"a"}
    )
    with pytest.raises(CogLinkError) as caught:
        verify_bundle(
            payload,
            expected_from=None,
            expected_to="V1.0",
            expected_bundle_md5=_md5(payload),
        )
    assert caught.value.code is ErrorCode.E_KB_HASH_MISMATCH
    assert caught.value.details is not None
    assert caught.value.details["reason"] == "manifest_md5"


def test_verify_rejects_changes_manifest_mismatch() -> None:
    rows = [{"path": "docs/a.md", "md5": _md5(b"a"), "size": 1}]
    manifest, digest = _manifest_bytes("V1.0", rows)
    changes = _changes_bytes(
        to_version="V1.0",
        manifest_md5=digest,
        changes=[{"path": "docs/a.md", "action": "add", "md5": "0" * 32, "size": 1}],
    )
    payload = _write_zip(
        {"manifest.json": manifest, "changes.json": changes, "files/docs/a.md": b"a"}
    )
    with pytest.raises(CogLinkError) as caught:
        verify_bundle(
            payload,
            expected_from=None,
            expected_to="V1.0",
            expected_bundle_md5=_md5(payload),
        )
    assert caught.value.code is ErrorCode.E_KB_HASH_MISMATCH
    assert caught.value.details is not None
    assert caught.value.details["reason"] == "changes_mismatch"


async def test_verify_rejects_wrong_expected_versions(kb: Kb) -> None:
    await _publish_v1_1(kb)
    built = await kb.bundle.build("V1.1", "V1.0")

    with pytest.raises(CogLinkError) as caught:
        kb.bundle.verify(
            built.payload,
            expected_from="V9.9",
            expected_to="V1.1",
            expected_bundle_md5=built.bundle_md5,
        )
    assert caught.value.details is not None
    assert caught.value.details["reason"] == "from_version"

    with pytest.raises(CogLinkError) as caught:
        kb.bundle.verify(
            built.payload,
            expected_from="V1.0",
            expected_to="V9.9",
            expected_bundle_md5=built.bundle_md5,
        )
    assert caught.value.details is not None
    assert caught.value.details["reason"] == "to_version"


async def test_verify_rejects_file_size_mismatch(kb: Kb) -> None:
    built = await kb.bundle.build("V1.0", None)
    tampered = _rewrite_zip(built.payload, {"files/docs/a.md": b"x"})
    with pytest.raises(CogLinkError) as caught:
        kb.bundle.verify(
            tampered,
            expected_from=None,
            expected_to="V1.0",
            expected_bundle_md5=_md5(tampered),
        )
    assert caught.value.code is ErrorCode.E_KB_HASH_MISMATCH
    assert caught.value.details is not None
    assert caught.value.details["reason"] == "file_size"


def test_verify_rejects_duplicate_manifest_path() -> None:
    rows = [
        {"path": "docs/a.md", "md5": _md5(b"a"), "size": 1},
        {"path": "docs/a.md", "md5": _md5(b"a"), "size": 1},
    ]
    manifest, _ = _manifest_bytes("V1.0", rows)
    payload = _write_zip(
        {"manifest.json": manifest, "changes.json": b"{}", "files/docs/a.md": b"a"}
    )
    with pytest.raises(CogLinkError) as caught:
        verify_bundle(
            payload,
            expected_from=None,
            expected_to="V1.0",
            expected_bundle_md5=_md5(payload),
        )
    assert caught.value.code is ErrorCode.E_INVALID_PATH
    assert caught.value.details is not None
    assert caught.value.details["reason"] == "duplicate"


@pytest.mark.parametrize(
    ("path", "reason"),
    [("", "empty"), ("docs//a.md", "segment"), ("C:/a.md", "absolute")],
)
def test_verify_manifest_path_reasons(path: str, reason: str) -> None:
    rows = [{"path": path, "md5": _md5(b"a"), "size": 1}]
    manifest, _ = _manifest_bytes("V1.0", rows)
    payload = _write_zip(
        {"manifest.json": manifest, "changes.json": b"{}", "files/docs/a.md": b"a"}
    )
    with pytest.raises(CogLinkError) as caught:
        verify_bundle(
            payload,
            expected_from=None,
            expected_to="V1.0",
            expected_bundle_md5=_md5(payload),
        )
    assert caught.value.code is ErrorCode.E_INVALID_PATH
    assert caught.value.details is not None
    assert caught.value.details["reason"] == reason


def test_verify_rejects_full_mode_with_delete_change() -> None:
    rows = [{"path": "docs/a.md", "md5": _md5(b"a"), "size": 1}]
    manifest, digest = _manifest_bytes("V1.0", rows)
    changes = _changes_bytes(
        to_version="V1.0",
        manifest_md5=digest,
        mode="full",
        changes=[
            {"path": "docs/a.md", "action": "add", "md5": _md5(b"a"), "size": 1},
            {"path": "docs/b.md", "action": "delete"},
        ],
    )
    payload = _write_zip(
        {"manifest.json": manifest, "changes.json": changes, "files/docs/a.md": b"a"}
    )
    with pytest.raises(CogLinkError) as caught:
        verify_bundle(
            payload,
            expected_from=None,
            expected_to="V1.0",
            expected_bundle_md5=_md5(payload),
        )
    assert caught.value.code is ErrorCode.E_KB_HASH_MISMATCH
    assert caught.value.details is not None
    assert caught.value.details["reason"] == "changes_mismatch"


async def test_sec_006_file_count_limit(kb: Kb) -> None:
    """SEC-006：文件数超限 → `E_PAYLOAD_TOO_LARGE`，reason=file_count。"""
    built = await kb.bundle.build("V1.0", None)
    service = kb.with_bundle(max_files=2)
    with pytest.raises(CogLinkError) as caught:
        service.verify(
            built.payload,
            expected_from=None,
            expected_to="V1.0",
            expected_bundle_md5=built.bundle_md5,
        )
    assert caught.value.code is ErrorCode.E_PAYLOAD_TOO_LARGE
    assert caught.value.details is not None
    assert caught.value.details["reason"] == "file_count"


async def test_sec_006_unpacked_size_limit(kb: Kb) -> None:
    """SEC-006：解压后大小超限 → `E_PAYLOAD_TOO_LARGE`，reason=unpacked_size。"""
    built = await kb.bundle.build("V1.0", None)
    service = kb.with_bundle(max_unpacked_bytes=8)
    with pytest.raises(CogLinkError) as caught:
        service.verify(
            built.payload,
            expected_from=None,
            expected_to="V1.0",
            expected_bundle_md5=built.bundle_md5,
        )
    assert caught.value.code is ErrorCode.E_PAYLOAD_TOO_LARGE
    assert caught.value.details is not None
    assert caught.value.details["reason"] == "unpacked_size"


async def test_sec_006_package_size_limit(kb: Kb) -> None:
    """SEC-006：压缩包大小超限 → `E_PAYLOAD_TOO_LARGE`，reason=bundle_size。"""
    big = random.Random(11).randbytes(1_400_000)
    await _publish(kb.release, kb.draft, [("docs/a.md", big)], summary="V1.1")
    built = await kb.bundle.build("V1.1", "V1.0")
    service = kb.with_bundle(max_bundle_mb=1)
    with pytest.raises(CogLinkError) as caught:
        service.verify(
            built.payload,
            expected_from="V1.0",
            expected_to="V1.1",
            expected_bundle_md5=built.bundle_md5,
        )
    assert caught.value.code is ErrorCode.E_PAYLOAD_TOO_LARGE
    assert caught.value.details is not None
    assert caught.value.details["reason"] == "bundle_size"


# ============================================================================
# P3-12 / P3-13：`sync_*` 与 `kb_*` 的端到端判定（KB-012~015、KB-022~026）
# ============================================================================


@dataclass(slots=True)
class SyncFlow:
    http: httpx.AsyncClient
    tools: SyncTools
    kb: KbTools
    release: ReleaseService
    draft: DraftService
    submissions: SubmissionService
    workspace: Path
    state_dir: Path
    requests: list[str]


def _sync_center_config(tmp_path: Path) -> CenterConfig:
    secret_key = tmp_path / "etc" / "secret_key"
    secret_key.parent.mkdir(parents=True, exist_ok=True)
    secret_key.write_text("test-secret-key\n", encoding="utf-8")
    return CenterConfig.model_validate(
        {
            "version": 1,
            "server": {"public_url": "https://coglink.test"},
            "storage": {
                "admin_db": (tmp_path / "admin.db").as_posix(),
                "forward_db": (tmp_path / "forward.db").as_posix(),
                "knowledge_db": (tmp_path / "knowledge.db").as_posix(),
                "blob_dir": (tmp_path / "blobs").as_posix(),
            },
            "security": {"secret_key_file": secret_key.as_posix()},
            "logging": {"dir": (tmp_path / "log").as_posix()},
        }
    )


async def _seed_bootstrap(release: ReleaseService, draft: DraftService) -> None:
    await draft.put_file(
        path="docs/a.md",
        content="---\ntitle: A\n---\n\n旧版板卡说明。\n".encode(),
        expected_revision=1,
        updated_by="fixture-admin",
    )
    await release.publish(summary="V1.0", created_by="fixture-admin")


@pytest.fixture
async def sync_flow(
    tmp_path: Path,
    forward_db: Path,
    admin_db: Path,
    creds: dict[str, str],
) -> AsyncIterator[SyncFlow]:
    assert forward_db.exists() and admin_db.exists()
    app = create_app(_sync_center_config(tmp_path))
    async with app.router.lifespan_context(app):
        database = Database(
            path=tmp_path / "knowledge.db",
            migrations_dir=default_migrations_dir("center_knowledge"),
        )
        database.migrate()
        writer = SingleWriter(database, name="kb-flow-sync-publish")
        await writer.start()
        release = ReleaseService(writer)
        draft = DraftService(writer, release)
        await _seed_bootstrap(release, draft)

        requests: list[str] = []
        base_transport = httpx.ASGITransport(app=app)

        class _CountingTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                requests.append(request.url.path)
                return await base_transport.handle_async_request(request)

        async with httpx.AsyncClient(
            transport=_CountingTransport(), base_url="http://center.test"
        ) as http:
            workspace = tmp_path / "workspace"
            workspace.mkdir()
            state_dir = tmp_path / "state"
            tools = SyncTools(
                node_id=creds["client_id"],
                workspace=workspace,
                state_dir=state_dir,
                api_url="http://center.test",
                client_token=creds["client_token"],
                http_client=http,
            )
            kb = KbTools(workspace=workspace, state_dir=state_dir)
            try:
                yield SyncFlow(
                    http=http,
                    tools=tools,
                    kb=kb,
                    release=release,
                    draft=draft,
                    submissions=SubmissionService(writer, release, draft),
                    workspace=workspace,
                    state_dir=state_dir,
                    requests=requests,
                )
            finally:
                await tools.aclose()
        await writer.close()


def _write_workspace(workspace: Path, path: str, text: str) -> None:
    target = workspace / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _tree_hash(root: Path) -> dict[str, str]:
    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): hashlib.md5(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


async def _download_v1(flow: SyncFlow) -> None:
    result = await flow.tools.sync_download()
    assert "error" not in result, result
    assert result["version"] == "V1.0"
    await flow.kb.kb_reindex()


async def test_uploaded_originals_follow_release_to_client(
    sync_flow: SyncFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = "docs/操作指南.md"
    attachment_path = "docs/图示.png"
    text = "---\ntitle: 操作指南\n---\n端子校准\n![图示](图示.png)\n"
    attachment = b"\x89PNG\r\n\x1a\n\x00\xff"
    upload = await sync_flow.http.post(
        KB_SUBMISSIONS_PATH,
        headers={
            CLIENT_NODE_HEADER: sync_flow.tools.node_id,
            "Authorization": f"Bearer {sync_flow.tools.client_token}",
        },
        json={
            "node_id": sync_flow.tools.node_id,
            "changes": [
                {"path": path, "action": "add", "content": text},
                {
                    "path": attachment_path,
                    "action": "add",
                    "content_base64": base64.b64encode(attachment).decode(),
                },
            ],
        },
    )
    assert upload.status_code == 201, upload.text
    originals = sync_flow.state_dir.parent / "kb" / "originals"
    for name, raw in ((path, text.encode()), (attachment_path, attachment)):
        doc_id = hashlib.md5(f"center\x00{name}".encode()).hexdigest()
        assert (originals / doc_id / Path(name).name).read_bytes() == raw

    submission_id = upload.json()["submission_id"]
    await sync_flow.submissions.review(
        submission_id, status="accepted", comment=None, reviewed_by="admin"
    )
    await sync_flow.submissions.apply_to_draft(submission_id, updated_by="admin")
    await sync_flow.release.publish(summary="V1.1", created_by="admin")

    # 更新磁盘上的同路径原文，但保留已发布版本的内容。
    draft = await sync_flow.draft.get_draft()
    await sync_flow.draft.put_file(
        path=path, content=b"unpublished", expected_revision=draft.revision, updated_by="admin"
    )
    doc_id = hashlib.md5(f"center\x00{path}".encode()).hexdigest()
    saved_path = originals / doc_id / Path(path).name
    assert saved_path.read_bytes() == b"unpublished"
    with pytest.raises(CogLinkError) as exc:
        await sync_flow.draft.put_file(
            path=path, content=b"stale", expected_revision=draft.revision, updated_by="admin"
        )
    assert exc.value.code is ErrorCode.E_KB_REVISION_CONFLICT
    assert saved_path.read_bytes() == b"unpublished"

    def refuse_local_rebuild(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Client tried rebuilding the published index from originals")

    monkeypatch.setattr(KnowledgeIndex, "rebuild", refuse_local_rebuild)
    monkeypatch.setattr(KnowledgeIndex, "_prepare", refuse_local_rebuild)
    monkeypatch.setattr(MirrorStore, "iter_active_files", refuse_local_rebuild)
    result = await sync_flow.tools.sync_download()
    assert result.get("version") == "V1.1", result
    requests = sync_flow.requests.copy()
    hits = await sync_flow.kb.kb_search("端子校准")
    assert [row[0] for row in hits["rows"]] == [path]
    assert "text" not in hits
    assert (await sync_flow.kb.kb_read(path))["text"] == text
    assert MirrorStore(sync_flow.state_dir).read_active_file(attachment_path) == attachment
    assert sync_flow.requests == requests

    await sync_flow.release.publish(summary="V1.2", created_by="admin")
    updated = await sync_flow.tools.sync_download()
    assert updated.get("mode") == "delta", updated
    assert (await sync_flow.kb.kb_search("端子校准"))["rows"] == []
    assert (await sync_flow.kb.kb_search("unpublished"))["rows"][0][0] == path
    assert (await sync_flow.kb.kb_search("旧版板卡"))["rows"][0][0] == "docs/a.md"
    assert (await sync_flow.kb.kb_read(path))["text"] == "unpublished"


async def test_submission_restores_originals_when_second_replace_fails(
    sync_flow: SyncFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    originals = sync_flow.state_dir.parent / "kb" / "originals"
    old_path = originals / document_id("center", "docs/a.md") / "a.md"
    old_bytes = old_path.read_bytes()
    new_path = originals / document_id("center", "docs/new.png") / "new.png"
    replace = os.replace

    def fail_second_replace(source: Path, target: Path) -> None:
        if target == new_path:
            assert old_path.read_bytes() == b"amended"
            raise OSError("injected install error")
        replace(source, target)

    monkeypatch.setattr(os, "replace", fail_second_replace)
    with pytest.raises(CogLinkError) as exc:
        await sync_flow.submissions.create(
            node_id=sync_flow.tools.node_id,
            base_version="V1.0",
            summary="atomic originals",
            changes=[
                SubmissionChange("docs/a.md", "modify", b"amended"),
                SubmissionChange("docs/new.png", "add", b"new attachment"),
            ],
        )
    assert exc.value.details["path"] == "docs/new.png"
    assert old_path.read_bytes() == old_bytes
    assert not new_path.exists()
    assert list(originals.rglob(".upload-*")) == []
    page = await sync_flow.submissions.list_submissions(node_id=sync_flow.tools.node_id)
    assert page.submissions == ()


@pytest.mark.parametrize("failure", ["restore", "discard"])
async def test_same_path_retry_after_failed_rollback_survives_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    runtime = CenterRuntime(_sync_center_config(tmp_path))
    release = ReleaseService(runtime.knowledge_writer)
    draft = DraftService(runtime.knowledge_writer, release)
    submissions = SubmissionService(runtime.knowledge_writer, release, draft)
    await runtime.start()
    try:
        await _seed_bootstrap(release, draft)
        originals = tmp_path / "kb" / "originals"
        journals = tmp_path / "kb" / ".original-transactions"
        existing = originals / document_id("center", "docs/a.md") / "a.md"
        added = originals / document_id("center", "docs/new.png") / "new.png"
        previous = existing.read_bytes()
        install = release._install_originals

        def fail_after_install(journal: Path, files: Sequence[tuple[str, bytes]]) -> None:
            install(journal, files)
            raise OSError("injected install failure")

        def fail_rollback(_journal: Path) -> None:
            raise OSError(f"injected {failure} failure")

        async def upload(document: bytes, attachment: bytes) -> None:
            await submissions.create(
                node_id="test-node", base_version="V1.0", summary="upload",
                changes=[SubmissionChange("docs/a.md", "modify", document),
                         SubmissionChange("docs/new.png", "add", attachment)],
            )

        method = "_restore_originals" if failure == "restore" else "_discard_journal"
        with monkeypatch.context() as rollback:
            rollback.setattr(release, method, fail_rollback)
            with monkeypatch.context() as first_attempt:
                first_attempt.setattr(release, "_install_originals", fail_after_install)
                with pytest.raises(OSError, match=f"injected {failure} failure"):
                    await upload(b"aborted", b"aborted attachment")
            assert len(list(journals.glob("pending-*"))) == 1
            with pytest.raises(CogLinkError) as exc:
                await upload(b"blocked", b"blocked attachment")
            assert exc.value.details["reason"] == "original_recovery_failed"
            expected = b"aborted" if failure == "restore" else previous
            assert existing.read_bytes() == expected
            assert added.exists() == (failure == "restore")
            assert (await submissions.list_submissions(node_id="test-node")).submissions == ()

        await upload(b"committed", b"committed attachment")
        assert list(journals.iterdir()) == []
    finally:
        await runtime.close()

    await runtime.start()
    try:
        assert existing.read_bytes() == b"committed"
        assert added.read_bytes() == b"committed attachment"
        assert len((await submissions.list_submissions(node_id="test-node")).submissions) == 1
    finally:
        await runtime.close()


@pytest.mark.parametrize("committed", [False, True])
async def test_center_restart_recovers_original_upload(tmp_path: Path, committed: bool) -> None:
    config = _sync_center_config(tmp_path)
    runtime = CenterRuntime(config)
    await runtime.start()
    try:
        release = ReleaseService(runtime.knowledge_writer)
        draft = DraftService(runtime.knowledge_writer, release)
        await _seed_bootstrap(release, draft)
    finally:
        await runtime.close()

    originals = tmp_path / "kb" / "originals"
    existing = originals / document_id("center", "docs/a.md") / "a.md"
    previous = existing.read_bytes()
    added = originals / document_id("center", "docs/new.png") / "new.png"
    child = """
import asyncio
import os
import sys
from pathlib import Path
from coglink.center.knowledge.draft import DraftService
from coglink.center.knowledge.release import ReleaseService
from coglink.center.knowledge.submission import SubmissionChange, SubmissionService
from coglink.common.db import Database, SingleWriter, default_migrations_dir

class InterruptedRelease(ReleaseService):
    def _install_originals(self, journal, files):
        super()._install_originals(journal, files)
        if sys.argv[2] == 'False':
            os._exit(42)

    def _discard_journal(self, journal):
        os._exit(42)

async def main():
    writer = SingleWriter(Database(Path(sys.argv[1]), default_migrations_dir('center_knowledge')))
    await writer.start()
    release = InterruptedRelease(writer)
    submissions = SubmissionService(writer, release, DraftService(writer, release))
    await submissions.create(
        node_id='test-node', base_version='V1.0', summary='interrupted',
        changes=[SubmissionChange('docs/a.md', 'modify', b'replacement'),
                 SubmissionChange('docs/new.png', 'add', b'attachment')],
    )

asyncio.run(main())
"""
    result = subprocess.run(
        [sys.executable, "-c", child, config.storage.knowledge_db, str(committed)],
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 42, result.stderr.decode()
    assert existing.read_bytes() == b"replacement"
    assert added.read_bytes() == b"attachment"

    for _ in range(2):
        await runtime.start()
        try:
            assert existing.read_bytes() == (b"replacement" if committed else previous)
            if committed:
                assert added.read_bytes() == b"attachment"
            else:
                assert not added.exists()
            assert not list((tmp_path / "kb" / ".original-transactions").iterdir())
            rows = await runtime.knowledge_writer.fetch_all("SELECT * FROM kb_submission")
            assert len(rows) == int(committed)
            markers = await runtime.knowledge_writer.fetch_all(
                "SELECT * FROM kb_original_transaction"
            )
            assert markers == []
        finally:
            await runtime.close()


async def test_search_index_has_separate_bundle_budget(kb: Kb, tmp_path: Path) -> None:
    content = b"calibration " * 8192
    await _publish(kb.release, kb.draft, [("docs/a.md", content)], summary="V1.1")
    legacy = await kb.bundle.build("V1.1", "V1.0", include_index=False)
    indexed = await kb.bundle.build("V1.1", "V1.0")
    original_size = sum(len(data) for data in _read_zip(legacy.payload).values())
    assert len(indexed.payload) > len(legacy.payload)
    assert "search-index.json" not in _read_zip(legacy.payload)

    path = tmp_path / "near-limit.zip"
    path.write_bytes(indexed.payload)
    verified = bundle_module.verify_bundle_file(
        path,
        expected_from="V1.0",
        expected_to="V1.1",
        max_bundle_bytes=len(legacy.payload),
        max_unpacked_bytes=original_size,
    )
    assert "calibration" in verified.index_terms["docs/a.md"].tokens
    with pytest.raises(CogLinkError) as exc:
        bundle_module.verify_bundle_file(
            path,
            expected_from="V1.0",
            expected_to="V1.1",
            max_bundle_bytes=len(legacy.payload),
            max_unpacked_bytes=original_size - 1,
        )
    assert exc.value.details["reason"] == "unpacked_size"


async def test_client_syncs_near_unpacked_limit_without_rebuilding_index(
    sync_flow: SyncFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 唯一词项使新增索引超过原文留下的容量余量。
    words = " ".join(f"calibration{number}" for number in range(1024)).encode()
    content = words + b" " * (1024 * 1024 - 4096 - len(words))
    current = await sync_flow.draft.get_draft()
    await sync_flow.draft.put_file(
        path="docs/near-limit.md", content=content, expected_revision=current.revision,
        updated_by="admin",
    )
    await sync_flow.release.publish(summary="V1.1", created_by="admin")
    tools = SyncTools(
        node_id=sync_flow.tools.node_id, workspace=sync_flow.workspace,
        state_dir=sync_flow.state_dir, api_url=sync_flow.tools.api_url,
        client_token=sync_flow.tools.client_token, http_client=sync_flow.http, max_bundle_mb=1,
    )

    def refuse_rebuild(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Client tried rebuilding the published index from originals")

    monkeypatch.setattr(KnowledgeIndex, "rebuild", refuse_rebuild)
    result = await tools.sync_download()
    assert result.get("version") == "V1.1", result
    found = await sync_flow.kb.kb_search("calibration1023")
    assert found["rows"][0][0] == "docs/near-limit.md"
    assert MirrorStore(sync_flow.state_dir).read_active_file("docs/near-limit.md") == content


async def test_oversized_search_index_omitted_or_rejected(
    kb: Kb, monkeypatch: pytest.MonkeyPatch
) -> None:
    indexed = await kb.bundle.build("V1.0", None)
    monkeypatch.setattr(bundle_module, "MAX_SEARCH_INDEX_BYTES", 1)
    with pytest.raises(CogLinkError) as exc:
        kb.bundle.verify(indexed.payload, expected_from=None, expected_to="V1.0")
    assert exc.value.details["reason"] == "search_index_size"
    fallback = await kb.bundle.build("V1.0", None)
    verified = kb.bundle.verify(fallback.payload, expected_from=None, expected_to="V1.0")
    assert verified.index_terms == {}


async def test_kb_012_already_latest_and_no_download(sync_flow: SyncFlow) -> None:
    """KB-012：`kb_search` 引导 `sync_status`；后者报 `already_latest`，不下载。"""
    await _download_v1(sync_flow)
    mirror_before = _tree_hash(sync_flow.state_dir / "mirror")

    miss = await sync_flow.kb.kb_search("完全不存在的词")
    assert miss["miss"]["next"] == ["sync_status"]

    status = await sync_flow.tools.sync_status()
    assert status["blocked_reason"] == "already_latest"
    assert status["can_download"] is False

    download = await sync_flow.tools.sync_download()
    assert download["already_latest"] is True
    assert _tree_hash(sync_flow.state_dir / "mirror") == mirror_before


async def test_kb_013_kb_search_never_auto_syncs(sync_flow: SyncFlow) -> None:
    """KB-013：center 发布 V1.1 后 `kb_search` 仍返回旧结果；显式下载后才看到新内容。"""
    await _download_v1(sync_flow)
    assert (await sync_flow.kb.kb_search("旧版板卡"))["total"] == 1

    current = await sync_flow.draft.get_draft()
    await sync_flow.draft.put_file(
        path="docs/new.md",
        content="---\ntitle: 新\n---\n\n新版交换机说明。\n".encode(),
        expected_revision=current.revision,
        updated_by="fixture-admin",
    )
    await sync_flow.release.publish(summary="V1.1", created_by="fixture-admin")

    before = await sync_flow.kb.kb_search("新版交换机")
    assert before["total"] == 0, "kb_* 不得自动同步"

    status = await sync_flow.tools.sync_status()
    assert status["center_latest"] == "V1.1"
    assert status["update_available"] is True
    assert status["can_download"] is True
    assert status["blocked_reason"] is None

    download = await sync_flow.tools.sync_download()
    assert "error" not in download, download
    assert download["version"] == "V1.1"
    assert download["changed_files"] >= 1

    await sync_flow.kb.kb_reindex()
    after = await sync_flow.kb.kb_search("新版交换机")
    assert after["total"] == 1


async def test_kb_014_kb_search_makes_zero_center_requests(sync_flow: SyncFlow) -> None:
    """KB-014：`kb_search` 的 5 次调用不产生任何 center 请求。"""
    await _download_v1(sync_flow)
    sync_flow.requests.clear()

    for _ in range(5):
        result = await sync_flow.kb.kb_search("零命中")
        assert result["miss"]["next"] == ["sync_status"]

    assert sync_flow.requests == []


async def test_kb_015_offline_keeps_local_results(sync_flow: SyncFlow) -> None:
    """KB-015：断网时 `kb_search` 正常返回旧结果，`sync_status` 报 `center_unreachable`。"""
    await _download_v1(sync_flow)
    assert (await sync_flow.kb.kb_search("旧版板卡"))["total"] == 1

    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    offline_http = httpx.AsyncClient(transport=httpx.MockTransport(offline))
    tools = SyncTools(
        node_id=sync_flow.tools.node_id,
        workspace=sync_flow.workspace,
        state_dir=sync_flow.state_dir,
        api_url="http://center.test",
        client_token=sync_flow.tools.client_token,
        http_client=offline_http,
    )
    try:
        status = await tools.sync_status()
    finally:
        await offline_http.aclose()

    assert "error" not in status, status
    assert status["blocked_reason"] == "center_unreachable"
    assert status["can_download"] is False
    assert any("E_KB_SYNC_UNAVAILABLE" in item for item in status["warnings"])
    assert (await sync_flow.kb.kb_search("旧版板卡"))["total"] == 1


async def test_kb_022_uncommitted_blocks_download_without_touching_mirror(
    sync_flow: SyncFlow,
) -> None:
    """KB-022：有未提交增量时门禁拒绝，镜像与索引字节/哈希完全不变。"""
    await _download_v1(sync_flow)
    # KB-022 的「改一个工作区文件」以**已提交过**的文件为前提：基线只由 sync_submit
    # 建立，下载不碰基线。先提交一次，才会有 modified 而不是 added。
    _write_workspace(sync_flow.workspace, "docs/a.md", "已提交过的板卡说明。")
    submitted = await sync_flow.tools.sync_submit(
        changes=[{"path": "docs/a.md", "action": "modify", "content": "已提交过的板卡说明。"}]
    )
    assert "error" not in submitted, submitted

    current = await sync_flow.draft.get_draft()
    await sync_flow.draft.put_file(
        path="docs/b.md",
        content=b"center b",
        expected_revision=current.revision,
        updated_by="fixture-admin",
    )
    await sync_flow.release.publish(summary="V1.1", created_by="fixture-admin")

    _write_workspace(sync_flow.workspace, "docs/a.md", "本地刚改过的板卡说明。")
    mirror_before = _tree_hash(sync_flow.state_dir / "mirror")
    index_before = {
        key: value
        for key, value in _tree_hash(sync_flow.state_dir).items()
        if key.startswith("index.db")
    }

    result = await sync_flow.tools.sync_download()

    error = result["error"]
    assert error["code"] == ErrorCode.E_KB_UNCOMMITTED.value
    assert error["details"]["count"] == 1
    assert error["details"]["modified"] == ["docs/a.md"]
    assert _tree_hash(sync_flow.state_dir / "mirror") == mirror_before
    index_after = {
        key: value
        for key, value in _tree_hash(sync_flow.state_dir).items()
        if key.startswith("index.db")
    }
    assert index_after == index_before


async def test_kb_023_submit_unblocks_download_and_keeps_workspace(sync_flow: SyncFlow) -> None:
    """KB-023：先 `sync_submit` 成功后放行下载；工作区文件原样存在。"""
    await _download_v1(sync_flow)

    current = await sync_flow.draft.get_draft()
    await sync_flow.draft.put_file(
        path="docs/b.md",
        content=b"center b",
        expected_revision=current.revision,
        updated_by="fixture-admin",
    )
    await sync_flow.release.publish(summary="V1.1", created_by="fixture-admin")

    _write_workspace(sync_flow.workspace, "docs/a.md", "本地修改后的板卡说明。")
    submitted = await sync_flow.tools.sync_submit(
        changes=[
            {
                "path": "docs/a.md",
                "action": "modify",
                "content": "本地修改后的板卡说明。",
            }
        ]
    )
    assert "error" not in submitted, submitted

    result = await sync_flow.tools.sync_download()

    assert "error" not in result, result
    assert result["version"] == "V1.1"
    assert (sync_flow.workspace / "docs/a.md").read_text(
        encoding="utf-8"
    ) == "本地修改后的板卡说明。"


async def test_kb_024_discard_without_reason_does_not_download(sync_flow: SyncFlow) -> None:
    """KB-024：缺 `discard_reason` → `E_INVALID_PARAMS`，不下载。"""
    await _download_v1(sync_flow)
    current = await sync_flow.draft.get_draft()
    await sync_flow.draft.put_file(
        path="docs/b.md",
        content=b"center b",
        expected_revision=current.revision,
        updated_by="fixture-admin",
    )
    await sync_flow.release.publish(summary="V1.1", created_by="fixture-admin")
    _write_workspace(sync_flow.workspace, "docs/a.md", "本地未提交修改。")
    mirror_before = _tree_hash(sync_flow.state_dir / "mirror")

    result = await sync_flow.tools.sync_download(discard_uncommitted=True)

    assert result["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value
    assert _tree_hash(sync_flow.state_dir / "mirror") == mirror_before


async def test_kb_025_discard_with_reason_succeeds_and_audits(sync_flow: SyncFlow) -> None:
    """KB-025：放弃成功、`discarded.count` 正确、`sync-audit.log` 新增一行。"""
    await _download_v1(sync_flow)
    current = await sync_flow.draft.get_draft()
    await sync_flow.draft.put_file(
        path="docs/b.md",
        content=b"center b",
        expected_revision=current.revision,
        updated_by="fixture-admin",
    )
    await sync_flow.release.publish(summary="V1.1", created_by="fixture-admin")
    _write_workspace(sync_flow.workspace, "docs/a.md", "本地未提交修改。")

    result = await sync_flow.tools.sync_download(
        discard_uncommitted=True, discard_reason="本次改动不需要进知识库"
    )

    assert "error" not in result, result
    assert result["discarded"]["count"] == 1
    lines = (sync_flow.state_dir / "sync-audit.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["reason"] == "本次改动不需要进知识库"


async def test_kb_026_discarded_file_stays_local_and_searchable(sync_flow: SyncFlow) -> None:
    """KB-026：新镜像不含被放弃的文件，检索仍以 `origin=local` 命中。"""
    await _download_v1(sync_flow)
    _write_workspace(sync_flow.workspace, "docs/local-only.md", "只看本地的交换机记录。")
    current = await sync_flow.draft.get_draft()
    await sync_flow.draft.put_file(
        path="docs/b.md",
        content=b"center b",
        expected_revision=current.revision,
        updated_by="fixture-admin",
    )
    await sync_flow.release.publish(summary="V1.1", created_by="fixture-admin")

    result = await sync_flow.tools.sync_download(
        discard_uncommitted=True, discard_reason="临时记录"
    )
    assert "error" not in result, result
    assert not (
        sync_flow.state_dir / "mirror" / "versions" / "V1.1" / "docs/local-only.md"
    ).exists()

    await sync_flow.kb.kb_reindex()
    found = await sync_flow.kb.kb_search("交换机")
    assert [(row[0], row[4]) for row in found["rows"]] == [("docs/local-only.md", "local")]
