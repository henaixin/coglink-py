"""R15：center 启动时把 `center.yaml` 里的 tokens 同步进库。"""

from __future__ import annotations

import asyncio
import sqlite3
import uuid
from pathlib import Path

import yaml
from starlette.testclient import TestClient

from coglink.center.__main__ import render_center_config
from coglink.center.app import create_app
from coglink.center.tokens_sync import sync_tokens
from coglink.common.config import CenterConfig, load_center_config
from coglink.common.credentials import fingerprint_secret, verify_secret
from coglink.common.db import Database, SingleWriter, default_migrations_dir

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

    config = load_center_config(config_path)
    # Model an old deployment just before it reaches the new ceiling.
    with TestClient(create_app(config)), sqlite3.connect(config.storage.forward_db) as conn:
        conn.execute("UPDATE edge_enroll_token SET max_uses = 1000000, used_count = 4999")

    with TestClient(create_app(config)) as center:
        with sqlite3.connect(config.storage.forward_db) as conn:
            assert conn.execute(
                "SELECT max_uses, used_count FROM edge_enroll_token"
            ).fetchone() == (5000, 4999)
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

    with TestClient(create_app(config)) as center:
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
        with sqlite3.connect(config.storage.forward_db) as conn:
            assert conn.execute(
                "SELECT max_uses, used_count FROM edge_enroll_token"
            ).fetchone() == (5000, 5000)
            assert conn.execute(
                "SELECT COUNT(*) FROM edge_enroll_event WHERE result = 'rejected'"
            ).fetchone() == (1,)
            assert conn.execute(
                "SELECT COUNT(*) FROM principal WHERE role = 'edge'"
            ).fetchone() == (1,)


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
