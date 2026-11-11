"""TOK-004 / 007 / 008 / 009 / 010 / 015：`POST /api/v1/edge/enroll` 的契约测试。

全部走真 HTTP（`TestClient`）与真 SQLite：状态码、响应体、落库结果、审计行都是真实产生
之后再断言，不 mock 服务层。判据文字见 `specs/R1-P0P1.md` §2，输入取值见 `10` §9.1。
"""

from __future__ import annotations

import re
import sqlite3
import uuid
from collections.abc import Callable
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from coglink.common.time import to_rfc3339, utc_now

#: 逐字使用外部契约里的路径，不从实现常量 import——路径漂移必须让测试红。
ENDPOINT = "/api/v1/edge/enroll"

#: `05` §3.1.1：`XXXX-XXXX-XXXX`，Crockford Base32（去掉 I/L/O/U）。
DEVICE_CODE_RE = re.compile(r"[0-9A-HJKMNP-TV-Z]{4}(?:-[0-9A-HJKMNP-TV-Z]{4}){2}\Z")
DEVICE_ID_RE = re.compile(r"dev-[0-9a-f]{32}\Z")


def _install_id() -> str:
    """`05` §3.1.1：`install_id` 是 UUIDv4。"""
    return str(uuid.uuid4())


def query(forward_db: Path, sql: str, params: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
    """只读查询：独立连接，不经过服务层，断言的是库里的真实状态。"""
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        return [tuple(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def execute(forward_db: Path, sql: str, params: tuple[object, ...] = ()) -> int:
    """直接改库（吊批次、作废哈希等夹具动作）。"""
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        return conn.execute(sql, params).rowcount
    finally:
        conn.close()


def _payload(
    edge_token: str, *, install_id: str, rotate: bool = False, **extra: object
) -> dict[str, object]:
    body: dict[str, object] = {
        "edge_token": edge_token,
        "install_id": install_id,
        "client_version": "1.0.0",
        "rotate_identity": rotate,
    }
    body.update(extra)
    return body


def _used_count(forward_db: Path, enroll_id: str) -> int:
    rows = query(
        forward_db, "SELECT used_count FROM edge_enroll_token WHERE enroll_id = ?", (enroll_id,)
    )
    assert len(rows) == 1
    return int(rows[0][0])


def _edge_rows(forward_db: Path) -> int:
    rows = query(forward_db, "SELECT COUNT(*) FROM principal WHERE role = 'edge'")
    return int(rows[0][0])


# ---------------------------------------------------------------- TOK-004


def test_tok_004(
    center: TestClient,
    creds: dict[str, str],
    enroll_batch: Callable[..., str],
    forward_db: Path,
) -> None:
    """TOK-004：用正式身份（client_token）调 enroll → 401；不能换出新设备。

    401 不是靠「表里查得到这条 principal 就放行」得来的：enroll 只在内置令牌表里按
    哈希找批次，正式身份根本不在那张表里。
    """
    enroll_batch(raw_token=creds["edge_token"])
    before = _edge_rows(forward_db)

    response = center.post(ENDPOINT, json=_payload(creds["client_token"], install_id=_install_id()))

    assert response.status_code == 401
    error = response.json()["error"]
    assert error["code"] == "E_EDGE_TOKEN"
    assert error["retryable"] is False
    assert error["source"] == "center"
    assert error["details"]["next_action"] == "contact_vendor"
    assert _edge_rows(forward_db) == before, "被拒的 enroll 不得落任何设备身份"


# ------------------------------------------------- 新建：状态码、字段、落库


def test_enroll_registers_new_device(
    center: TestClient, creds: dict[str, str], enroll_batch: Callable[..., str], forward_db: Path
) -> None:
    """`05` §3.1.1：201 + 四个字段；库内只存哈希，`install_id` 不出现在响应里。"""
    enroll_id = enroll_batch(raw_token=creds["edge_token"])
    install_id = _install_id()

    response = center.post(ENDPOINT, json=_payload(creds["edge_token"], install_id=install_id))

    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "registered"
    assert DEVICE_ID_RE.match(body["device_id"])
    assert DEVICE_CODE_RE.match(body["device_code"])
    assert len(body["device_secret"]) >= 32
    assert body["center_time"].endswith("Z")
    assert "install_id" not in body, "`install_id` 只进 center 库与审计（`05` §3.1）"

    rows = query(
        forward_db,
        "SELECT role, device_code, install_id, secret_hash, enabled FROM principal"
        " WHERE entity_id = ?",
        (body["device_id"],),
    )
    assert len(rows) == 1
    role, device_code, stored_install, secret_hash, enabled = rows[0]
    assert role == "edge"
    assert device_code == body["device_code"]
    assert stored_install == install_id
    assert str(secret_hash).startswith("$argon2id$"), "`device_secret` 只存哈希"
    assert enabled == 1
    assert _used_count(forward_db, enroll_id) == 1


# ------------------------------------------------------------ TOK-007 幂等


def test_tok_007(
    center: TestClient,
    creds: dict[str, str],
    enroll_batch: Callable[..., str],
    register_frame: Callable[..., dict[str, object]],
    forward_db: Path,
) -> None:
    """TOK-007：同 `install_id` 重复 enroll → 同码同 id、密码轮换、不新增记录。

    `used_count` 只加 1（幂等命中不重复计数）。
    """
    enroll_id = enroll_batch(raw_token=creds["edge_token"])
    install_id = _install_id()

    first = center.post(ENDPOINT, json=_payload(creds["edge_token"], install_id=install_id))
    assert first.status_code == 201
    second = center.post(ENDPOINT, json=_payload(creds["edge_token"], install_id=install_id))

    assert second.status_code == 200, "幂等命中是 200，不是 201（`05` §3.1.1）"
    a, b = first.json(), second.json()
    assert b["status"] == "already_registered"
    assert b["device_id"] == a["device_id"]
    assert b["device_code"] == a["device_code"]
    assert b["device_secret"] != a["device_secret"], "响应丢了就无法自愈，重试必须轮换密码"

    rows = query(forward_db, "SELECT COUNT(*) FROM principal WHERE install_id = ?", (install_id,))
    assert int(rows[0][0]) == 1, "不得新增记录"
    assert _used_count(forward_db, enroll_id) == 1, "`used_count` 不重复计数"

    # 轮换必须是真轮换：新密码能用、旧密码立即失效，否则「返回新密码」只是换了个字符串。
    with center.websocket_connect("/ws/v1/edge") as ws:
        ws.send_json(
            register_frame(role="edge", entity_id=a["device_id"], secret=b["device_secret"])
        )
        assert ws.receive_json()["ok"] is True, "轮换后的新密码必须能注册"
    with center.websocket_connect("/ws/v1/edge") as ws:
        ws.send_json(
            register_frame(role="edge", entity_id=a["device_id"], secret=a["device_secret"])
        )
        stale = ws.receive_json()
    assert stale["ok"] is False, "旧密码必须立即失效"


# ------------------------------------------------------ TOK-008 批次用量上限


def test_tok_008(
    center: TestClient,
    creds: dict[str, str],
    enroll_batch: Callable[..., str],
    register_frame: Callable[..., dict[str, object]],
) -> None:
    """TOK-008：`max_uses=2` 时第 3 台返回 `E_EDGE_TOKEN`，前 2 台照常注册 WS。"""
    enroll_batch(raw_token=creds["edge_token"], max_uses=2)

    devices = []
    for _ in range(2):
        response = center.post(
            ENDPOINT, json=_payload(creds["edge_token"], install_id=_install_id())
        )
        assert response.status_code == 201
        devices.append((response.json()["device_id"], response.json()["device_secret"]))

    rejected = center.post(ENDPOINT, json=_payload(creds["edge_token"], install_id=_install_id()))
    assert rejected.status_code == 401
    assert rejected.json()["error"]["code"] == "E_EDGE_TOKEN"

    for device_id, secret in devices:
        with center.websocket_connect("/ws/v1/edge") as ws:
            ws.send_json(register_frame(role="edge", entity_id=device_id, secret=secret))
            reply = ws.receive_json()
        assert reply["ok"] is True, f"前 N 台不受影响，但 {device_id} 注册失败"


# ------------------------------------------------------------ TOK-009 吊销批次


def test_tok_009(
    center: TestClient,
    creds: dict[str, str],
    enroll_batch: Callable[..., str],
    register_frame: Callable[..., dict[str, object]],
    forward_db: Path,
) -> None:
    """TOK-009：吊销整批后已登记设备照常工作，新设备 enroll 被拒。"""
    enroll_id = enroll_batch(raw_token=creds["edge_token"])
    registered = center.post(ENDPOINT, json=_payload(creds["edge_token"], install_id=_install_id()))
    assert registered.status_code == 201
    device_id = registered.json()["device_id"]
    secret = registered.json()["device_secret"]

    assert (
        execute(
            forward_db, "UPDATE edge_enroll_token SET enabled = 0 WHERE enroll_id = ?", (enroll_id,)
        )
        == 1
    )

    with center.websocket_connect("/ws/v1/edge") as ws:
        ws.send_json(register_frame(role="edge", entity_id=device_id, secret=secret))
        assert ws.receive_json()["ok"] is True

    rejected = center.post(ENDPOINT, json=_payload(creds["edge_token"], install_id=_install_id()))
    assert rejected.status_code == 401
    assert rejected.json()["error"]["code"] == "E_EDGE_TOKEN"


def test_expired_batch_is_rejected(
    center: TestClient, creds: dict[str, str], enroll_batch: Callable[..., str]
) -> None:
    """`05` §3.1.1：批次过期后与吊销同样处理。"""
    past = to_rfc3339(utc_now().replace(year=utc_now().year - 1))
    enroll_batch(raw_token=creds["edge_token"], expires_at=past)

    response = center.post(ENDPOINT, json=_payload(creds["edge_token"], install_id=_install_id()))

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "E_EDGE_TOKEN"


# ------------------------------------------------------------- TOK-010 限流


def test_tok_010(
    center: TestClient,
    creds: dict[str, str],
    enroll_batch: Callable[..., str],
    forward_db: Path,
    fast_secret_hash: None,
) -> None:
    """TOK-010：同 IP 100 次/分钟后触发 `E_EDGE_ENROLL_RATE`，并留下一条被拒留痕。

    输入取值来自 `10` §9.1 的场景列（100 次/分钟）。前 100 次必须成功——限流不能误伤
    正常批量装机。
    """
    enroll_id = enroll_batch(raw_token=creds["edge_token"])
    for _ in range(100):
        ok = center.post(ENDPOINT, json=_payload(creds["edge_token"], install_id=_install_id()))
        assert ok.status_code == 201

    limited = center.post(ENDPOINT, json=_payload(creds["edge_token"], install_id=_install_id()))

    assert limited.status_code == 429
    error = limited.json()["error"]
    assert error["code"] == "E_EDGE_ENROLL_RATE"
    assert error["retryable"] is True, "限流是可重试错误（`03` §5.4）"
    assert int(error["details"]["retry_after_ms"]) > 0

    rows = query(
        forward_db,
        "SELECT COUNT(*) FROM edge_enroll_event WHERE enroll_id = ? AND result = 'rejected'",
        (enroll_id,),
    )
    assert int(rows[0][0]) >= 1, "被限流的请求必须留痕（`05` §3.1：冲突与被拒也记）"


# --------------------------------------------------------- TOK-015 撞码重生


def test_tok_015(
    center: TestClient,
    creds: dict[str, str],
    enroll_batch: Callable[..., str],
    forward_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TOK-015：候选码撞上已有设备码时自动重生；库里该码仍只有一条，新码 ≠ 被打桩的码。"""
    enroll_batch(raw_token=creds["edge_token"])
    taken = center.post(ENDPOINT, json=_payload(creds["edge_token"], install_id=_install_id()))
    assert taken.status_code == 201
    taken_code = taken.json()["device_code"]

    import coglink.center.forward.enroll as enroll_module

    real_factory = enroll_module.new_device_code
    calls = {"n": 0}

    def stub() -> str:
        calls["n"] += 1
        return taken_code if calls["n"] == 1 else real_factory()

    monkeypatch.setattr(enroll_module, "new_device_code", stub)

    fresh = center.post(ENDPOINT, json=_payload(creds["edge_token"], install_id=_install_id()))

    assert fresh.status_code == 201, "撞码后应自动重生并成功，不是报错"
    assert fresh.json()["device_code"] != taken_code
    assert calls["n"] >= 2, "打桩的码必须真的被用过一次（否则这条用例没验到重生）"
    rows = query(forward_db, "SELECT COUNT(*) FROM principal WHERE device_code = ?", (taken_code,))
    assert int(rows[0][0]) == 1, "撞码不得产生第二条同码记录"


# ------------------------------------------------- 换码分支不得被幂等吃掉


def test_rotate_identity_is_not_swallowed_by_idempotency(
    center: TestClient, creds: dict[str, str], enroll_batch: Callable[..., str], forward_db: Path
) -> None:
    """`rotate_identity=true` 必须是换码，不能静默返回旧码（那条缺陷正是 TOK-021 要抓的）。

    TOK-021 的完整断言（旧记录 `enabled=0` / `superseded_by` / `install_id=NULL`）落在
    P1-04c 的生命周期用例里；这里只守一条底线：请求明确要求换码时，返回的码必须变。
    """
    enroll_batch(raw_token=creds["edge_token"])
    install_id = _install_id()
    original = center.post(ENDPOINT, json=_payload(creds["edge_token"], install_id=install_id))
    assert original.status_code == 201

    rotated = center.post(
        ENDPOINT, json=_payload(creds["edge_token"], install_id=install_id, rotate=True)
    )

    assert rotated.status_code == 201
    assert rotated.json()["status"] == "registered"
    assert rotated.json()["device_code"] != original.json()["device_code"]
    assert rotated.json()["device_id"] != original.json()["device_id"]
    rows = query(forward_db, "SELECT COUNT(*) FROM principal WHERE install_id = ?", (install_id,))
    assert int(rows[0][0]) == 1, "换码后 `install_id` 只指向一条记录"


# ------------------------------------------- install_id 唯一冲突的兜底分支（R1-02/R1-09）


@pytest.fixture
def miss_next_pre_check(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """武装后，让**下一次** `_find_by_install` 预查未命中，复现「并发对手抢先提交」那个窗口。

    `05` §3.1.1 要求同一 `install_id` 撞唯一约束时按重试处理；真实并发下这个窗口极窄，
    单进程测试造不出来，所以直接等价地跳过预查——之后 `INSERT` 照样会撞 `install_id`
    UNIQUE，走的是与并发完全相同的那段兜底代码。

    必须「按需武装」而不是「第一次就失效」：用例的前置步骤（造出那条记录）本身也要过预查，
    否则被跳过的是前置请求，兜底分支根本没跑到（变异自检时正是这么发现的）。
    """
    from coglink.center.forward.enroll import EnrollService

    real = EnrollService._find_by_install
    armed = {"on": False}

    async def patched(self: EnrollService, install_id: str) -> sqlite3.Row | None:
        if armed["on"]:
            armed["on"] = False
            return None
        return await real(self, install_id)

    monkeypatch.setattr(EnrollService, "_find_by_install", patched)

    def arm() -> None:
        armed["on"] = True

    return arm


def test_install_conflict_keeps_rotate_branch(
    center: TestClient,
    creds: dict[str, str],
    enroll_batch: Callable[..., str],
    forward_db: Path,
    miss_next_pre_check: Callable[[], None],
) -> None:
    """并发兜底不得把「换码」降级成「幂等」：带 `rotate_identity` 就必须换出新码（R1-02）。

    缺陷形态：兜底分支无条件 `_refresh`，于是 `--force-new` 在并发窗口里拿回**旧码**、
    `superseded_by` 仍为 NULL——用户以为换了身份，实际什么都没换。
    """
    enroll_batch(raw_token=creds["edge_token"])
    install_id = _install_id()
    original = center.post(ENDPOINT, json=_payload(creds["edge_token"], install_id=install_id))
    assert original.status_code == 201

    miss_next_pre_check()
    rotated = center.post(
        ENDPOINT, json=_payload(creds["edge_token"], install_id=install_id, rotate=True)
    )

    assert rotated.status_code == 201, rotated.text
    assert rotated.json()["status"] == "registered"
    assert rotated.json()["device_id"] != original.json()["device_id"]
    assert rotated.json()["device_code"] != original.json()["device_code"]

    old = query(
        forward_db,
        "SELECT enabled, superseded_by, install_id FROM principal WHERE entity_id = ?",
        (original.json()["device_id"],),
    )
    assert old[0] == (0, rotated.json()["device_id"], None), "旧记录必须被真正作废"
    holders = query(
        forward_db, "SELECT COUNT(*) FROM principal WHERE install_id = ?", (install_id,)
    )
    assert int(holders[0][0]) == 1


def test_install_conflict_without_rotate_is_idempotent(
    center: TestClient,
    creds: dict[str, str],
    enroll_batch: Callable[..., str],
    forward_db: Path,
    miss_next_pre_check: Callable[[], None],
) -> None:
    """不带 `rotate_identity`、命中正常记录时，兜底仍是幂等：同码同 id、密码轮换（R1-09）。

    这是 R1-02 的反向守护：修「一律换码」就过头了，正常重试必须保持幂等语义
    （`05` §3.1.1 的幂等键就是 `install_id`）。
    """
    enroll_id = enroll_batch(raw_token=creds["edge_token"])
    install_id = _install_id()
    original = center.post(ENDPOINT, json=_payload(creds["edge_token"], install_id=install_id))
    assert original.status_code == 201

    miss_next_pre_check()
    retried = center.post(ENDPOINT, json=_payload(creds["edge_token"], install_id=install_id))

    assert retried.status_code == 200, retried.text
    body = retried.json()
    assert body["status"] == "already_registered"
    assert body["device_id"] == original.json()["device_id"]
    assert body["device_code"] == original.json()["device_code"]
    assert body["device_secret"] != original.json()["device_secret"]
    rows = query(forward_db, "SELECT COUNT(*) FROM principal WHERE install_id = ?", (install_id,))
    assert int(rows[0][0]) == 1, "幂等不得新增记录"
    assert _used_count(forward_db, enroll_id) == 1, "撞唯一约束后那次自增必须回滚"


# --------------------------------------------------------------- 请求层细节


def test_request_id_is_echoed(
    center: TestClient, creds: dict[str, str], enroll_batch: Callable[..., str]
) -> None:
    """`05` §六：请求带 `X-Request-ID` 时响应必须回写同一个值。"""
    enroll_batch(raw_token=creds["edge_token"])
    given = "req-01JAVQ7W8K9M2N3P4Q5R6S7T8V"

    response = center.post(
        ENDPOINT,
        json=_payload(creds["edge_token"], install_id=_install_id()),
        headers={"X-Request-ID": given},
    )

    assert response.status_code == 201
    assert response.headers["X-Request-ID"] == given


def test_request_id_is_generated_when_missing(
    center: TestClient, creds: dict[str, str], enroll_batch: Callable[..., str]
) -> None:
    enroll_batch(raw_token=creds["edge_token"])

    response = center.post(ENDPOINT, json=_payload(creds["edge_token"], install_id=_install_id()))

    assert response.headers["X-Request-ID"].startswith("req-")


def test_error_object_shape(center: TestClient) -> None:
    """`05` §六：HTTP 错误体是 `{"error": <统一错误对象>}`，字段与 WS 完全一致。"""
    response = center.post(ENDPOINT, json=_payload("no-such-token", install_id=_install_id()))

    assert response.status_code == 401
    error = response.json()["error"]
    assert set(error) <= {"code", "message", "retryable", "source", "request_id", "hint", "details"}
    assert {"code", "message", "retryable", "source", "request_id"} <= set(error)
    assert error["request_id"] == response.headers["X-Request-ID"]


@pytest.mark.parametrize(
    "body",
    [
        {"install_id": "x"},
        {"edge_token": "t"},
        {"edge_token": "t", "install_id": ""},
        {"edge_token": "", "install_id": "x"},
        {"edge_token": "t", "install_id": "x", "rotate_identity": "maybe"},
        {"edge_token": "t", "install_id": "x", "unexpected": 1},
    ],
)
def test_invalid_body_is_rejected(center: TestClient, body: dict[str, object]) -> None:
    """字段缺失/类型错/多余字段都归 `E_INVALID_PARAMS`（400），不回显原值。"""
    response = center.post(ENDPOINT, json=body)

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "E_INVALID_PARAMS"
    assert error["details"]["field"]


def test_malformed_json_is_rejected(center: TestClient) -> None:
    response = center.post(
        ENDPOINT, content=b"{not json", headers={"Content-Type": "application/json"}
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "E_INVALID_PARAMS"


def test_non_object_json_is_rejected(center: TestClient) -> None:
    response = center.post(ENDPOINT, json=["a"])

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "E_INVALID_PARAMS"


def test_code_space_pollution_returns_conflict(
    center: TestClient,
    creds: dict[str, str],
    enroll_batch: Callable[..., str],
    forward_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`05` §3.1.1：连续 8 次撞码返回 `E_EDGE_ENROLL_CONFLICT`，`retryable=false`。

    这是「码空间被污染」的唯一出口：无限重试会把一次实现异常变成一台设备卡死在这里。
    """
    enroll_batch(raw_token=creds["edge_token"])
    taken = center.post(ENDPOINT, json=_payload(creds["edge_token"], install_id=_install_id()))
    assert taken.status_code == 201
    taken_code = taken.json()["device_code"]

    import coglink.center.forward.enroll as enroll_module

    monkeypatch.setattr(enroll_module, "new_device_code", lambda: taken_code)

    failed = center.post(ENDPOINT, json=_payload(creds["edge_token"], install_id=_install_id()))

    assert failed.status_code == 409
    error = failed.json()["error"]
    assert error["code"] == "E_EDGE_ENROLL_CONFLICT"
    assert error["retryable"] is False
    assert error["details"]["attempts"] == 8
    rows = query(forward_db, "SELECT COUNT(*) FROM edge_enroll_event WHERE result = 'conflict'")
    assert int(rows[0][0]) == 1, "撞码失败也必须留痕"


def test_rotate_conflict_keeps_old_identity(
    center: TestClient,
    creds: dict[str, str],
    enroll_batch: Callable[..., str],
    forward_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """换码分支的撞码失败必须整体回滚：旧记录不能被「作废到一半」。"""
    enroll_batch(raw_token=creds["edge_token"])
    install_id = _install_id()
    original = center.post(ENDPOINT, json=_payload(creds["edge_token"], install_id=install_id))
    assert original.status_code == 201

    import coglink.center.forward.enroll as enroll_module

    monkeypatch.setattr(enroll_module, "new_device_code", lambda: original.json()["device_code"])

    failed = center.post(
        ENDPOINT, json=_payload(creds["edge_token"], install_id=install_id, rotate=True)
    )

    assert failed.status_code == 409
    assert failed.json()["error"]["code"] == "E_EDGE_ENROLL_CONFLICT"
    rows = query(
        forward_db,
        "SELECT enabled, superseded_by, install_id FROM principal WHERE entity_id = ?",
        (original.json()["device_id"],),
    )
    assert rows[0] == (1, None, install_id), "换码失败后旧记录必须原样可用"


def test_empty_body_is_rejected(center: TestClient) -> None:
    response = center.post(ENDPOINT, content=b"", headers={"Content-Type": "application/json"})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "E_INVALID_PARAMS"
