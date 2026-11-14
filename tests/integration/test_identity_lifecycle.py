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

from coglink.center.admin.audit import AdminAudit
from coglink.center.admin.auth import AdminPrincipal
from coglink.center.admin.identity import DeviceAdminService
from coglink.center.forward.registry import ConnectionRegistry
from coglink.common.db import Database, SingleWriter, default_migrations_dir
from coglink.common.time import to_rfc3339, utc_now
from coglink.protocol.admin import AdminRole, PurgeRequest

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


def _write_lock_held(forward_db: Path) -> bool:
    """探针：此刻 forward 库是否被一个写事务占着。

    `BEGIN IMMEDIATE` 会立刻要写锁；被占着时立刻抛 `database is locked`（不等待），
    没被占着时能拿到锁、说明此刻不在写事务里。用来断言「在线快照取在写事务内」——
    这是 R1-07 的原始缺陷点（快照在事务外取），也是 R2-02 要求守住的那一条。
    """
    conn = sqlite3.connect(forward_db, isolation_level=None, timeout=0)
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError:
        return True
    else:
        conn.execute("ROLLBACK")
        return False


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


# ---------------------------------- R2-02 在线判定与淘汰必须落在同一个临界区


def test_online_snapshot_is_taken_inside_the_write_transaction(
    quota_center: TestClient,
    forward_db: Path,
    seed_devices: Callable[..., list[object]],
    enroll_batch: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1-07 的原始缺陷是「快照移回事务外」，这条用例把它钉死。

    `test_online_device_is_never_evicted` 在 enroll **之前**就把 victim 挂上 WS，
    于是无论快照取在事务内还是事务外都看得到它在线——它只抓得住「删掉在线检查」，
    抓不住「把快照移回事务外」。这里改用**写锁探针**来分辨二者：

    SQLite 的 `BEGIN IMMEDIATE` 会持有库级写锁，别的连接此时 `BEGIN IMMEDIATE`
    立刻报 `database is locked`。所以在 `registry.online()` 被调用的那一刻，
    用另一条连接探一次写锁，就知道 center 此刻是否正处在写事务里。
    """
    seed_devices(count=QUOTA - 2, last_seen_days_ago=1 / 24, created_days_ago=10)
    seed_devices(count=1, last_seen_days_ago=30, created_days_ago=100)

    token = "batch-token-r2-02-lock"
    enroll_batch(raw_token=token)

    observed: list[bool] = []
    original_online = ConnectionRegistry.online

    def probing_online(self: ConnectionRegistry) -> frozenset[str]:
        observed.append(_write_lock_held(forward_db))
        return original_online(self)

    monkeypatch.setattr(ConnectionRegistry, "online", probing_online)

    response = quota_center.post(
        ENROLL_PATH,
        json={"edge_token": token, "install_id": _install_id(), "client_version": "1.0.0"},
    )

    assert response.status_code in (200, 201), response.text
    assert observed, "配额淘汰路径必须真的取过在线快照，否则这条用例什么都没验"
    assert all(observed), "在线快照必须在写事务内取：快照在事务外取的话，探针不会看到写锁"
    # `_online()` 只在 `_enforce_quota` 里、且过了 `need <= 0` 提前返回之后才被调用，
    # 所以 `observed` 非空本身已说明走到了淘汰分支；这里再钉一条「确实淘汰了一台」，
    # 免得将来 `_online()` 被挪到别的调用点，这条用例还傻乎乎地绿着。
    purged = _rows(forward_db, "SELECT COUNT(*) FROM principal WHERE purge_reason = 'quota'")
    assert purged[0][0] == 1, "本用例必须真的触发一次配额淘汰，否则验的不是淘汰路径"


def test_device_connected_after_the_snapshot_is_not_evicted(
    quota_center: TestClient,
    forward_db: Path,
    seed_devices: Callable[..., list[object]],
    enroll_batch: Callable[..., str],
    creds: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """快照与淘汰 UPDATE 之间连上来的设备，一律不参与淘汰（S23、`05` §3.1.2(2)）。

    这是 `test_online_device_is_never_evicted` 抓不到的另一半：那条用例的 victim
    在 enroll 之前就挂上了 WS，实现无论在快照前还是快照后取都能看见它在线。这里把
    连接**插进快照与 UPDATE 之间的窗口**里——第一台 victim 先在线（快照时看得到），
    第二台 victim 在快照之后才连上来（快照看不到它，但淘汰那一刻它已经在线）。

    池子里留了第三台 `spare`：它离线、又确实够老，本来就该被淘汰。这台是这条用例的
    **判别器**——

    * 只按快照淘汰 → `late` 被踢（在线设备被误淘汰，红）
    * 快照后把 `late` 从已选中行里剔掉 → 候选不足 → 整笔回滚报 `E_EDGE_QUOTA`（红）
    * 快照后**用新的在线集合重选候选** → 淘汰 `spare`，`late` 安然无恙（绿）

    只写「`late` 不许被淘汰」一条断言是不够的：那两种错修法都能满足它。
    """
    seed_devices(count=QUOTA - 4, last_seen_days_ago=1 / 24, created_days_ago=10)
    early = seed_devices(count=1, last_seen_days_ago=30, created_days_ago=100)[0]
    late = seed_devices(count=1, last_seen_days_ago=30, created_days_ago=100)[0]
    spare = seed_devices(count=1, last_seen_days_ago=20, created_days_ago=90)[0]

    token = "batch-token-r2-02-window"
    enroll_batch(raw_token=token)

    # 第一台先连上：快照那一刻它确实在线，必须被排除在候选之外。
    with quota_center.websocket_connect(WS_EDGE_PATH) as ws:
        ws.send_json(_frame(early.device_id, creds["device_secret"]))
        assert ws.receive_json()["ok"] is True

        # 第二台在「快照之后、UPDATE 之前」连上来：把 `registry.online` 打桩成
        # 「第一次调用返回只有 early 的集合，第二次起返回 early + late」，
        # 等价于 late 在快照与淘汰之间连上。
        calls = {"n": 0}

        def racing_online(self: ConnectionRegistry) -> frozenset[str]:
            calls["n"] += 1
            if calls["n"] == 1:
                return frozenset({early.device_id})
            return frozenset({early.device_id, late.device_id})

        monkeypatch.setattr(ConnectionRegistry, "online", racing_online)

        response = quota_center.post(
            ENROLL_PATH,
            json={"edge_token": token, "install_id": _install_id(), "client_version": "1.0.0"},
        )

    assert response.status_code in (200, 201), (
        "新集合里已有设备在线时，应当改用新集合重选候选（淘汰 spare），而不是把已选中的行"
        f"剔掉导致一台都淘汰不了：{response.text}"
    )

    purged = {
        str(row[0])
        for row in _rows(forward_db, "SELECT entity_id FROM principal WHERE purge_reason = 'quota'")
    }
    # 语义断言放在结构断言之前：一旦实现退化成「只取一次快照」，先红的是
    # 「在线设备被误淘汰」这个真实后果，而不是「调用次数不对」这种实现细节。
    assert late.device_id not in purged, (
        "快照之后连上来的设备不得被淘汰：在线设备被踢是现场事故，宁可让新设备装不上也不踢在线的"
    )
    assert early.device_id not in purged, "快照时已在线的设备不得被淘汰"
    assert spare.device_id in purged, (
        "唯一真正可淘汰的候选应当被淘汰：把在线设备排除掉不等于一台都不能淘汰"
    )
    assert calls["n"] >= 2, "实现必须至少取两次在线集合，才能覆盖快照与 UPDATE 之间的窗口"
    assert _rows(
        forward_db,
        "SELECT enabled, purged_at FROM principal WHERE entity_id = ?",
        (late.device_id,),
    )[0] == (1, None)


def test_quota_rolls_back_when_the_only_candidate_came_online(
    quota_center: TestClient,
    forward_db: Path,
    seed_devices: Callable[..., list[object]],
    enroll_batch: Callable[..., str],
    creds: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """复核后候选不足 → 整笔回滚、一条都不淘汰（`05` §3.1.2(2)）。

    上一条用例里池子里还有一台 `spare`，所以复核后仍然够淘汰一台。这里把
    `spare` 去掉：**唯一**够老的候选恰好在快照与 UPDATE 之间连上了。

    这时候只有两条路可选：

    * 淘汰那台在线的设备 → 现场事故（在线设备被踢）；
    * 整笔回滚、报 `E_EDGE_QUOTA` → 新设备装不上，但在线设备一台没动。

    选后者。这条用例钉的就是这个取舍，以及「一条都不淘汰」——
    `05` §3.1.2(2) 要求候选不足时整笔回滚，而不是退而求其次踢一台在线的。
    """
    seed_devices(count=QUOTA - 3, last_seen_days_ago=1 / 24, created_days_ago=10)
    early = seed_devices(count=1, last_seen_days_ago=30, created_days_ago=100)[0]
    late = seed_devices(count=1, last_seen_days_ago=30, created_days_ago=100)[0]

    token = "batch-token-r2-02-rollback"
    enroll_batch(raw_token=token)

    with quota_center.websocket_connect(WS_EDGE_PATH) as ws:
        ws.send_json(_frame(early.device_id, creds["device_secret"]))
        assert ws.receive_json()["ok"] is True

        calls = {"n": 0}

        def racing_online(self: ConnectionRegistry) -> frozenset[str]:
            calls["n"] += 1
            if calls["n"] == 1:
                return frozenset({early.device_id})
            return frozenset({early.device_id, late.device_id})

        monkeypatch.setattr(ConnectionRegistry, "online", racing_online)

        response = quota_center.post(
            ENROLL_PATH,
            json={"edge_token": token, "install_id": _install_id(), "client_version": "1.0.0"},
        )

    assert calls["n"] >= 2, "实现必须至少取两次在线集合，才能覆盖快照与 UPDATE 之间的窗口"
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "E_EDGE_QUOTA"
    assert error["details"]["evictable"] == 0, "复核后没有任何不在线的候选可淘汰"

    # 一条都不许淘汰：在线的两台都必须原封不动。
    purged_count = _rows(forward_db, "SELECT COUNT(*) FROM principal WHERE purge_reason = 'quota'")
    assert purged_count[0][0] == 0
    for device_id in (early.device_id, late.device_id):
        assert _rows(
            forward_db,
            "SELECT enabled, purged_at FROM principal WHERE entity_id = ?",
            (device_id,),
        )[0] == (1, None), f"{device_id} 不该被淘汰"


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


# ----------------------------------------- R2-01 disabled 态设备不得自行重新入网


def test_disabled_device_cannot_self_reenroll(
    center: TestClient,
    forward_db: Path,
    seed_devices: Callable[..., list[object]],
    enroll_batch: Callable[..., str],
) -> None:
    """`04` §7.5：被管理员禁用的设备**不得自动 enroll**，只有 `restore` 能撤回（R2-01）。

    缺陷形态：`_needs_rotate` 把裸 `enabled=0` 当成「该换码」，于是 `state=disabled`
    （`enabled=0`、`purged_at IS NULL`、`reenroll_required_at IS NULL`，`11` §6.6 的合法
    推导值）的记录在 enroll 时走换码分支，设备**自己**就绕过了管理员的禁用重新入网——
    还拿到一台全新的 `enabled=1` 身份。管理员的禁用形同虚设。

    这条用例的判别点：禁用是**管理员**的决定，设备端无论带不带 `rotate_identity`
    都换不来新身份（`04` §7.5 表格里「禁用 / 清理 / 配额淘汰」共用同一行：
    `E_DEVICE_EVICTED`、停在 blocked、不得自动 enroll）。
    """
    victim = seed_devices(count=1, enabled=0, with_install_id=True)[0]
    assert victim.install_id is not None

    token = "batch-token-r2-01"
    enroll_batch(raw_token=token)

    for rotate in (False, True):
        response = center.post(
            ENROLL_PATH,
            json={
                "edge_token": token,
                "install_id": victim.install_id,
                "client_version": "1.0.0",
                "rotate_identity": rotate,
            },
        )
        assert response.status_code == 401, f"rotate={rotate}: {response.text}"
        error = response.json()["error"]
        assert error["code"] == "E_DEVICE_EVICTED", error
        assert error["retryable"] is False
        details = error["details"]
        assert isinstance(details, dict)
        assert details["next_action"] == "contact_vendor"

    # 被拒的 enroll 不得留下半截状态：旧记录既没被作废、也没被取代，install_id 还在自己身上。
    row = _rows(
        forward_db,
        "SELECT enabled, superseded_by, install_id FROM principal WHERE entity_id = ?",
        (victim.device_id,),
    )[0]
    assert row == (0, None, victim.install_id), "被拒的 enroll 不得改动原记录"

    # 一条新身份都不许造出来（`install_id` 仍只指向原来那台）。
    holders = _rows(
        forward_db, "SELECT COUNT(*) FROM principal WHERE install_id = ?", (victim.install_id,)
    )[0][0]
    assert holders == 1


def test_restore_brings_a_disabled_device_back(
    center: TestClient,
    forward_db: Path,
    seed_devices: Callable[..., list[object]],
    enroll_batch: Callable[..., str],
    admin_headers: dict[str, str],
) -> None:
    """`04` §7.5「恢复」行：禁用是管理员的决定，那么撤回也只能由管理员做（R2-01 的反向守护）。

    R2-01 把 `enabled=0` 从换码判据里摘掉后，必须确认**管理员仍然救得回来**——
    否则修法就从「设备绕过禁用」变成「谁也救不回来」。
    """
    victim = seed_devices(count=1, enabled=0, with_install_id=True)[0]
    assert victim.install_id is not None

    token = "batch-token-r2-01-restore"
    enroll_batch(raw_token=token)

    restored = center.post(
        RESTORE_PATH.format(device_id=victim.device_id), headers=admin_headers, json={}
    )
    assert restored.status_code == 200, restored.text
    assert restored.json()["state"] == "active"

    row = _rows(
        forward_db,
        "SELECT enabled, purged_at, purge_reason, reenroll_required_at FROM principal"
        " WHERE entity_id = ?",
        (victim.device_id,),
    )[0]
    assert row == (1, None, None, None), "restore 必须清空四个状态字段"

    # 恢复之后，设备可以正常重新登记（幂等命中同一条记录）。
    response = center.post(
        ENROLL_PATH,
        json={
            "edge_token": token,
            "install_id": victim.install_id,
            "client_version": "1.0.0",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "already_registered"
    assert body["device_id"] == victim.device_id


# ------------------------------------------- R4-02 purge 的在线判定必须落在写事务内


class _FakeRegistry:
    """可控的在线集合：把「设备在快照之后才连上」这个窗口造出来。

    真 `ConnectionRegistry` 的 `add` 走事件循环线程、不经过写队列，所以「快照取完之后、
    写事务开始之前」确实可能多出一台在线设备——这正是 R4-02 的缺陷窗口。这里用可控集合
    精确地把它复现出来。
    """

    def __init__(self) -> None:
        self.online_ids: set[str] = set()

    def online(self) -> frozenset[str]:
        return frozenset(self.online_ids)

    async def disconnect(self, entity_id: str, *, reason: str) -> bool:
        return False


async def _purge_service(
    forward_db: Path, admin_db: Path, registry: _FakeRegistry
) -> tuple[DeviceAdminService, SingleWriter, SingleWriter]:
    """用真实的 forward 库 + 真实的 admin 审计库装配一个 `DeviceAdminService`。"""
    forward = Database(path=forward_db, migrations_dir=default_migrations_dir("center_forward"))
    admin = Database(path=admin_db, migrations_dir=default_migrations_dir("center_admin"))
    forward_writer = SingleWriter(forward, name="r4-02-forward")
    admin_writer = SingleWriter(admin, name="r4-02-admin")
    await forward_writer.start()
    await admin_writer.start()
    service = DeviceAdminService(
        forward=forward_writer,
        audit=AdminAudit(admin_writer),
        registry=registry,  # type: ignore[arg-type] - 只用到 online()，这里用可控替身
    )
    return service, forward_writer, admin_writer


def _device_row(forward_db: Path, entity_id: str) -> tuple[object, ...]:
    rows = _rows(
        forward_db,
        "SELECT enabled, purged_at, purge_reason FROM principal WHERE entity_id = ?",
        (entity_id,),
    )
    assert len(rows) == 1, rows
    return rows[0]


async def test_r4_02_purge_skips_device_that_came_online_after_the_snapshot(
    forward_db: Path,
    admin_db: Path,
    seed_devices: Callable[..., list[object]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4-02：快照之后才连上线的设备，不得被 purge 清掉。

    缺陷形态：`purge` 取在线快照与 `_apply_purge` 的写事务是**两次独立事务**，快照之后
    连上来的设备照样被清，而且 `skipped_online=0`——运维看到的是「purged=1、跳过 0 台」，
    完全看不出这台设备当时正连着（`11` §6.6「在线设备一律跳过」、`06` S23）。

    这里用真实 forward 库 + 可控的在线集合，把目标设备在「快照之后、`_apply_purge` 之前」
    注入在线集合，然后断言：设备行**完全没变**（`enabled` 仍为 1、`purged_at` 仍为 NULL）。
    """
    victim = seed_devices(count=1, last_seen_days_ago=100, created_days_ago=200)[0]
    registry = _FakeRegistry()
    service, forward_writer, admin_writer = await _purge_service(forward_db, admin_db, registry)
    try:
        original_apply = service._apply_purge

        async def inject_then_apply(rows, *, stamped, before_commit=None):  # type: ignore[no-untyped-def]
            # 快照已经取完（此时 registry 里还没有这台设备），现在它连上来了。
            registry.online_ids.add(victim.device_id)
            return await original_apply(rows, stamped=stamped, before_commit=before_commit)

        monkeypatch.setattr(service, "_apply_purge", inject_then_apply)

        body = await service.purge(
            PurgeRequest(older_than_days=90, reason="季度清理", dry_run=False),
            actor=AdminPrincipal(token_id="fixture-admin", role=AdminRole.ADMIN),
            request_id="req-r4-02",
            ip="127.0.0.1",
        )
    finally:
        await forward_writer.close()
        await admin_writer.close()

    assert body["purged"] == 0, "快照之后才在线的设备不得被清掉"
    assert body["skipped_online"] == 1, "被在线判定跳过的设备必须计入 skipped_online"
    assert _device_row(forward_db, victim.device_id) == (1, None, None), (
        "在线设备行必须完全没变：enabled 仍为 1、purged_at 仍为 NULL、purge_reason 仍为空"
    )


async def test_r4_02_purge_skips_devices_online_before_and_after_the_snapshot(
    forward_db: Path,
    admin_db: Path,
    seed_devices: Callable[..., list[object]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4-02：两种在线时机都必须跳过——快照前就在线的，与快照之后才上线的。

    复审门槛第 2 条要求同一个测试覆盖两种情况：

    * `early` 在取快照之前就已在线 → 读事务就把它排除在待清列表外；
    * `late` 在快照之后、写事务之前才连上 → 只能靠**写事务内重查在线集合**才拦得住。

    两种情况下这两台设备都必须原封不动，且 `skipped_online` 要把两台都算进去。
    """
    devices = seed_devices(count=2, last_seen_days_ago=100, created_days_ago=200)
    early, late = devices
    registry = _FakeRegistry()
    registry.online_ids.add(early.device_id)
    service, forward_writer, admin_writer = await _purge_service(forward_db, admin_db, registry)
    try:
        original_apply = service._apply_purge

        async def inject_then_apply(rows, *, stamped, before_commit=None):  # type: ignore[no-untyped-def]
            registry.online_ids.add(late.device_id)
            return await original_apply(rows, stamped=stamped, before_commit=before_commit)

        monkeypatch.setattr(service, "_apply_purge", inject_then_apply)

        body = await service.purge(
            PurgeRequest(older_than_days=90, reason="季度清理", dry_run=False),
            actor=AdminPrincipal(token_id="fixture-admin", role=AdminRole.ADMIN),
            request_id="req-r4-02-both",
            ip="127.0.0.1",
        )
    finally:
        await forward_writer.close()
        await admin_writer.close()

    assert body["purged"] == 0, "两台在线设备一台都不许被清"
    assert body["skipped_online"] == 2, "快照前在线与快照后上线的都要计入 skipped_online"
    assert body["affected"] == [], "被跳过的设备不该出现在 affected 清单里"
    for device in (early, late):
        assert _device_row(forward_db, device.device_id) == (1, None, None), (
            f"{device.device_id} 在线，必须完全没变"
        )
