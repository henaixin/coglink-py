"""R15：center 启动时把 `center.yaml` 里的 tokens 同步进库。"""

from __future__ import annotations

import asyncio
import sqlite3
import uuid
from contextlib import closing
from io import StringIO
from pathlib import Path

import pytest
import yaml
from starlette.testclient import TestClient

from coglink.center.__main__ import main, render_center_config
from coglink.center.app import create_app
from coglink.center.tokens_sync import sync_tokens
from coglink.common.config import CenterAdmin, CenterConfig, CenterTokens, load_center_config
from coglink.common.credentials import fingerprint_secret, verify_secret
from coglink.common.db import Database, SingleWriter, default_migrations_dir
from coglink.common.enrollment import DEFAULT_MAX_USES

CLIENT_TOKEN = "client-a" * 5  # 40 字符，足够长
EDGE_TOKEN = "edge_enroll-" + "a" * 32


def _config(tmp_path: Path, *, client: str | None, edge_enroll: str | None) -> CenterConfig:
    text = render_center_config(
        public_url="https://center.example.com",
        client=client,
        edge_enroll=edge_enroll or EDGE_TOKEN,
    )
    if client is None:
        text = "".join(
            line for line in text.splitlines(True) if not line.strip().startswith("client:")
        )
    path = tmp_path / "center.yaml"
    path.write_text(text, encoding="utf-8")
    return load_center_config(path)


async def _open_db(tmp_path: Path, name: str) -> tuple[Database, SingleWriter]:
    database = Database(
        path=tmp_path / name,
        migrations_dir=default_migrations_dir(
            "center_forward" if name == "forward.db" else "center_knowledge"
        ),
    )
    database.migrate()
    writer = SingleWriter(database, name=name)
    await writer.start()
    return database, writer


async def _with_writers(tmp_path: Path, work):  # type: ignore[no-untyped-def]
    _, forward = await _open_db(tmp_path, "forward.db")
    _, knowledge = await _open_db(tmp_path, "knowledge.db")
    try:
        return await work(forward, knowledge)
    finally:
        await forward.close()
        await knowledge.close()


def test_client_token_synced_to_both_databases(tmp_path: Path) -> None:
    config = _config(tmp_path, client=CLIENT_TOKEN, edge_enroll=None)

    async def run() -> None:
        async def work(forward: SingleWriter, knowledge: SingleWriter) -> None:
            await sync_tokens(config, forward_db=forward, knowledge_db=knowledge)

            row = await forward.fetch_one(
                "SELECT role, entity_id, name, secret_hash, enabled"
                " FROM principal WHERE principal_id = 'config-client'"
            )
            assert row is not None
            assert row["role"] == "client"
            assert row["entity_id"] == "config-client"
            assert row["name"] == "config-client"
            assert row["enabled"] == 1
            assert verify_secret(row["secret_hash"], CLIENT_TOKEN)

            node = await knowledge.fetch_one(
                "SELECT name, enabled FROM kb_node WHERE node_id = 'config-client'"
            )
            assert node is not None
            assert node["name"] == "config-client"
            assert node["enabled"] == 1

        await _with_writers(tmp_path, work)

    asyncio.run(run())


def test_changed_client_token_updates_hash(tmp_path: Path) -> None:
    config = _config(tmp_path, client=CLIENT_TOKEN, edge_enroll=None)
    changed = _config(tmp_path, client="client-b" * 5, edge_enroll=None)

    async def run() -> None:
        async def work(forward: SingleWriter, knowledge: SingleWriter) -> None:
            await sync_tokens(config, forward_db=forward, knowledge_db=knowledge)
            await sync_tokens(changed, forward_db=forward, knowledge_db=knowledge)
            row = await forward.fetch_one(
                "SELECT secret_hash FROM principal WHERE principal_id = 'config-client'"
            )
            assert row is not None
            assert verify_secret(row["secret_hash"], "client-b" * 5)
            assert not verify_secret(row["secret_hash"], CLIENT_TOKEN)

        await _with_writers(tmp_path, work)

    asyncio.run(run())


