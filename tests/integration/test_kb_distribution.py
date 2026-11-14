"""P3-06：节点分发状态与失败记录（工作包级，`specs/R3-P3.md` §4.3）。

P3-06 的 HTTP 面只有 `GET /api/v1/kb/nodes/{node_id}/status` 属于本轮 7 条路由；
Admin 侧的节点列表按 §4.1 留到 P4。失败记录写 `11` §3.3 已有的 `kb_sync_event`
与 `kb_node_applied`，不改 schema。
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from coglink.center.app import create_app
from coglink.center.knowledge.draft import DraftService
from coglink.center.knowledge.release import ReleaseService
from coglink.center.knowledge.sync import NodeSyncService
from coglink.common.config import CenterConfig
from coglink.common.db import Database, SingleWriter, default_migrations_dir


@dataclass(frozen=True, slots=True)
class Kb:
    db: Database
    release: ReleaseService
    sync: NodeSyncService


@pytest.fixture
async def kb(tmp_path: Path) -> AsyncIterator[Kb]:
    database = Database(
        path=tmp_path / "knowledge.db",
        migrations_dir=default_migrations_dir("center_knowledge"),
    )
    database.migrate()
    writer = SingleWriter(database, name="kb-distribution-test")
    await writer.start()
    release = ReleaseService(writer)
    draft = DraftService(writer, release)
    try:
        await _seed_releases(release, draft)
        yield Kb(db=database, release=release, sync=NodeSyncService(writer))
    finally:
        await writer.close()


async def _seed_releases(release: ReleaseService, draft: DraftService) -> None:
    await draft.put_file(
        path="docs/a.md",
        content=b"a0",
        expected_revision=1,
        updated_by="fixture-admin",
    )
    await draft.put_file(
        path="docs/b.md",
        content=b"b0",
        expected_revision=2,
        updated_by="fixture-admin",
    )
    await release.publish(summary="V1.0", created_by="fixture-admin")
    await draft.put_file(
        path="docs/c.md",
        content=b"c0",
        expected_revision=1,
        updated_by="fixture-admin",
    )
    await release.publish(summary="V1.1", created_by="fixture-admin")


async def _seed_knowledge(path: Path) -> None:
    database = Database(path=path, migrations_dir=default_migrations_dir("center_knowledge"))
    database.migrate()
    writer = SingleWriter(database, name="kb-distribution-seed")
    await writer.start()
    try:
        release = ReleaseService(writer)
        draft = DraftService(writer, release)
        await _seed_releases(release, draft)
    finally:
        await writer.close()


def _center_config(tmp_path: Path) -> CenterConfig:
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


@pytest.fixture
def seeded_knowledge(tmp_path: Path) -> Path:
    path = tmp_path / "knowledge.db"
    asyncio.run(_seed_knowledge(path))
    return path


@pytest.fixture
def kb_center(
    seeded_knowledge: Path,
    forward_db: Path,
    admin_db: Path,
    tmp_path: Path,
) -> Iterator[TestClient]:
    assert seeded_knowledge.exists()
    assert forward_db.exists()
    assert admin_db.exists()
    with TestClient(create_app(_center_config(tmp_path))) as client:
        yield client


@pytest.fixture
def client_headers(creds: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {creds['client_token']}"}


def _rows(db: Database, sql: str, params: Sequence[object] = ()) -> list[sqlite3.Row]:
    conn = db.connect()
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def test_node_status_tracks_applied_version_and_update(
    kb_center: TestClient, client_headers: dict[str, str], creds: dict[str, str]
) -> None:
    node_id = creds["client_id"]

    initial = kb_center.get(f"/api/v1/kb/nodes/{node_id}/status", headers=client_headers)
    assert initial.status_code == 200, initial.text
    body = initial.json()
    assert body["node_id"] == node_id
    assert body["applied_version"] is None
    assert body["latest_version"] == "V1.1"
    assert body["update_available"] is True
    assert body["last_status"] is None
    assert body["last_error"] is None

    downloaded = kb_center.get("/api/v1/kb/releases/V1.0/bundle", headers=client_headers)
    assert downloaded.status_code == 200, downloaded.text
    after_download = kb_center.get(
        f"/api/v1/kb/nodes/{node_id}/status", headers=client_headers
    ).json()
    assert after_download["applied_version"] is None
    assert after_download["last_status"] == "pending"
    assert after_download["last_check_at"]
    assert after_download["last_error"] is None

    applied = kb_center.post(
        f"/api/v1/kb/nodes/{node_id}/applied",
        headers=client_headers,
        json={"version": "V1.0"},
    )
    assert applied.status_code == 200, applied.text
    after_apply = kb_center.get(f"/api/v1/kb/nodes/{node_id}/status", headers=client_headers).json()
    assert after_apply["applied_version"] == "V1.0"
    assert after_apply["latest_version"] == "V1.1"
    assert after_apply["update_available"] is True
    assert after_apply["last_status"] == "ok"
    assert after_apply["last_sync_at"]
    assert after_apply["last_error"] is None

    latest = kb_center.get("/api/v1/kb/releases/V1.1/bundle", headers=client_headers)
    assert latest.status_code == 200, latest.text
    kb_center.post(
        f"/api/v1/kb/nodes/{node_id}/applied",
        headers=client_headers,
        json={"version": "V1.1"},
    )
    final = kb_center.get(f"/api/v1/kb/nodes/{node_id}/status", headers=client_headers).json()
    assert final["applied_version"] == "V1.1"
    assert final["update_available"] is False


def test_node_status_requires_matching_client_token(
    kb_center: TestClient, client_headers: dict[str, str], creds: dict[str, str]
) -> None:
    missing = kb_center.get(f"/api/v1/kb/nodes/{creds['client_id']}/status")
    assert missing.status_code == 401

    wrong = kb_center.get("/api/v1/kb/nodes/other-node/status", headers=client_headers)
    assert wrong.status_code == 401
    assert wrong.json()["error"]["code"] == "E_AUTH_UNAUTHORIZED"


def test_applied_failure_is_recorded_and_does_not_erase_applied_version(
    kb_center: TestClient, client_headers: dict[str, str], creds: dict[str, str]
) -> None:
    node_id = creds["client_id"]

    # 没有下载记录就 applied：失败留痕，applied_version 仍为空。
    rejected = kb_center.post(
        f"/api/v1/kb/nodes/{node_id}/applied",
        headers=client_headers,
        json={"version": "V1.0"},
    )
    assert rejected.status_code == 409
    failed = kb_center.get(f"/api/v1/kb/nodes/{node_id}/status", headers=client_headers).json()
    assert failed["last_status"] == "failed"
    assert failed["last_error_code"] == "E_CONFLICT"
    assert failed["last_error"]["code"] == "E_CONFLICT"
    assert failed["last_error"]["kind"] == "apply"
    assert failed["applied_version"] is None

    # 先成功一次，再用与下载目标不符的版本上报：旧 applied 不丢，但最后一次失败可见。
    kb_center.get("/api/v1/kb/releases/V1.0/bundle", headers=client_headers)
    ok = kb_center.post(
        f"/api/v1/kb/nodes/{node_id}/applied",
        headers=client_headers,
        json={"version": "V1.0"},
    )
    assert ok.status_code == 200, ok.text

    mismatch = kb_center.post(
        f"/api/v1/kb/nodes/{node_id}/applied",
        headers=client_headers,
        json={"version": "V1.1"},
    )
    assert mismatch.status_code == 409
    status = kb_center.get(f"/api/v1/kb/nodes/{node_id}/status", headers=client_headers).json()
    assert status["applied_version"] == "V1.0"
    assert status["last_status"] == "failed"
    assert status["last_error_code"] == "E_CONFLICT"
    assert status["last_error"]["code"] == "E_CONFLICT"
    assert status["last_error"]["kind"] == "apply"


async def test_download_failure_is_recorded(kb: Kb) -> None:
    await kb.sync.record_failure(
        node_id="node-home",
        request_id="req-download-failed",
        kind="download",
        from_version="V1.0",
        to_version="V1.1",
        mode="delta",
        error_code="E_KB_HASH_MISMATCH",
        bytes_downloaded=123,
        duration_ms=7,
    )
    status = await kb.sync.status("node-home")
    wire = status.to_wire()
    assert wire["last_status"] == "failed"
    assert wire["last_error_code"] == "E_KB_HASH_MISMATCH"
    assert wire["last_error"]["kind"] == "download"
    assert wire["last_error"]["at"]
    assert wire["bytes_downloaded"] == 123
    assert wire["duration_ms"] == 7

    events = _rows(
        kb.db,
        "SELECT kind, status, error_code, mode, from_version, to_version"
        " FROM kb_sync_event ORDER BY rowid",
    )
    assert [tuple(row) for row in events] == [
        ("download", "failed", "E_KB_HASH_MISMATCH", "delta", "V1.0", "V1.1")
    ]


async def test_status_of_unknown_node_is_empty_not_error(kb: Kb) -> None:
    status = await kb.sync.status("node-never-synced")
    wire = status.to_wire()
    assert wire["node_id"] == "node-never-synced"
    assert wire["applied_version"] is None
    assert wire["latest_version"] == "V1.1"
    assert wire["update_available"] is True
    assert wire["last_status"] is None
    assert wire["last_error"] is None


async def test_download_event_keeps_mode(kb: Kb) -> None:
    await kb.sync.record_download(
        node_id="node-home",
        request_id="req-delta-download",
        from_version="V1.0",
        to_version="V1.1",
        bytes_downloaded=42,
        duration_ms=3,
        mode="delta",
    )
    rows = _rows(kb.db, "SELECT mode, status, bytes FROM kb_sync_event")
    assert [tuple(row) for row in rows] == [("delta", "ok", 42)]
    applied = _rows(kb.db, "SELECT last_status, applied_version FROM kb_node_applied")
    assert [tuple(row) for row in applied] == [("pending", None)]
