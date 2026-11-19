"""启动时把 `center.yaml` 里的 tokens 同步进库（R15）。

改 yaml → 重启即可换 token：配置是唯一入口，库里只保留派生结果。
固定 id 让重复同步天然幂等；token 未变时整行不写，`created_at` 保持不变。
"""

from __future__ import annotations

from coglink.common.config import CenterConfig
from coglink.common.credentials import hash_secret
from coglink.common.db import SingleWriter
from coglink.common.time import utc_now_rfc3339

#: 配置驱动的固定身份，避免每次启动换 id 产生孤儿行。
CLIENT_ID = "config-client"
ENROLL_ID = "config-edge-enroll"


async def sync_tokens(
    config: CenterConfig,
    *,
    forward_db: SingleWriter,
    knowledge_db: SingleWriter,
) -> None:
    """把配置里的 token 同步进 forward / knowledge 两库；未配置的项不碰。"""
    tokens = config.tokens
    if tokens is None:
        return
    if tokens.client:
        await _sync_client(forward_db, knowledge_db, tokens.client)
    if tokens.edge_enroll:
        await _sync_edge_enroll(forward_db, tokens.edge_enroll)


async def _sync_client(forward_db: SingleWriter, knowledge_db: SingleWriter, token: str) -> None:
    digest = hash_secret(token)
    row = await forward_db.fetch_one(
        "SELECT role, entity_id, name, secret_hash, enabled FROM principal WHERE principal_id = ?",
        (CLIENT_ID,),
    )
    if row is None:
        await forward_db.execute(
            "INSERT INTO principal"
            " (principal_id, role, entity_id, name, secret_hash, enabled, created_at)"
            " VALUES (?, 'client', ?, ?, ?, 1, ?)",
            (CLIENT_ID, CLIENT_ID, CLIENT_ID, digest, utc_now_rfc3339()),
        )
    elif (
        row["role"] != "client"
        or row["entity_id"] != CLIENT_ID
        or row["name"] != CLIENT_ID
        or row["secret_hash"] != digest
        or row["enabled"] != 1
    ):
        await forward_db.execute(
            "UPDATE principal SET role = 'client', entity_id = ?, name = ?,"
            " secret_hash = ?, enabled = 1 WHERE principal_id = ?",
            (CLIENT_ID, CLIENT_ID, digest, CLIENT_ID),
        )

    node = await knowledge_db.fetch_one(
        "SELECT name, enabled FROM kb_node WHERE node_id = ?", (CLIENT_ID,)
    )
    if node is None:
        await knowledge_db.execute(
            "INSERT INTO kb_node (node_id, name, enabled, created_at) VALUES (?, ?, 1, ?)",
            (CLIENT_ID, CLIENT_ID, utc_now_rfc3339()),
        )
    elif node["name"] != CLIENT_ID or node["enabled"] != 1:
        await knowledge_db.execute(
            "UPDATE kb_node SET name = ?, enabled = 1 WHERE node_id = ?",
            (CLIENT_ID, CLIENT_ID),
        )


async def _sync_edge_enroll(forward_db: SingleWriter, token: str) -> None:
    digest = hash_secret(token)
    row = await forward_db.fetch_one(
        "SELECT token_hash, batch_label, enabled, max_uses, used_count, expires_at"
        " FROM edge_enroll_token WHERE enroll_id = ?",
        (ENROLL_ID,),
    )
    if row is None:
        await forward_db.execute(
            "INSERT INTO edge_enroll_token"
            " (enroll_id, token_hash, batch_label, enabled, max_uses, used_count,"
            " expires_at, created_at)"
            " VALUES (?, ?, 'config', 1, 1000000, 0, NULL, ?)",
            (ENROLL_ID, digest, utc_now_rfc3339()),
        )
    elif (
        row["token_hash"] != digest
        or row["batch_label"] != "config"
        or row["enabled"] != 1
        or row["max_uses"] != 1000000
        or row["used_count"] != 0
        or row["expires_at"] is not None
    ):
        await forward_db.execute(
            "UPDATE edge_enroll_token SET token_hash = ?, batch_label = 'config',"
            " enabled = 1, max_uses = 1000000, used_count = 0, expires_at = NULL"
            " WHERE enroll_id = ?",
            (digest, ENROLL_ID),
        )