def test_edge_only_writes_enroll_token_and_leaves_principal(tmp_path: Path) -> None:
    config = _config(tmp_path, client=None, edge_enroll=EDGE_TOKEN)

    async def run() -> None:
        async def work(forward: SingleWriter, knowledge: SingleWriter) -> None:
            await sync_tokens(config, forward_db=forward, knowledge_db=knowledge)
            row = await forward.fetch_one(
                "SELECT token_hash, batch_label, enabled, max_uses, used_count, expires_at"
                " FROM edge_enroll_token WHERE enroll_id = 'config-edge-enroll'"
            )
            assert row is not None
            assert row["batch_label"] == "config"
            assert row["enabled"] == 1
            assert row["max_uses"] == 5000
            assert row["used_count"] == 0
            assert row["expires_at"] is None
            assert row["token_hash"] == fingerprint_secret(EDGE_TOKEN)

            principals = await forward.fetch_all("SELECT principal_id FROM principal")
            assert principals == []
            nodes = await knowledge.fetch_all("SELECT node_id FROM kb_node")
            assert nodes == []

        await _with_writers(tmp_path, work)

    asyncio.run(run())


def test_config_edge_enroll_token_round_trip(
    tmp_path: Path, center_config_model: CenterConfig
) -> None:
    """配置里的 enrollment token 经真实 startup sync 后必须能完成 enroll。"""

    payload = center_config_model.model_dump(mode="json")
    payload["tokens"] = {
        "client_id": "config-client",
        "client": "client-" + "c" * 32,
        "edge_enroll": EDGE_TOKEN,
    }
    config_path = tmp_path / "round-trip.yaml"
    config_path.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    with TestClient(create_app(load_center_config(config_path))) as center:
        accepted = center.post(
            "/api/v1/edge/enroll",
            json={
                "edge_token": EDGE_TOKEN,
                "install_id": str(uuid.uuid4()),
                "client_version": "1.0.0",
            },
        )
        assert accepted.status_code == 201, accepted.text
        assert accepted.json()["status"] == "registered"

        rejected = center.post(
            "/api/v1/edge/enroll",
            json={
                "edge_token": "edge_enroll-" + "b" * 32,
                "install_id": str(uuid.uuid4()),
                "client_version": "1.0.0",
            },
        )
        assert rejected.status_code == 401, rejected.text
        assert rejected.json()["error"]["code"] == "E_EDGE_TOKEN"


def test_unchanged_token_is_not_rewritten(tmp_path: Path) -> None:
    config = _config(tmp_path, client=CLIENT_TOKEN, edge_enroll=EDGE_TOKEN)

    async def run() -> None:
        async def work(forward: SingleWriter, knowledge: SingleWriter) -> None:
            await sync_tokens(config, forward_db=forward, knowledge_db=knowledge)
            first = await forward.fetch_one(
                "SELECT created_at FROM principal WHERE principal_id = 'config-client'"
            )
            first_node = await knowledge.fetch_one(
                "SELECT created_at FROM kb_node WHERE node_id = 'config-client'"
            )
            first_enroll = await forward.fetch_one(
                "SELECT created_at FROM edge_enroll_token WHERE enroll_id = 'config-edge-enroll'"
            )
            await sync_tokens(config, forward_db=forward, knowledge_db=knowledge)
            second = await forward.fetch_one(
                "SELECT created_at FROM principal WHERE principal_id = 'config-client'"
            )
            second_node = await knowledge.fetch_one(
                "SELECT created_at FROM kb_node WHERE node_id = 'config-client'"
            )
            second_enroll = await forward.fetch_one(
                "SELECT created_at FROM edge_enroll_token WHERE enroll_id = 'config-edge-enroll'"
            )
            assert first is not None and second is not None
            assert first_node is not None and second_node is not None
            assert first_enroll is not None and second_enroll is not None
            assert first["created_at"] == second["created_at"]
            assert first_node["created_at"] == second_node["created_at"]
            assert first_enroll["created_at"] == second_enroll["created_at"]

        await _with_writers(tmp_path, work)

    asyncio.run(run())


