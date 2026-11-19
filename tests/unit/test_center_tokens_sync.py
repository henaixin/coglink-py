"""R15：center 启动时把 `center.yaml` 里的 tokens 同步进库。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from coglink.center.__main__ import render_center_config
from coglink.center.tokens_sync import sync_tokens
from coglink.common.config import CenterConfig, load_center_config
from coglink.common.credentials import verify_secret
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
            assert row["max_uses"] == 1000000
            assert row["used_count"] == 0
            assert row["expires_at"] is None
            assert verify_secret(row["token_hash"], EDGE_TOKEN)

            principals = await forward.fetch_all("SELECT principal_id FROM principal")
            assert principals == []
            nodes = await knowledge.fetch_all("SELECT node_id FROM kb_node")
            assert nodes == []

        await _with_writers(tmp_path, work)

    asyncio.run(run())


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
