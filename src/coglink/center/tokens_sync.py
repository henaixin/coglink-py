"""启动时把 `center.yaml` 里的 tokens 同步进库（R15 / R20）。

改 yaml → 重启即可换 token：配置是唯一入口，库里只保留派生结果。
`principal_id` 固定，重复同步天然幂等；token 未变时整行不写，`created_at` 保持不变。

R20：控制端身份可以随部署生成（`tokens.client_id`）。`principal` 行固定（`principal_id`
不变），改动时**就地更新** `entity_id`，不会让设备配额统计把同一个人算成两台；
`kb_node` 按新 id 新建一行，旧节点保留（与 `create-client-token` 同口径，不删以免
连带丢已发布内容）。
"""

from __future__ import annotations

from coglink.common.config import CenterConfig
from coglink.common.credentials import fingerprint_secret, hash_secret
from coglink.common.db import SingleWriter
from coglink.common.limits import BUNDLED_TOKEN_MAX_USES
from coglink.common.time import utc_now_rfc3339

#: 配置驱动的固定 principal 行；`entity_id` 可由 `tokens.client_id` 覆盖。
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
        await _sync_client(forward_db, knowledge_db, tokens.client, tokens.client_id)
    if tokens.edge_enroll:
        await _sync_edge_enroll(forward_db, tokens.edge_enroll)


async def _sync_client(
    forward_db: SingleWriter,
    knowledge_db: SingleWriter,
    token: str,
    client_id: str | None,
) -> None:
    entity_id = client_id or CLIENT_ID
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
            (CLIENT_ID, entity_id, entity_id, digest, utc_now_rfc3339()),
        )
    else:
        previous_entity = str(row["entity_id"])
        # 名字是管理员可改的展示字段：只有“自动名”（等于旧 entity_id/principal_id）
        # 才跟着身份轮换走，管理员改过的名字在重启后保留。
        name = row["name"]
        if name is None or name in (previous_entity, CLIENT_ID):
            name = entity_id
        if (
            row["role"] != "client"
            or previous_entity != entity_id
            or row["secret_hash"] != digest
            or name != row["name"]
        ):
            # 不写 enabled：管理员在页面上停用的 client 不能因为重启被重新启用。
            await forward_db.execute(
                "UPDATE principal SET role = 'client', entity_id = ?, name = ?,"
                " secret_hash = ? WHERE principal_id = ?",
                (entity_id, name, digest, CLIENT_ID),
            )

    node = await knowledge_db.fetch_one(
        "SELECT name, enabled FROM kb_node WHERE node_id = ?", (entity_id,)
    )
    if node is None:
        await knowledge_db.execute(
            "INSERT INTO kb_node (node_id, name, enabled, created_at) VALUES (?, ?, 1, ?)",
            (entity_id, entity_id, utc_now_rfc3339()),
        )
    else:
        # 同上：保留管理员改过的显示名与启停状态。
        previous_name = node["name"]
        name = previous_name
        if name is None or name in (entity_id, CLIENT_ID):
            name = entity_id
        if name != previous_name:
            await knowledge_db.execute(
                "UPDATE kb_node SET name = ? WHERE node_id = ?", (name, entity_id)
            )


async def _sync_edge_enroll(forward_db: SingleWriter, token: str) -> None:
    digest = fingerprint_secret(token)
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
            " VALUES (?, ?, 'config', 1, ?, 0, NULL, ?)",
            (ENROLL_ID, digest, BUNDLED_TOKEN_MAX_USES, utc_now_rfc3339()),
        )
    elif (
        row["token_hash"] != digest
        or row["batch_label"] != "config"
        or row["enabled"] != 1
        or row["max_uses"] != BUNDLED_TOKEN_MAX_USES
        or row["expires_at"] is not None
    ):
        # R30：`used_count` 不参与一致性判断、也不在 UPDATE 里重置——额度是累计消耗，
        # 重启/改配置后必须保留已用量，否则 5000 永不到期。换 token 只换哈希，
        # 已用量同样保留（额度属于这一行，不随令牌值重置）。
        await forward_db.execute(
            "UPDATE edge_enroll_token SET token_hash = ?, batch_label = 'config',"
            " enabled = 1, max_uses = ?, expires_at = NULL"
            " WHERE enroll_id = ?",
            (digest, BUNDLED_TOKEN_MAX_USES, ENROLL_ID),
        )
