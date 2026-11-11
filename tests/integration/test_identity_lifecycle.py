"""TOK-019~024a、DB-010：设备身份作废、换码与配额淘汰（`05` §3.1.2）。

全部走真 HTTP / 真 WS / 真 SQLite：`reset` 走 Admin API、`register` 走 WS、`enroll` 走
HTTP，结果直接查库断言。判据文字见 `specs/R1-P0P1.md` §2，输入取值见 `10` §9.2。

三条实现边界（对应判据的关键分句）：

- TOK-019 的「不是 `E_AUTH_UNAUTHORIZED`」只能靠「状态判定先于密码比对」满足，
  所以用例用**正确的**旧 `device_secret` 连打 100 次；若实现把密码比对放前面，
  会拿到 `ok=true`（身份被恢复）或 `E_AUTH_UNAUTHORIZED`，两种都判红。
- TOK-020 的请求**故意不带** `rotate_identity`：幂等分支若吃掉换码，这里会拿回原码。
- TOK-024a 的「冷却期内 enroll 仍被拒」用淘汰后立刻 enroll 触发，冷却期取默认 24 小时。
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from coglink.common.time import to_rfc3339, utc_now

#: 逐字使用外部契约里的路径，不从实现常量 import——路径漂移必须让测试红。
ENROLL_PATH = "/api/v1/edge/enroll"
WS_EDGE_PATH = "/ws/v1/edge"
RESET_PATH = "/api/v1/admin/edge/devices/{device_id}/reset"
RESTORE_PATH = "/api/v1/admin/edge/devices/{device_id}/restore"
PURGE_PATH = "/api/v1/admin/edge/devices/purge"

#: `10` §9.2 的输入取值：配额 100。
QUOTA = 100


def _install_id() -> str:
    return str(uuid.uuid4())


def _frame(entity_id: str, secret: str) -> dict[str, object]:
    """`05` §3.2 的 register 帧（字段与契约示例一致）。"""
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


def _register_rejection(center: TestClient, *, entity_id: str, secret: str) -> dict[str, object]:
    """发一帧 register，返回错误对象，并断言连接随即被关闭（WS 未建立）。"""
    with center.websocket_connect(WS_EDGE_PATH) as ws:
        ws.send_json(_frame(entity_id, secret))
        reply = ws.receive_json()
        assert isinstance(reply, dict)
        assert reply["type"] == "registered"
        assert reply["ok"] is False
        error = reply["error"]
        assert isinstance(error, dict)
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    return error


def _enroll(
    center: TestClient, *, token: str, install_id: str, rotate: bool = False
) -> dict[str, object]:
    response = center.post(
        ENROLL_PATH,
        json={
            "edge_token": token,
            "install_id": install_id,
            "client_version": "1.0.0",
            "rotate_identity": rotate,
        },
    )
    assert response.status_code in (200, 201), response.text
    body = response.json()
    assert isinstance(body, dict)
    return body


def _reset(
    center: TestClient, *, device_id: str, headers: dict[str, str], reason: str = "设备退租"
) -> dict[str, object]:
    response = center.post(
        RESET_PATH.format(device_id=device_id), headers=headers, json={"reason": reason}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert isinstance(body, dict)
    return body


def _rows(forward_db: Path, sql: str, params: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        return [tuple(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


# ---------------------------------------------------------------- TOK-019 / DB-010


def test_tok_019(
    center: TestClient, forward_db: Path, creds: dict[str, str], admin_headers: dict[str, str]
) -> None:
    """reset 后连打 100 次：每次都 `E_DEVICE_RESET`，一次 WS 都没建立（S22）。"""
    with center.websocket_connect(WS_EDGE_PATH) as ws:
        ws.send_json(_frame(creds["edge_id"], creds["device_secret"]))
        assert ws.receive_json()["ok"] is True

    body = _reset(center, device_id=creds["edge_id"], headers=admin_headers)
    assert body["device_id"] == creds["edge_id"]
    assert body["device_code"]
    assert body["reenroll_required_at"]
    # `ws_disconnected` 在 test_reset_disconnects_the_live_ws 里单独判：那里连接还开着。

    for _ in range(100):
        error = _register_rejection(
            center, entity_id=creds["edge_id"], secret=creds["device_secret"]
        )
        assert error["code"] == "E_DEVICE_RESET", error
        assert error["retryable"] is False
        details = error["details"]
        assert isinstance(details, dict)
        assert details["next_action"] == "reenroll"
        assert details["reenroll"] is True

    # 这一条才是「状态判定先于密码比对」的判别点：密码是**错的**，仍然必须是
    # `E_DEVICE_RESET` 而不是 `E_AUTH_UNAUTHORIZED`。若实现把 secret 比对放在前面，
    # 上面 100 条（密码正确）照样全绿，只有这条会红。
    wrong = _register_rejection(
        center, entity_id=creds["edge_id"], secret="definitely-not-the-secret"
    )
    assert wrong["code"] == "E_DEVICE_RESET", wrong

    # 库里状态：`reenroll_required_at` 非空 + `enabled=0`（`05` §3.1.2(1) 第 1 步）
    enabled, reenroll = _rows(
        forward_db,
        "SELECT enabled, reenroll_required_at FROM principal WHERE entity_id = ?",
        (creds["edge_id"],),
    )[0]
    assert enabled == 0
    assert reenroll is not None


def test_reset_disconnects_the_live_ws(
    center: TestClient, creds: dict[str, str], admin_headers: dict[str, str]
) -> None:
    """`05` §3.1.2(1) 第 2 步：reset 要断开该设备现有的 WS，不能等它自己掉线。"""
    with center.websocket_connect(WS_EDGE_PATH) as ws:
        ws.send_json(_frame(creds["edge_id"], creds["device_secret"]))
        assert ws.receive_json()["ok"] is True
        _reset(center, device_id=creds["edge_id"], headers=admin_headers)
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()


def test_db_010(
    center: TestClient, forward_db: Path, creds: dict[str, str], enroll_batch: Callable[..., str]
) -> None:
    """换码后 `install_id` 只指向新记录，`uq_principal_install` 存在且全库无重复（DB-010）。"""
    token = "batch-token-db010"
    enroll_batch(raw_token=token)
    install_id = _install_id()
    first = _enroll(center, token=token, install_id=install_id)
    await_rotate = _enroll(center, token=token, install_id=install_id, rotate=True)

    old = _rows(
        forward_db,
        "SELECT install_id, enabled, superseded_by, device_code FROM principal WHERE entity_id = ?",
        (first["device_id"],),
    )[0]
    new = _rows(
        forward_db,
        "SELECT install_id, device_code FROM principal WHERE entity_id = ?",
        (await_rotate["device_id"],),
    )[0]

    assert old[0] is None, "旧记录的 install_id 必须置 NULL"
    assert old[1] == 0
    assert old[2] == await_rotate["device_id"]
    assert new[0] == install_id
    assert old[3] != new[1], "两条记录的 device_code 必须各不相同"

    indexes = {
        row[0] for row in _rows(forward_db, "SELECT name FROM sqlite_master WHERE type = 'index'")
    }
    assert "uq_principal_install" in indexes
    duplicates = _rows(
        forward_db,
        "SELECT install_id, COUNT(*) FROM principal WHERE install_id IS NOT NULL"
        " GROUP BY install_id HAVING COUNT(*) > 1",
    )
    assert duplicates == []


# ---------------------------------------------------------------- TOK-020 / TOK-021


def test_tok_020(
    center: TestClient,
    forward_db: Path,
    enroll_batch: Callable[..., str],
    admin_headers: dict[str, str],
) -> None:
    """reset 后同 `install_id` 重新 enroll（不带 `rotate_identity`）→ 强制换码。"""
    token = "batch-token-tok020"
    enroll_batch(raw_token=token)
    install_id = _install_id()
    first = _enroll(center, token=token, install_id=install_id)
    assert first["status"] == "registered"

    _reset(center, device_id=str(first["device_id"]), headers=admin_headers)

    second = _enroll(center, token=token, install_id=install_id)
    assert second["status"] == "registered"
    assert second["device_code"] != first["device_code"]
    assert second["device_id"] != first["device_id"]

    old = _rows(
        forward_db,
        "SELECT enabled, superseded_by, install_id FROM principal WHERE entity_id = ?",
        (first["device_id"],),
    )[0]
    assert old[0] == 0
    assert old[1] == second["device_id"]
    assert old[2] is None
    holders = _rows(
        forward_db, "SELECT COUNT(*) FROM principal WHERE install_id = ?", (install_id,)
    )[0][0]
    assert holders == 1


def test_tok_021(center: TestClient, forward_db: Path, enroll_batch: Callable[..., str]) -> None:
    """`rotate_identity=true` 且未被 reset：也必须换码（幂等不能吃掉换码）。"""
    token = "batch-token-tok021"
    enroll_batch(raw_token=token)
    install_id = _install_id()
    first = _enroll(center, token=token, install_id=install_id)

    rotated = _enroll(center, token=token, install_id=install_id, rotate=True)
    assert rotated["status"] == "registered"
    assert rotated["device_code"] != first["device_code"]

    old = _rows(
        forward_db,
        "SELECT enabled, superseded_by, install_id, reenroll_required_at FROM principal"
        " WHERE entity_id = ?",
        (first["device_id"],),
    )[0]
    assert old[0] == 0
    assert old[1] == rotated["device_id"]
    assert old[2] is None
    assert old[3] is None, "这条路径没有 reset 过，旧记录不应带 reenroll_required_at"


# ---------------------------------------------------------------- TOK-022 / TOK-023


def test_tok_022(
    quota_center: TestClient,
    forward_db: Path,
    seed_devices: Callable[..., list[object]],
    enroll_batch: Callable[..., str],
) -> None:
    """配额满、存在宽限期外旧设备：第 101 台登记成功，淘汰「从未连过但登记最久」那台。"""
    # 99 台 + 夹具自带的 dev-1 = 100 台（配额正好满）
    recent = seed_devices(count=QUOTA - 6, last_seen_days_ago=1 / 24, created_days_ago=10)
    stale = seed_devices(count=3, last_seen_days_ago=30, created_days_ago=60)
    zombies = seed_devices(count=2, last_seen_days_ago=None, created_days_ago=40)
    assert len(recent) + len(stale) + len(zombies) == QUOTA - 1

    token = "batch-token-tok022"
    enroll_batch(raw_token=token)
    newcomer = _enroll(quota_center, token=token, install_id=_install_id())
    assert newcomer["status"] == "registered"

    evicted = _rows(
        forward_db,
        "SELECT entity_id, purge_reason, evicted_by_device_id, last_seen_at FROM principal"
        " WHERE purge_reason = 'quota'",
    )
    assert len(evicted) == 1, "need=1，只应淘汰一台"
    entity_id, reason, evicted_by, last_seen = evicted[0]
    assert reason == "quota"
    assert evicted_by == newcomer["device_id"]
    assert last_seen is None, "被淘汰的必须是「从未连过」那台，而不是 30 天前还连过的"
    assert entity_id in {item.device_id for item in zombies}
    assert entity_id not in {item.device_id for item in stale}

    enabled = _rows(
        forward_db,
        "SELECT COUNT(*) FROM principal WHERE role = 'edge' AND enabled = 1 AND purged_at IS NULL",
    )[0][0]
    assert enabled == QUOTA


def test_tok_023(
    quota_center: TestClient,
    forward_db: Path,
    seed_devices: Callable[..., list[object]],
    enroll_batch: Callable[..., str],
) -> None:
    """全部设备 1 小时内连过：第 101 台 `E_EDGE_QUOTA`，一条都不淘汰（S23）。"""
    seed_devices(count=QUOTA - 1, last_seen_days_ago=1 / 24, created_days_ago=10)

    token = "batch-token-tok023"
    enroll_batch(raw_token=token)
    response = quota_center.post(
        ENROLL_PATH,
        json={"edge_token": token, "install_id": _install_id(), "client_version": "1.0.0"},
    )
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "E_EDGE_QUOTA"
    assert error["retryable"] is False
    assert error["details"] == {"max_devices": QUOTA, "current": QUOTA, "evictable": 0}

    enabled = _rows(
        forward_db,
        "SELECT COUNT(*) FROM principal WHERE role = 'edge' AND enabled = 1 AND purged_at IS NULL",
    )[0][0]
    assert enabled == QUOTA
    assert (
        _rows(forward_db, "SELECT COUNT(*) FROM principal WHERE purge_reason = 'quota'")[0][0] == 0
    )


# -------------------------------------------------------------------- TOK-024a


def test_tok_024a(
    quota_center: TestClient,
    forward_db: Path,
    seed_devices: Callable[..., list[object]],
    enroll_batch: Callable[..., str],
    creds: dict[str, str],
) -> None:
    """被淘汰的设备：注册得 `E_DEVICE_EVICTED`，冷却期内手动 enroll 仍被拒。"""
    seed_devices(count=QUOTA - 2, last_seen_days_ago=1 / 24, created_days_ago=10)
    victim = seed_devices(
        count=1, last_seen_days_ago=30, created_days_ago=60, with_install_id=True
    )[0]
    assert victim.install_id is not None

    token = "batch-token-tok024"
    enroll_batch(raw_token=token)
    newcomer = _enroll(quota_center, token=token, install_id=_install_id())
    assert newcomer["status"] == "registered"

    purged = _rows(
        forward_db,
        "SELECT purge_reason FROM principal WHERE entity_id = ?",
        (victim.device_id,),
    )[0]
    assert purged[0] == "quota", "夹具必须真的被淘汰，否则这条用例什么都没验"

    error = _register_rejection(
        quota_center, entity_id=victim.device_id, secret=creds["device_secret"]
    )
    assert error["code"] == "E_DEVICE_EVICTED"
    assert error["retryable"] is False
    details = error["details"]
    assert isinstance(details, dict)
    assert details["next_action"] == "contact_vendor"

    # 冷却期（默认 24 小时）内重新 enroll：直接拒绝，不能靠自愈挤掉别人
    response = quota_center.post(
        ENROLL_PATH,
        json={
            "edge_token": token,
            "install_id": victim.install_id,
            "client_version": "1.0.0",
            "rotate_identity": True,
        },
    )
    assert response.status_code == 401, response.text
    assert response.json()["error"]["code"] == "E_DEVICE_EVICTED"


# --------------------------------------- R1-01 配额淘汰后、冷却期外的重登必须换码


def test_quota_evicted_device_re_enrolls_with_new_identity_after_cooldown(
    quota_center: TestClient,
    forward_db: Path,
    seed_devices: Callable[..., list[object]],
    enroll_batch: Callable[..., str],
) -> None:
    """配额淘汰是自动发生的：冷却期过后，同一 `install_id` 必须换到**新身份**（R1-01）。

    缺陷形态是「空成功」：不带 `rotate_identity` 的重登落入幂等分支，回 200 + 旧设备码，
    而库里那行仍是 `enabled=0`、`purged_at` 非空——设备拿着旧码注册照样 `E_DEVICE_EVICTED`，
    来回重试永远自愈不了（`05` §3.1.1「命中已作废记录须走换码分支」）。
    """
    # 100 台配额：dev-1（夹具）+ 96 台近期在线 + 2 台 20 天前连过 + 1 台 40 天前连过（本次受害者）
    seed_devices(count=QUOTA - 4, last_seen_days_ago=1 / 24, created_days_ago=10)
    seed_devices(count=2, last_seen_days_ago=20, created_days_ago=60)
    victim = seed_devices(
        count=1, last_seen_days_ago=40, created_days_ago=90, with_install_id=True
    )[0]
    assert victim.install_id is not None

    token = "batch-token-r1-01"
    enroll_batch(raw_token=token)
    newcomer = _enroll(quota_center, token=token, install_id=_install_id())
    assert newcomer["status"] == "registered"

    purged = _rows(
        forward_db,
        "SELECT purge_reason, enabled FROM principal WHERE entity_id = ?",
        (victim.device_id,),
    )[0]
    assert purged == ("quota", 0), "夹具里最久未连的那台必须真的被淘汰，否则本条什么都没验"

    # 把淘汰时间改到冷却期（默认 24 小时）之外：模拟「过了一天多，设备重启后重新登记」。
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        conn.execute(
            "UPDATE principal SET purged_at = ? WHERE entity_id = ?",
            (to_rfc3339(utc_now() - timedelta(hours=48)), victim.device_id),
        )
    finally:
        conn.close()

    released = _enroll(quota_center, token=token, install_id=str(victim.install_id))

    assert released["status"] == "registered", (
        "冷却期外重登必须拿到新身份，不能是 already_registered"
    )
    assert released["device_code"] != victim.device_code
    assert released["device_id"] != victim.device_id

    old = _rows(
        forward_db,
        "SELECT enabled, superseded_by, install_id FROM principal WHERE entity_id = ?",
        (victim.device_id,),
    )[0]
    assert old[0] == 0
    assert old[1] == released["device_id"]
    assert old[2] is None, "旧记录的 install_id 必须让给新记录"

    holders = _rows(
        forward_db,
        "SELECT COUNT(*) FROM principal WHERE install_id = ?",
        (str(victim.install_id),),
    )[0][0]
    assert holders == 1

    # 新身份必须真能用：否则「返回新码」只是换了个字符串。
    with quota_center.websocket_connect(WS_EDGE_PATH) as ws:
        ws.send_json(_frame(str(released["device_id"]), str(released["device_secret"])))
        assert ws.receive_json()["ok"] is True


# ------------------------------------- R1-07 当前在线的设备不参与配额淘汰


def test_online_device_is_never_evicted(
    quota_center: TestClient,
    forward_db: Path,
    seed_devices: Callable[..., list[object]],
    enroll_batch: Callable[..., str],
    creds: dict[str, str],
) -> None:
    """`05` §3.1.2(2)：宽限期外**但当前在线**的设备也不参与淘汰（S23）。

    场景是最容易出事的一种：`last_seen_at` 因为长连接没落库或时钟漂移而显得很旧，
    实际这台设备正连着——淘汰它就是可避免的现场事故。这里把唯一可淘汰候选挂上 WS，
    再把它的 `last_seen_at` 按回 30 天前，逼实现只能靠「在线集合」而不是时间戳避开它。
    """
    seed_devices(count=QUOTA - 2, last_seen_days_ago=1 / 24, created_days_ago=10)
    victim = seed_devices(count=1, last_seen_days_ago=30, created_days_ago=100)[0]

    token = "batch-token-r1-07"
    enroll_batch(raw_token=token)

    with quota_center.websocket_connect(WS_EDGE_PATH) as ws:
        ws.send_json(_frame(victim.device_id, creds["device_secret"]))
        assert ws.receive_json()["ok"] is True

        conn = sqlite3.connect(forward_db, isolation_level=None)
        try:
            conn.execute(
                "UPDATE principal SET last_seen_at = ? WHERE entity_id = ?",
                (to_rfc3339(utc_now() - timedelta(days=30)), victim.device_id),
            )
        finally:
            conn.close()

        response = quota_center.post(
            ENROLL_PATH,
            json={"edge_token": token, "install_id": _install_id(), "client_version": "1.0.0"},
        )

    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "E_EDGE_QUOTA"
    assert error["details"]["evictable"] == 0, "在线设备不算可淘汰候选"
    rows = _rows(forward_db, "SELECT COUNT(*) FROM principal WHERE purge_reason = 'quota'")
    assert rows[0][0] == 0, "一条都不许淘汰"
    assert _rows(
        forward_db,
        "SELECT enabled, purged_at FROM principal WHERE entity_id = ?",
        (victim.device_id,),
    )[0] == (1, None)


# --------------------------------------- R1-03 restore 不得复活已被取代的身份


def test_restore_rejects_superseded_identity(
    center: TestClient,
    forward_db: Path,
    enroll_batch: Callable[..., str],
    admin_headers: dict[str, str],
) -> None:
    """换码后的旧记录永久 `enabled=0`：`restore` 撤回的是 reset/purge，不是换码（R1-03）。

    让旧记录 `enabled=1` 回来等于同时做两件错事：旧 `device_secret` 复活（它本该「只下发
    一次、立即失效」），同一台机器在活跃集里出现两条记录。
    """
    token = "batch-token-r1-03"
    enroll_batch(raw_token=token)
    install_id = _install_id()
    first = _enroll(center, token=token, install_id=install_id)
    second = _enroll(center, token=token, install_id=install_id, rotate=True)
    assert second["device_id"] != first["device_id"]

    response = center.post(
        RESTORE_PATH.format(device_id=first["device_id"]), headers=admin_headers, json={}
    )

    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "E_CONFLICT"
    assert error["retryable"] is False
    assert error["details"]["superseded_by"] == second["device_id"]

    old = _rows(
        forward_db,
        "SELECT enabled, superseded_by, install_id FROM principal WHERE entity_id = ?",
        (first["device_id"],),
    )[0]
    assert old == (0, second["device_id"], None), "被拒的 restore 不得留下半截状态"

    # 旧凭据仍然连不上（状态判定先于密码比对，S22）。
    stale = _register_rejection(
        center, entity_id=str(first["device_id"]), secret=str(first["device_secret"])
    )
    assert stale["code"] == "E_DEVICE_EVICTED"


# --------------------------------------------------------------------- 时序护栏


def test_purged_columns_are_written_together(
    center: TestClient,
    forward_db: Path,
    seed_devices: Callable[..., list[object]],
    admin_headers: dict[str, str],
) -> None:
    """手工清理的四个状态字段（`11` §3.2 列注释）必须一起写，不能只写 `enabled`。"""
    devices = seed_devices(count=1, last_seen_days_ago=100, created_days_ago=200)
    response = center.post(
        PURGE_PATH,
        headers=admin_headers,
        json={
            "older_than_days": 90,
            "state": ["active"],
            "reason": "季度清理",
            "dry_run": False,
        },
    )
    assert response.status_code == 200, response.text
    enabled, purged_at, reason = _rows(
        forward_db,
        "SELECT enabled, purged_at, purge_reason FROM principal WHERE entity_id = ?",
        (devices[0].device_id,),
    )[0]
    assert enabled == 0
    assert purged_at is not None
    assert reason == "manual"


def test_quota_reject_mode_never_evicts(
    strict_quota_center: TestClient,
    forward_db: Path,
    seed_devices: Callable[..., list[object]],
    enroll_batch: Callable[..., str],
) -> None:
    """`edge.eviction=reject`（`11` §2.2 的另一个取值）：满配额直接拒，一台都不淘汰。"""
    seed_devices(count=QUOTA - 1, last_seen_days_ago=30, created_days_ago=200)
    token = "batch-token-reject"
    enroll_batch(raw_token=token)

    response = strict_quota_center.post(
        ENROLL_PATH,
        json={"edge_token": token, "install_id": _install_id(), "client_version": "1.0.0"},
    )
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "E_EDGE_QUOTA"
    assert error["details"]["evictable"] == 0
    assert (
        _rows(forward_db, "SELECT COUNT(*) FROM principal WHERE purge_reason = 'quota'")[0][0] == 0
    )


def test_manual_purge_blocks_enroll(
    center: TestClient,
    forward_db: Path,
    seed_devices: Callable[..., list[object]],
    enroll_batch: Callable[..., str],
    admin_headers: dict[str, str],
) -> None:
    """手工清理是管理员的决定：设备自己不能靠 enroll 回来，只有 `restore` 能撤回。"""
    victim = seed_devices(
        count=1, last_seen_days_ago=100, created_days_ago=200, with_install_id=True
    )[0]
    token = "batch-token-manual"
    enroll_batch(raw_token=token)

    purged = center.post(
        PURGE_PATH,
        headers=admin_headers,
        json={"older_than_days": 90, "reason": "季度清理", "dry_run": False},
    )
    assert purged.status_code == 200, purged.text
    assert purged.json()["purged"] == 1

    response = center.post(
        ENROLL_PATH,
        json={
            "edge_token": token,
            "install_id": victim.install_id,
            "client_version": "1.0.0",
            "rotate_identity": True,
        },
    )
    assert response.status_code == 401, response.text
    assert response.json()["error"]["code"] == "E_DEVICE_EVICTED"
