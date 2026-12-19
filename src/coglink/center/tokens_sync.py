"""启动时把 `center.yaml` 里的 tokens 同步进库（R15 / R20）。

改 yaml → 重启即可同步配置中的令牌与登录密码。
固定身份沿用原记录，管理令牌按指纹保留到期与撤销状态。

R20：控制端身份可以随部署生成（`tokens.client_id`）。`principal` 行固定（`principal_id`
不变），改动时**就地更新** `entity_id`，不会让设备配额统计把同一个人算成两台；
`kb_node` 按新 id 新建一行，旧节点保留（与 `create-client-token` 同口径，不删以免
连带丢已发布内容）。
"""

from __future__ import annotations

import sqlite3
from datetime import timedelta

from coglink.center.admin.tokens import TOKEN_PREFIX_LENGTH
from coglink.common.config import CenterAdmin, CenterConfig
from coglink.common.credentials import (
    CredentialError,
    PasswordPolicyError,
    fingerprint_secret,
    hash_secret,
    validate_admin_password,
    verify_secret,
)
from coglink.common.db import SingleWriter
from coglink.common.enrollment import DEFAULT_MAX_USES
from coglink.common.ids import new_ulid
from coglink.common.time import to_rfc3339, utc_now, utc_now_rfc3339

#: 配置驱动的固定 principal 行；`entity_id` 可由 `tokens.client_id` 覆盖。
CLIENT_ID = "config-client"
ENROLL_ID = "config-edge-enroll"


def validate_startup_credentials(config: CenterConfig) -> None:
    errors = []
    tokens = config.tokens
    zeros = "0" * 32
    if tokens is not None and (
        tokens.edge_enroll == f"edge_enroll-{zeros}" or tokens.admin == f"admin-{zeros}"
    ):
        errors.append("请替换 <包目录>/center.yaml 的 tokens.edge_enroll 与 tokens.admin")
    if config.admin is not None:
        password = config.admin.password.get_secret_value()
        try:
            validate_admin_password(password)
        except PasswordPolicyError as exc:
            reason = "密码仍为默认值，" if password == "coglink" else ""
            errors.append(f"请设置 center.yaml 的 admin.password：{reason}{exc.message}")
    if errors:
        raise CredentialError("\n".join(errors))


async def sync_admin(config: CenterConfig, admin_db: SingleWriter) -> None:
    admin = config.admin
    token = config.tokens.admin if config.tokens is not None else None
    if admin is None and token is None:
        return

    def work(conn: sqlite3.Connection) -> None:
        if admin is not None:
            _sync_admin_password(conn, admin)
        if token is not None:
            now = utc_now()
            conn.execute(
                "INSERT INTO admin_token"
                " (token_id, name, token_hash, role, enabled, created_at, prefix, expires_at)"
                " VALUES (?, 'config-admin', ?, 'admin', 1, ?, ?, ?)"
                " ON CONFLICT(token_hash) DO NOTHING",
                (
                    new_ulid(),
                    fingerprint_secret(token),
                    to_rfc3339(now),
                    token[:TOKEN_PREFIX_LENGTH],
                    to_rfc3339(now + timedelta(days=config.security.admin_token_ttl_days)),
                ),
            )

    await admin_db.transaction(work)


def _sync_admin_password(conn: sqlite3.Connection, admin: CenterAdmin) -> None:
    password = admin.password.get_secret_value()
    row = conn.execute(
        "SELECT user_id, password_hash FROM admin_user WHERE role = 'admin'"
        " ORDER BY (username = ?) DESC, enabled DESC, created_at, user_id LIMIT 1",
        (admin.username,),
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO admin_user (user_id, username, password_hash, role, enabled, created_at)"
            " VALUES (?, ?, ?, 'admin', 1, ?)",
            (new_ulid(), admin.username, hash_secret(password), utc_now_rfc3339()),
        )
    elif not verify_secret(str(row["password_hash"]), password):
        conn.execute(
            "UPDATE admin_user SET password_hash = ? WHERE user_id = ?",
            (hash_secret(password), row["user_id"]),
        )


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
        "SELECT token_hash, batch_label, enabled, max_uses, expires_at"
        " FROM edge_enroll_token WHERE enroll_id = ?",
        (ENROLL_ID,),
    )
    if row is None:
        await forward_db.execute(
            "INSERT INTO edge_enroll_token"
            " (enroll_id, token_hash, batch_label, enabled, max_uses, used_count,"
            " expires_at, created_at)"
            " VALUES (?, ?, 'config', 1, ?, 0, NULL, ?)",
            (ENROLL_ID, digest, DEFAULT_MAX_USES, utc_now_rfc3339()),
        )
    elif (
        row["token_hash"] != digest
        or row["batch_label"] != "config"
        or row["enabled"] != 1
        or row["max_uses"] != DEFAULT_MAX_USES
        or row["expires_at"] is not None
    ):
        await forward_db.execute(
            "UPDATE edge_enroll_token SET token_hash = ?, batch_label = 'config',"
            " enabled = 1, max_uses = ?, expires_at = NULL,"
            " used_count = CASE WHEN token_hash = ? THEN used_count ELSE 0 END"
            " WHERE enroll_id = ?",
            (digest, DEFAULT_MAX_USES, digest, ENROLL_ID),
        )
