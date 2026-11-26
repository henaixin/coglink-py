"""R21：客户端一次性登记码的 CLI 签发与并发兑换语义。"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
import yaml

from coglink.center.__main__ import main
from coglink.center.client_enroll import ClientEnrollmentService
from coglink.common.credentials import hash_secret, verify_secret
from coglink.common.db import Database, SingleWriter, default_migrations_dir
from coglink.common.errors import CogLinkError
from coglink.common.ids import new_ulid
from coglink.common.time import parse_rfc3339, to_rfc3339, utc_now, utc_now_rfc3339
from coglink.protocol.enroll import ClientEnrollRequest

CODE_RE = re.compile(r"^client_enroll-[0-9a-f]{32}$")


def _write_config(tmp_path: Path) -> Path:
    path = tmp_path / "center.yaml"
    assert main(["init-config", "--out", str(path), "--public-url", "http://127.0.0.1:8080"]) == 0
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    data = tmp_path / "data"
    raw["storage"].update(
        {
            "admin_db": str(data / "admin.db"),
            "forward_db": str(data / "forward.db"),
            "knowledge_db": str(data / "knowledge.db"),
            "blob_dir": str(data / "blobs"),
        }
    )
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return path


def _rows(
    path: Path, sql: str, params: tuple[object, ...] = ()
) -> list[sqlite3.Row]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def test_create_client_enrollment_outputs_code_once_and_stores_only_hash(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _write_config(tmp_path)
    capsys.readouterr()
    before = utc_now()

    assert (
        main(
            [
                "create-client-enrollment",
                "--config",
                str(config),
                "--name",
                "门店 A",
                "--json",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert set(payload) == {"code", "name", "expires_at"}
    assert CODE_RE.fullmatch(payload["code"])
    assert payload["name"] == "门店 A"
    assert captured.out.count(payload["code"]) == 1
    assert payload["code"] not in captured.err

    expires_at = parse_rfc3339(payload["expires_at"])
    assert before + timedelta(hours=23) < expires_at <= before + timedelta(hours=25)

    rows = _rows(tmp_path / "data" / "forward.db", "SELECT * FROM client_enroll_token")
    assert len(rows) == 1
    row = rows[0]
    assert row["name"] == "门店 A"
    assert row["token_hash"].startswith("$argon2id$")
    assert verify_secret(row["token_hash"], payload["code"]) is True
    assert payload["code"] not in row["token_hash"]
    assert row["expires_at"] == payload["expires_at"]
    assert row["used_at"] is None
    assert row["used_node_id"] is None


@pytest.mark.parametrize("ttl", [0, 169])
def test_create_client_enrollment_rejects_ttl_outside_24h_to_7d(
    tmp_path: Path, ttl: int
) -> None:
    config = _write_config(tmp_path)
    with pytest.raises(SystemExit) as error:
        main(
            [
                "create-client-enrollment",
                "--config",
                str(config),
                "--name",
                "node",
                "--ttl-hours",
                str(ttl),
            ]
        )
    assert error.value.code == 2
    assert not (tmp_path / "data" / "forward.db").exists()


async def test_concurrent_exchange_has_exactly_one_winner(tmp_path: Path) -> None:
    forward = Database(
        path=tmp_path / "forward.db",
        migrations_dir=default_migrations_dir("center_forward"),
    )
    knowledge = Database(
        path=tmp_path / "knowledge.db",
        migrations_dir=default_migrations_dir("center_knowledge"),
    )
    forward.migrate()
    knowledge.migrate()

    code = f"client_enroll-{'a' * 32}"
    enroll_id = new_ulid()
    created_at = utc_now_rfc3339()
    expires_at = to_rfc3339(utc_now() + timedelta(hours=1))
    conn = forward.connect()
    try:
        conn.execute(
            "INSERT INTO client_enroll_token"
            " (enroll_id, name, token_hash, created_at, expires_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (enroll_id, "并发节点", hash_secret(code), created_at, expires_at),
        )
    finally:
        conn.close()

    forward_writer = SingleWriter(forward, name="test-forward")
    knowledge_writer = SingleWriter(knowledge, name="test-knowledge")
    await forward_writer.start()
    await knowledge_writer.start()
    try:
        service = ClientEnrollmentService(forward=forward_writer, knowledge=knowledge_writer)
        request = ClientEnrollRequest(code=code, client_version="1.4.1")
        results = await asyncio.gather(
            service.exchange(request),
            service.exchange(request),
            return_exceptions=True,
        )
    finally:
        await forward_writer.close()
        await knowledge_writer.close()

    winners = [item for item in results if not isinstance(item, BaseException)]
    losers = [item for item in results if isinstance(item, BaseException)]
    assert len(winners) == 1
    assert len(losers) == 1
    assert isinstance(losers[0], CogLinkError)
    assert losers[0].code == "E_AUTH_UNAUTHORIZED"

    enrollments = _rows(tmp_path / "forward.db", "SELECT * FROM client_enroll_token")
    assert len(enrollments) == 1
    assert enrollments[0]["used_node_id"] == winners[0].node_id
    principals = _rows(
        tmp_path / "forward.db",
        "SELECT * FROM principal WHERE role = 'client' AND entity_id = ?",
        (winners[0].node_id,),
    )
    assert len(principals) == 1
    nodes = _rows(
        tmp_path / "knowledge.db",
        "SELECT * FROM kb_node WHERE node_id = ?",
        (winners[0].node_id,),
    )
    assert len(nodes) == 1