def _enroll_row(forward_db: Path) -> tuple[int, int, str]:
    """直接读库：`max_uses` / `used_count` / `created_at`。"""
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        row = conn.execute(
            "SELECT max_uses, used_count, created_at FROM edge_enroll_token"
            " WHERE enroll_id = 'config-edge-enroll'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None, "内嵌登记令牌没有落库"
    return int(row[0]), int(row[1]), str(row[2])


def test_bundled_token_limit_is_5000() -> None:
    """R30：5000 只定义一处，改动必须是有意的。"""
    assert DEFAULT_MAX_USES == 5000


def test_legacy_unlimited_row_migrates_keeping_usage(tmp_path: Path) -> None:
    """R30 迁移：旧行 `max_uses=1000000, used_count=7` → `5000, 7`，剩余 4993。"""
    config = _config(tmp_path, client=None, edge_enroll=EDGE_TOKEN)
    created_at = "2026-01-01T00:00:00Z"

    async def run() -> None:
        async def work(forward: SingleWriter, knowledge: SingleWriter) -> None:
            await forward.execute(
                "INSERT INTO edge_enroll_token (enroll_id, token_hash, batch_label, enabled,"
                " max_uses, used_count, expires_at, created_at)"
                " VALUES ('config-edge-enroll', ?, 'config', 1, 1000000, 7, NULL, ?)",
                (fingerprint_secret(EDGE_TOKEN), created_at),
            )
            await sync_tokens(config, forward_db=forward, knowledge_db=knowledge)

            row = await forward.fetch_one(
                "SELECT max_uses, used_count, created_at FROM edge_enroll_token"
                " WHERE enroll_id = 'config-edge-enroll'"
            )
            assert row is not None
            assert row["max_uses"] == DEFAULT_MAX_USES
            assert row["used_count"] == 7
            assert DEFAULT_MAX_USES - row["used_count"] == 4993
            # 就地迁移：不删行重建，创建时间保持不变。
            assert row["created_at"] == created_at

        await _with_writers(tmp_path, work)

    asyncio.run(run())


def test_sync_after_enroll_keeps_used_count(
    center_config_model: CenterConfig,
) -> None:
    """真实登记产生的用量在同一数据库重启后保留，并继续递增。"""
    config = center_config_model.model_copy(
        update={"tokens": CenterTokens(edge_enroll=EDGE_TOKEN)}
    )
    forward_db = Path(config.storage.forward_db)

    with TestClient(create_app(config)) as center:
        for expected in (1, 2):
            response = center.post(
                "/api/v1/edge/enroll",
                json={
                    "edge_token": EDGE_TOKEN,
                    "install_id": str(uuid.uuid4()),
                    "client_version": "1.0.0",
                },
            )
            assert response.status_code == 201, response.text
            assert _enroll_row(forward_db)[:2] == (DEFAULT_MAX_USES, expected)

    original_row = _enroll_row(forward_db)
    with TestClient(create_app(config)) as center:
        assert _enroll_row(forward_db) == original_row
        response = center.post(
            "/api/v1/edge/enroll",
            json={
                "edge_token": EDGE_TOKEN,
                "install_id": str(uuid.uuid4()),
                "client_version": "1.0.0",
            },
        )
        assert response.status_code == 201, response.text
        assert _enroll_row(forward_db)[:2] == (DEFAULT_MAX_USES, 3)


def test_restart_with_rotated_edge_token_rejects_old_token(
    tmp_path: Path, center_config_model: CenterConfig
) -> None:
    path = tmp_path / "center.yaml"
    payload = center_config_model.model_dump(mode="json")
    rotated = "edge_enroll-" + "d" * 32

    def start(token: str) -> TestClient:
        payload["tokens"] = {"edge_enroll": token}
        path.write_text(yaml.safe_dump(payload), encoding="utf-8")
        return TestClient(create_app(load_center_config(path)))

    def enroll(center: TestClient, token: str) -> int:
        return center.post(
            "/api/v1/edge/enroll",
            json={
                "edge_token": token,
                "install_id": str(uuid.uuid4()),
                "client_version": "1.0.0",
            },
        ).status_code

    forward_db = Path(center_config_model.storage.forward_db)
    with start(EDGE_TOKEN) as center:
        assert enroll(center, EDGE_TOKEN) == 201
        assert _enroll_row(forward_db)[1] == 1

    with start(rotated) as center:
        assert _enroll_row(forward_db)[1] == 0
        assert enroll(center, EDGE_TOKEN) == 401
        assert enroll(center, rotated) == 201
        assert _enroll_row(forward_db)[1] == 1


def test_repeated_restarts_do_not_rewrite_row(tmp_path: Path) -> None:
    """R30：`token_hash` / `max_uses` 未变时，同步不得触发整行 UPDATE。"""
    config = _config(tmp_path, client=None, edge_enroll=EDGE_TOKEN)

    async def run() -> None:
        async def work(forward: SingleWriter, knowledge: SingleWriter) -> None:
            await sync_tokens(config, forward_db=forward, knowledge_db=knowledge)
            await forward.execute(
                "UPDATE edge_enroll_token SET used_count = 42"
                " WHERE enroll_id = 'config-edge-enroll'"
            )
            # 任何 UPDATE 都会撞上触发器：用来证明「重启」没有产生无意义重写。
            await forward.execute(
                "CREATE TRIGGER edge_enroll_token_no_rewrite BEFORE UPDATE ON edge_enroll_token"
                " BEGIN SELECT RAISE(ABORT, 'unexpected rewrite'); END"
            )
            for _ in range(3):
                await sync_tokens(config, forward_db=forward, knowledge_db=knowledge)

            row = await forward.fetch_one(
                "SELECT used_count FROM edge_enroll_token WHERE enroll_id = 'config-edge-enroll'"
            )
            assert row is not None
            assert row["used_count"] == 42

        await _with_writers(tmp_path, work)

    asyncio.run(run())


def test_token_rotation_resets_used_count(tmp_path: Path) -> None:
    """轮换登记令牌后，新令牌从零开始计数。"""
    rotated_token = "edge_enroll-" + "d" * 32
    config = _config(tmp_path, client=None, edge_enroll=EDGE_TOKEN)
    rotated = _config(tmp_path, client=None, edge_enroll=rotated_token)

    async def run() -> None:
        async def work(forward: SingleWriter, knowledge: SingleWriter) -> None:
            await sync_tokens(config, forward_db=forward, knowledge_db=knowledge)
            await forward.execute(
                "UPDATE edge_enroll_token SET used_count = 42"
                " WHERE enroll_id = 'config-edge-enroll'"
            )

            await sync_tokens(rotated, forward_db=forward, knowledge_db=knowledge)

            row = await forward.fetch_one(
                "SELECT token_hash, used_count FROM edge_enroll_token"
                " WHERE enroll_id = 'config-edge-enroll'"
            )
            assert row is not None
            assert row["token_hash"] == fingerprint_secret(rotated_token)
            assert row["used_count"] == 0

        await _with_writers(tmp_path, work)

    asyncio.run(run())


def test_exhausted_embedded_token_rejects_enroll(
    tmp_path: Path, center_config_model: CenterConfig
) -> None:
    """R30：第 5001 次 enroll 被拒，且留一行 `result='rejected'` 可审计。"""
    payload = center_config_model.model_dump(mode="json")
    payload["tokens"] = {
        "client_id": "config-client",
        "client": "client-" + "c" * 32,
        "edge_enroll": EDGE_TOKEN,
    }
    config_path = tmp_path / "exhausted.yaml"
    config_path.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    config = load_center_config(config_path)

    with TestClient(create_app(config)) as center:
        forward_db = Path(config.storage.forward_db)
        conn = sqlite3.connect(forward_db, isolation_level=None)
        try:
            # 直置额度水位，不真跑 5000 次 enroll。
            conn.execute(
                "UPDATE edge_enroll_token SET used_count = ?"
                " WHERE enroll_id = 'config-edge-enroll'",
                (DEFAULT_MAX_USES,),
            )
        finally:
            conn.close()

        rejected = center.post(
            "/api/v1/edge/enroll",
            json={
                "edge_token": EDGE_TOKEN,
                "install_id": str(uuid.uuid4()),
                "client_version": "1.0.0",
            },
        )
        assert rejected.status_code == 401, rejected.text
        assert rejected.json()["error"]["code"] == "E_EDGE_TOKEN"

        max_uses, used_count, _ = _enroll_row(forward_db)
        assert max_uses == DEFAULT_MAX_USES
        assert used_count == DEFAULT_MAX_USES  # 拒绝不消耗额度

        conn = sqlite3.connect(forward_db, isolation_level=None)
        try:
            events = conn.execute(
                "SELECT result FROM edge_enroll_event WHERE enroll_id = 'config-edge-enroll'"
            ).fetchall()
        finally:
            conn.close()
        assert [row[0] for row in events] == ["rejected"], "拒绝必须留一行可审计事件"


def test_reset_exhausted_bundled_token_keeps_audit_history(
    center_config_model: CenterConfig,
) -> None:
    config = center_config_model.model_copy(update={"tokens": CenterTokens(edge_enroll=EDGE_TOKEN)})
    forward_db = Path(config.storage.forward_db)
    enroll_sql = "SELECT * FROM edge_enroll_event WHERE enroll_id = 'config-edge-enroll'"
    payload = {
        "edge_token": EDGE_TOKEN,
        "install_id": str(uuid.uuid4()),
        "client_version": "1.0.0",
    }
    with TestClient(create_app(config)) as center:
        response = center.post("/api/v1/edge/enroll", json=payload)
        assert response.status_code == 201, response.text

    with closing(sqlite3.connect(forward_db, isolation_level=None)) as conn:
        original_events = conn.execute(enroll_sql).fetchall()
        assert len(original_events) == 1
        _, _, created_at = _enroll_row(forward_db)
        conn.execute(
            "UPDATE edge_enroll_token SET used_count = ? WHERE enroll_id = 'config-edge-enroll'",
            (DEFAULT_MAX_USES + 1,),
        )
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        updated = conn.execute(
            "UPDATE edge_enroll_token SET used_count = 0"
            " WHERE enroll_id = 'config-edge-enroll' AND used_count >= max_uses"
        )
        assert updated.rowcount == 1
        conn.execute("COMMIT")

    with TestClient(create_app(config)) as center:
        assert _enroll_row(forward_db) == (DEFAULT_MAX_USES, 0, created_at)
        with closing(sqlite3.connect(forward_db)) as conn:
            assert conn.execute(enroll_sql).fetchall() == original_events
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        response = center.post(
            "/api/v1/edge/enroll", json={**payload, "install_id": str(uuid.uuid4())}
        )
        assert response.status_code == 201, response.text
        assert _enroll_row(forward_db) == (DEFAULT_MAX_USES, 1, created_at)


def _config_with_client_id(tmp_path: Path, client_id: str) -> CenterConfig:
    """R20：部署脚本生成的控制端身份写进 `tokens.client_id`。"""
    text = render_center_config(
        public_url="https://center.example.com",
        client=CLIENT_TOKEN,
        edge_enroll=EDGE_TOKEN,
    )
    text = text.replace("tokens:\n", f'tokens:\n  client_id: "{client_id}"\n', 1)
    path = tmp_path / "center.yaml"
    path.write_text(text, encoding="utf-8")
    return load_center_config(path)


def test_configured_client_id_becomes_entity_and_node(tmp_path: Path) -> None:
    client_id = "01M84H0000000000000000000B"
    config = _config_with_client_id(tmp_path, client_id)

    async def run() -> None:
        async def work(forward: SingleWriter, knowledge: SingleWriter) -> None:
            await sync_tokens(config, forward_db=forward, knowledge_db=knowledge)

            row = await forward.fetch_one(
                "SELECT principal_id, role, entity_id, name, secret_hash"
                " FROM principal WHERE entity_id = ?",
                (client_id,),
            )
            assert row is not None
            assert row["principal_id"] == "config-client"  # 内部行固定，不随轮换新增
            assert row["entity_id"] == client_id
            assert row["name"] == client_id
            assert verify_secret(row["secret_hash"], CLIENT_TOKEN)

            node = await knowledge.fetch_one(
                "SELECT name FROM kb_node WHERE node_id = ?", (client_id,)
            )
            assert node is not None
            assert node["name"] == client_id

        await _with_writers(tmp_path, work)

    asyncio.run(run())


def test_client_id_rotation_updates_in_place(tmp_path: Path) -> None:
    first = "01M84H0000000000000000000C"
    second = "01M84H0000000000000000000D"
    config = _config_with_client_id(tmp_path, first)
    rotated = _config_with_client_id(tmp_path, second)

    async def run() -> None:
        async def work(forward: SingleWriter, knowledge: SingleWriter) -> None:
            await sync_tokens(config, forward_db=forward, knowledge_db=knowledge)
            await sync_tokens(rotated, forward_db=forward, knowledge_db=knowledge)

            principals = await forward.fetch_all(
                "SELECT principal_id, entity_id FROM principal WHERE role = 'client'"
            )
            assert len(principals) == 1  # 不新增孤儿行
            assert principals[0]["principal_id"] == "config-client"
            assert principals[0]["entity_id"] == second

            nodes = await knowledge.fetch_all(
                "SELECT node_id, enabled FROM kb_node ORDER BY node_id"
            )
            ids = [row["node_id"] for row in nodes]
            # 新身份立即可用；旧节点保留（与 `create-client-token` 同口径：
            # 轮换不删知识库节点，避免连带丢已发布内容），由管理员按需清理。
            assert second in ids
            assert first in ids

        await _with_writers(tmp_path, work)

    asyncio.run(run())


def test_restart_preserves_admin_name_and_disabled_state(tmp_path: Path) -> None:
    """R22：页面上改名/停用后，center 重启的 tokens_sync 不能把它们改回去。"""
    config = _config(tmp_path, client=CLIENT_TOKEN, edge_enroll=None)

    async def run() -> None:
        async def work(forward: SingleWriter, knowledge: SingleWriter) -> None:
            await sync_tokens(config, forward_db=forward, knowledge_db=knowledge)
            await forward.execute(
                "UPDATE principal SET name = '管理员改的名字', enabled = 0"
                " WHERE principal_id = 'config-client'"
            )
            await knowledge.execute(
                "UPDATE kb_node SET name = '管理员改的名字', enabled = 0"
                " WHERE node_id = 'config-client'"
            )

            await sync_tokens(config, forward_db=forward, knowledge_db=knowledge)

            row = await forward.fetch_one(
                "SELECT name, enabled FROM principal WHERE principal_id = 'config-client'"
            )
            assert row is not None
            assert row["name"] == "管理员改的名字"
            assert row["enabled"] == 0

            node = await knowledge.fetch_one(
                "SELECT name, enabled FROM kb_node WHERE node_id = 'config-client'"
            )
            assert node is not None
            assert node["name"] == "管理员改的名字"
            assert node["enabled"] == 0

        await _with_writers(tmp_path, work)

    asyncio.run(run())


@pytest.mark.parametrize("field", ["edge_enroll", "admin"])
def test_center_refuses_placeholder_from_file_even_with_env_override(
    tmp_path: Path, center_config_model: CenterConfig, field: str, monkeypatch, capsys
) -> None:
    tokens = {"edge_enroll": EDGE_TOKEN, "admin": "admin-" + "a" * 32}
    monkeypatch.setenv(f"COGLINK__TOKENS__{field.upper()}", tokens[field])
    tokens[field] = field + "-" + "0" * 32
    payload = center_config_model.model_dump(mode="json")
    payload["tokens"] = tokens
    path = tmp_path / "center.yaml"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")

    assert main(["serve", "--config", str(path)]) != 0
    stderr = capsys.readouterr().err
    assert "请替换" in stderr
    assert "tokens.edge_enroll 与 tokens.admin" in stderr
    assert not Path(center_config_model.storage.admin_db).exists()


def test_configured_admin_token_is_idempotent_and_preserves_old_token(
    center_config_model: CenterConfig,
) -> None:
    first = "admin-" + "a" * 32
    second = "admin-" + "b" * 32
    base = center_config_model.model_copy(update={"tokens": CenterTokens(edge_enroll=EDGE_TOKEN)})
    db = Path(base.storage.admin_db)
    with TestClient(create_app(base)), closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM admin_token").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM admin_user").fetchone() == (0,)

    original = None
    for token in (first, first, second):
        config = base.model_copy(
            update={"tokens": CenterTokens(edge_enroll=EDGE_TOKEN, admin=token)}
        )
        assert token not in str(config.public_view())
        with TestClient(create_app(config)) as client, closing(sqlite3.connect(db)) as conn:
            for accepted in {first, token}:
                response = client.get(
                    "/api/v1/admin/clients", headers={"Authorization": f"Bearer {accepted}"}
                )
                assert response.status_code == 200, response.text
            rows = dict(conn.execute("SELECT token_hash, expires_at FROM admin_token"))
            assert len(rows) == (1 if token == first else 2)
            expiry = rows[fingerprint_secret(first)]
            assert expiry
            if original is None:
                original = expiry
            assert expiry == original


