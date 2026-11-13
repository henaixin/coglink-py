"""P3-05：增量包、full 降级与哈希/安全校验（KB-006~010、SEC-006）。

按 `specs/R3-P3.md` §2 注 2/注 7 与 §4.3，本文件在**服务层**判定：
`BundleService` 负责生成包并校验包，P3-09 才把校验通过的结果原子切换到受管镜像。
因此 KB-008/009 的「旧镜像仍可用」在这里用「校验失败前不产生任何可切换结果」判定。
"""

from __future__ import annotations

import hashlib
import io
import json
import random
import sqlite3
import warnings
import zipfile
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

from coglink.center.knowledge.bundle import (
    BuiltBundle,
    BundleService,
    VerifiedBundle,
    verify_bundle,
)
from coglink.center.knowledge.draft import DraftService
from coglink.center.knowledge.release import ReleaseRecord, ReleaseService
from coglink.center.knowledge.sync import NodeSyncService
from coglink.common.db import Database, SingleWriter, default_migrations_dir
from coglink.common.errors import CogLinkError
from coglink.protocol.errors import ErrorCode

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
