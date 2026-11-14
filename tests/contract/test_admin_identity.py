"""TOK-025 / TOK-026 与三个 Admin 设备身份端点的契约测试（`04` §7.3/§7.5，`11` §6.5/§6.6）。

这一层守住三件外部契约：

1. **权限**：`reset` / `restore` / `purge` 仅 `admin` 可调（`operator` 只读 → 403），
   凭据无效一律 401，且不因「token 在库里」而放行；
2. **幂等**：同一 `Idempotency-Key` 重放返回同一结果，不重复处理；
3. **审计**：写操作全部留痕（操作者、目标 `device_code`、原因、影响条数、来源 IP）。
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from coglink.center.admin.audit import AdminAudit
from coglink.common.time import to_rfc3339, utc_now

#: 逐字使用 `04` §7.3 的路径，不从实现常量 import。
RESET_PATH = "/api/v1/admin/edge/devices/{device_id}/reset"
RESTORE_PATH = "/api/v1/admin/edge/devices/{device_id}/restore"
PURGE_PATH = "/api/v1/admin/edge/devices/purge"
WS_EDGE_PATH = "/ws/v1/edge"


def _frame(entity_id: str, secret: str) -> dict[str, object]:
    return {
        "type": "register",
        "request_id": f"req-{uuid.uuid4().hex[:26]}",
        "role": "edge",
        "entity_id": entity_id,
        "secret": secret,
        "protocol": 1,
        "capabilities": ["exec"],
        "client_version": "1.0.0",
    }


def _purge(
    center: TestClient,
    *,
    headers: dict[str, str],
    body: dict[str, object],
    key: str | None = None,
) -> dict[str, object]:
    merged = dict(headers)
    if key is not None:
        merged["Idempotency-Key"] = key
    response = center.post(PURGE_PATH, headers=merged, json=body)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert isinstance(payload, dict)
    return payload


# ------------------------------------------------------------------ TOK-025


def test_tok_025(
    center: TestClient,
    query_db: Callable[..., list[tuple[object, ...]]],
    forward_db: Path,
    seed_devices: Callable[..., list[object]],
    admin_headers: dict[str, str],
    creds: dict[str, str],
) -> None:
    """`dry_run=true` 命中 12 台：只返回清单与计数，一条都不写库，设备仍能连。"""
    devices = seed_devices(count=12, last_seen_days_ago=100, created_days_ago=200)

    body = _purge(
        center,
        headers=admin_headers,
        body={"older_than_days": 90, "state": ["active"], "reason": "季度清理", "dry_run": True},
    )
    assert body["dry_run"] is True
    assert body["matched"] == 12
    assert body["truncated"] is False
    assert body["next_cursor"] is None
    affected = body["affected"]
    assert isinstance(affected, list)
    assert len(affected) == 12
    item = affected[0]
    assert isinstance(item, dict)
    assert set(item) == {"device_code", "last_seen_at", "days_since_seen"}
    assert item["days_since_seen"] >= 100

    # 库内 purged_at 全为 NULL：dry_run 不写库（判据原文）
    remaining = query_db(forward_db, "SELECT COUNT(*) FROM principal WHERE purged_at IS NOT NULL")[
        0
    ][0]
    assert remaining == 0

    # 设备仍可正常连：登记的 secret 未被动过
    with center.websocket_connect(WS_EDGE_PATH) as ws:
        ws.send_json(_frame(devices[0].device_id, creds["device_secret"]))
        assert ws.receive_json()["ok"] is True


# ------------------------------------------------------------------ TOK-026


def test_tok_026(
    center: TestClient,
    query_db: Callable[..., list[tuple[object, ...]]],
    forward_db: Path,
    admin_db: Path,
    seed_devices: Callable[..., list[object]],
    admin_headers: dict[str, str],
) -> None:
    """命中 500 台（上限 200）：`truncated=true` + `next_cursor`，只处理 200 台；同键重放不重复。"""
    seed_devices(count=500, last_seen_days_ago=100, created_days_ago=200)
    body = {"older_than_days": 90, "state": ["active"], "reason": "季度清理", "dry_run": False}
    key = "01J0000000000000000000000"

    first = _purge(center, headers=admin_headers, body=body, key=key)
    assert first["dry_run"] is False
    assert first["matched"] == 500
    assert first["purged"] == 200, "单次上限 purge_batch_limit=200"
    assert first["truncated"] is True
    assert isinstance(first["next_cursor"], str) and first["next_cursor"]
    assert len(first["affected"]) == 200

    purged_rows = query_db(
        forward_db, "SELECT COUNT(*) FROM principal WHERE purge_reason = 'manual'"
    )[0][0]
    assert purged_rows == 200

    # 同 Idempotency-Key 重放：返回同一结果，库里不再多处理一条
    replay = _purge(center, headers=admin_headers, body=body, key=key)
    assert replay == first
    assert (
        query_db(forward_db, "SELECT COUNT(*) FROM principal WHERE purge_reason = 'manual'")[0][0]
        == 200
    )
    audits = query_db(
        admin_db, "SELECT COUNT(*) FROM admin_audit WHERE action = 'edge.device.purge'"
    )[0][0]
    assert audits == 1, "重放不应产生第二条审计"


def test_tok_026_rejects_bad_window(center: TestClient, admin_headers: dict[str, str]) -> None:
    """`older_than_days < 1` → `E_INVALID_PARAMS`，不接受「清全部」。"""
    for value in (0, -1):
        response = center.post(
            PURGE_PATH,
            headers=admin_headers,
            json={
                "older_than_days": value,
                "state": ["active"],
                "reason": "清理",
                "dry_run": True,
            },
        )
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "E_INVALID_PARAMS"


def test_idempotency_key_conflict(
    center: TestClient, admin_headers: dict[str, str], seed_devices: Callable[..., list[object]]
) -> None:
    """同一个键配不同请求体 → `E_IDEMPOTENCY_CONFLICT`，不静默按旧结果返回。"""
    seed_devices(count=2, last_seen_days_ago=100, created_days_ago=200)
    key = "01J0000000000000000000001"
    _purge(
        center,
        headers=admin_headers,
        body={"older_than_days": 90, "state": ["active"], "reason": "清理", "dry_run": True},
        key=key,
    )
    response = center.post(
        PURGE_PATH,
        headers={**admin_headers, "Idempotency-Key": key},
        json={"older_than_days": 30, "state": ["active"], "reason": "清理", "dry_run": True},
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "E_IDEMPOTENCY_CONFLICT"


# -------------------------------------------------------------- 权限与审计


def test_missing_bearer_is_401(center: TestClient, creds: dict[str, str]) -> None:
    response = center.post(RESET_PATH.format(device_id=creds["edge_id"]), json={"reason": "转手"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "E_AUTH_UNAUTHORIZED"


def test_unknown_bearer_is_401(center: TestClient, creds: dict[str, str]) -> None:
    response = center.post(
        RESET_PATH.format(device_id=creds["edge_id"]),
        headers={"Authorization": "Bearer not-a-real-token"},
        json={"reason": "转手"},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "E_AUTH_UNAUTHORIZED"


def test_revoked_bearer_is_401(
    center: TestClient,
    admin_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
    creds: dict[str, str],
    admin_headers: dict[str, str],
) -> None:
    """`04` §7.4「所有 token 可撤销」：吊销后立刻 401，不因记录还在库里而放行。"""
    from coglink.common.time import utc_now_rfc3339

    conn = sqlite3.connect(admin_db, isolation_level=None)
    try:
        conn.execute(
            "UPDATE admin_token SET revoked_at = ? WHERE revoked_at IS NULL", (utc_now_rfc3339(),)
        )
    finally:
        conn.close()
    response = center.post(
        RESET_PATH.format(device_id=creds["edge_id"]),
        headers=admin_headers,
        json={"reason": "转手"},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "E_AUTH_UNAUTHORIZED"


def test_operator_is_forbidden(
    center: TestClient, creds: dict[str, str], operator_headers: dict[str, str]
) -> None:
    """`04` §7.4/§7.5：`operator` 只读，三个写端点一律 403。"""
    for path, body in (
        (RESET_PATH.format(device_id=creds["edge_id"]), {"reason": "转手"}),
        (RESTORE_PATH.format(device_id=creds["edge_id"]), {}),
        (PURGE_PATH, {"older_than_days": 30, "reason": "清理", "dry_run": True}),
    ):
        response = center.post(path, headers=operator_headers, json=body)
        assert response.status_code == 403, (path, response.text)
        assert response.json()["error"]["code"] == "E_AUTH_FORBIDDEN"


def test_reset_writes_audit(
    center: TestClient,
    admin_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
    creds: dict[str, str],
    admin_headers: dict[str, str],
) -> None:
    """`04` §7.5：`reset` 写审计（操作者、目标 `device_code`、原因、来源 IP）。"""
    response = center.post(
        RESET_PATH.format(device_id=creds["edge_id"]),
        headers=admin_headers,
        json={"reason": "凭据疑似泄露"},
    )
    assert response.status_code == 200, response.text
    rows = query_db(
        admin_db,
        "SELECT actor_type, action, resource_type, resource_id, result, detail_json, ip"
        " FROM admin_audit WHERE action = 'edge.device.reset'",
    )
    assert len(rows) == 1
    actor_type, action, resource_type, resource_id, result, detail_json, ip = rows[0]
    assert actor_type == "token"
    assert resource_type == "edge_device"
    assert resource_id == creds["edge_id"]
    assert result == "ok"
    assert "凭据疑似泄露" in str(detail_json)
    assert response.json()["device_code"] in str(detail_json)
    assert ip in ("testclient", "127.0.0.1")


def test_reset_rolls_back_business_when_audit_fails(
    center: TestClient,
    admin_headers: dict[str, str],
    forward_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
    creds: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """审计写失败时 `reset` 的 forward 事务整体回滚，设备状态不变。"""
    device_id = creds["edge_id"]

    async def fail_record(_self: AdminAudit, **_kwargs: object) -> None:
        raise RuntimeError("admin_audit unavailable")

    monkeypatch.setattr(AdminAudit, "record", fail_record)
    with pytest.raises(RuntimeError, match="admin_audit unavailable"):
        center.post(
            RESET_PATH.format(device_id=device_id),
            headers=admin_headers,
            json={"reason": "audit down"},
        )

    rows = query_db(
        forward_db,
        "SELECT enabled, reenroll_required_at FROM principal WHERE role = 'edge' AND entity_id = ?",
        (device_id,),
    )
    assert rows == [(1, None)]


def test_reset_unknown_device_is_404(center: TestClient, admin_headers: dict[str, str]) -> None:
    response = center.post(
        RESET_PATH.format(device_id="dev-00000000000000000000000000000000"),
        headers=admin_headers,
        json={"reason": "转手"},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_DEVICE_NOT_FOUND"


def test_restore_keeps_device_secret(
    center: TestClient, creds: dict[str, str], admin_headers: dict[str, str]
) -> None:
    """`05` §3.1.2(3)：restore 清状态字段、**保留原 `device_secret`**，设备立即可连。"""
    reset = center.post(
        RESET_PATH.format(device_id=creds["edge_id"]),
        headers=admin_headers,
        json={"reason": "误操作"},
    )
    assert reset.status_code == 200

    restored = center.post(
        RESTORE_PATH.format(device_id=creds["edge_id"]), headers=admin_headers, json={}
    )
    assert restored.status_code == 200, restored.text
    assert restored.json()["state"] == "active"

    with center.websocket_connect(WS_EDGE_PATH) as ws:
        ws.send_json(_frame(creds["edge_id"], creds["device_secret"]))
        assert ws.receive_json()["ok"] is True


@pytest.mark.parametrize("field", ["reason"])
def test_reset_requires_reason(
    center: TestClient, creds: dict[str, str], admin_headers: dict[str, str], field: str
) -> None:
    """`04` §7.5 第 3 条：重置必须填原因，空原因按 `E_INVALID_PARAMS` 拒绝。"""
    response = center.post(
        RESET_PATH.format(device_id=creds["edge_id"]), headers=admin_headers, json={field: ""}
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "E_INVALID_PARAMS"


def test_purge_skips_online_devices(
    center: TestClient,
    forward_db: Path,
    seed_devices: Callable[..., list[object]],
    admin_headers: dict[str, str],
    creds: dict[str, str],
) -> None:
    """`11` §6.6 第 1 条规则：在线设备一律跳过，计入 `skipped_online`。

    时钟漂移或 `last_seen_at` 延迟都会让「很久没连」的设备其实正在连，清理它是可避免的
    现场事故，所以这条不是优化而是安全阀。
    """
    devices = seed_devices(count=3, last_seen_days_ago=100, created_days_ago=200)
    online_device = devices[0]

    with center.websocket_connect(WS_EDGE_PATH) as ws:
        ws.send_json(_frame(online_device.device_id, creds["device_secret"]))
        assert ws.receive_json()["ok"] is True
        # 注册会刷新 `last_seen_at`；这里把它改回 100 天前，模拟「连接挂了两百天且心跳没落库」
        # 或时钟漂移——正是文档要求「在线设备一律跳过」的那个场景。
        conn = sqlite3.connect(forward_db, isolation_level=None)
        try:
            conn.execute(
                "UPDATE principal SET last_seen_at = ? WHERE entity_id = ?",
                (to_rfc3339(utc_now() - timedelta(days=100)), online_device.device_id),
            )
        finally:
            conn.close()

        body = _purge(
            center,
            headers=admin_headers,
            body={"older_than_days": 90, "reason": "清理", "dry_run": True},
        )

    assert body["matched"] == 3
    assert body["skipped_online"] == 1
    assert online_device.device_code not in {item["device_code"] for item in body["affected"]}
    assert len(body["affected"]) == 2


def test_purge_cursor_moves_the_window(
    center: TestClient, seed_devices: Callable[..., list[object]], admin_headers: dict[str, str]
) -> None:
    """`next_cursor` 必须能被下一次请求消费：否则它只是响应里一个好看的字段。"""
    seed_devices(count=1, last_seen_days_ago=102, created_days_ago=300)
    middle = seed_devices(count=1, last_seen_days_ago=101, created_days_ago=300)[0]
    newest = seed_devices(count=1, last_seen_days_ago=100, created_days_ago=300)[0]

    body = _purge(
        center,
        headers=admin_headers,
        body={
            "older_than_days": 90,
            "reason": "清理",
            "dry_run": True,
            "cursor": middle.device_id,
        },
    )
    codes = {item["device_code"] for item in body["affected"]}
    assert codes == {newest.device_code}, "游标之前的记录不应再出现在下一页"


def test_purge_rejects_unknown_cursor(center: TestClient, admin_headers: dict[str, str]) -> None:
    """拿一个不存在的 `device_id` 当游标 → `E_INVALID_PARAMS`，不静默返回空页。"""
    response = center.post(
        PURGE_PATH,
        headers=admin_headers,
        json={
            "older_than_days": 90,
            "reason": "清理",
            "dry_run": True,
            "cursor": "dev-00000000000000000000000000000000",
        },
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "E_INVALID_PARAMS"


def test_purge_only_touches_the_requested_state(
    center: TestClient,
    forward_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
    seed_devices: Callable[..., list[object]],
    admin_headers: dict[str, str],
) -> None:
    """`state` 默认只清 `active`：`disabled` 必须显式传，不能被一次操作顺手埋掉。"""
    seed_devices(count=1, last_seen_days_ago=100, created_days_ago=200)
    disabled = seed_devices(count=1, last_seen_days_ago=100, created_days_ago=200, enabled=0)[0]

    active_only = _purge(
        center,
        headers=admin_headers,
        body={"older_than_days": 90, "reason": "清理", "dry_run": False},
    )
    assert active_only["purged"] == 1

    still_there = query_db(
        forward_db, "SELECT purged_at FROM principal WHERE entity_id = ?", (disabled.device_id,)
    )[0][0]
    assert still_there is None

    explicit = _purge(
        center,
        headers=admin_headers,
        body={
            "older_than_days": 90,
            "state": ["disabled"],
            "reason": "清理",
            "dry_run": False,
        },
    )
    assert explicit["purged"] == 1
    assert (
        query_db(
            forward_db,
            "SELECT purged_at FROM principal WHERE entity_id = ?",
            (disabled.device_id,),
        )[0][0]
        is not None
    )


def test_restore_unknown_device_is_404(center: TestClient, admin_headers: dict[str, str]) -> None:
    response = center.post(
        RESTORE_PATH.format(device_id="dev-00000000000000000000000000000000"),
        headers=admin_headers,
        json={},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_DEVICE_NOT_FOUND"


def test_reset_replay_does_not_reaudit(
    center: TestClient,
    admin_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
    creds: dict[str, str],
    admin_headers: dict[str, str],
) -> None:
    """同一 `Idempotency-Key` 重放 `reset`：回同一结果，不写第二条审计。"""
    key = "01J0000000000000000000002"
    headers = {**admin_headers, "Idempotency-Key": key}
    first = center.post(
        RESET_PATH.format(device_id=creds["edge_id"]),
        headers=headers,
        json={"reason": "转手"},
    )
    assert first.status_code == 200
    replay = center.post(
        RESET_PATH.format(device_id=creds["edge_id"]),
        headers=headers,
        json={"reason": "转手"},
    )
    assert replay.status_code == 200
    assert replay.json() == first.json()
    audits = query_db(
        admin_db, "SELECT COUNT(*) FROM admin_audit WHERE action = 'edge.device.reset'"
    )[0][0]
    assert audits == 1