def test_configured_admin_password_restores_database_and_skips_matching_hash(
    tmp_path: Path, center_config_model: CenterConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    username = "configured-admin"
    first_password = "initial-test-password"
    second_password = "updated-test-password"
    local_password = "out-of-band-test-password"
    first = center_config_model.model_copy(update={
        "admin": CenterAdmin.model_validate({"username": username, "password": first_password}),
    })
    second = first.model_copy(update={
        "admin": CenterAdmin.model_validate({"username": username, "password": second_password}),
    })
    db = Path(first.storage.admin_db)

    def login(client: TestClient, password: str) -> int:
        response = client.post("/admin/login", data={"username": username, "password": password})
        return response.status_code

    with TestClient(create_app(first), base_url="https://coglink.test") as client:
        assert login(client, first_password) == 200

    with TestClient(create_app(second), base_url="https://coglink.test") as client:
        assert login(client, first_password) == 401
        assert login(client, second_password) == 200

    payload = second.model_dump(mode="json")
    payload["admin"]["password"] = second_password
    config_path = tmp_path / "center.yaml"
    config_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    monkeypatch.setattr("sys.stdin", StringIO(local_password + "\n"))
    assert main(["admin", "passwd", "--username", username, "--config", str(config_path)]) == 0
    with closing(sqlite3.connect(db)) as conn:
        stored = conn.execute("SELECT password_hash FROM admin_user").fetchone()
        assert stored is not None and verify_secret(stored[0], local_password)

    with TestClient(create_app(second), base_url="https://coglink.test") as client:
        assert login(client, local_password) == 401
        assert login(client, second_password) == 200

    with closing(sqlite3.connect(db, isolation_level=None)) as conn:
        assert conn.execute("SELECT username FROM admin_user WHERE role = 'admin'").fetchall() == [
            (username,),
        ]
        conn.execute(
            "CREATE TRIGGER admin_password_no_rewrite BEFORE UPDATE OF password_hash ON admin_user"
            " BEGIN SELECT RAISE(ABORT, 'unexpected password rewrite'); END"
        )
    for _ in range(2):
        with TestClient(create_app(second), base_url="https://coglink.test") as client:
            assert login(client, second_password) == 200
