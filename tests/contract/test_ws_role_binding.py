"""凭据与 role 的绑定：跨入口一律拒绝（`05` §3.1、§3.3；TOK-001 / 002 / 003 / 006）。

这组用例的关键不是「密码对不对」，而是「这张表里有记录也不能放行」：
`client_token` 只对 `role=client` 有效，`device_secret` 只对 `role=edge` 有效，
内置 `edge_token` 根本不是任何 principal 的 secret，只认 `POST /api/v1/edge/enroll`。
"""

from __future__ import annotations

from collections.abc import Callable

from starlette.testclient import TestClient, WebSocketTestSession

CLIENT_ENDPOINT = "/ws/v1/client"
EDGE_ENDPOINT = "/ws/v1/edge"

RegisterFrame = Callable[..., dict[str, object]]
Rejected = Callable[[WebSocketTestSession], dict[str, object]]


def test_tok_001(
    center: TestClient,
    register_frame: RegisterFrame,
    creds: dict[str, str],
    expect_rejected: Rejected,
) -> None:
    """用 `client_token` 连 `/ws/v1/edge`：401，不得因 principal 表里有这条记录而放行。

    两种写法都要挡：把角色写成 client（入口不匹配），以及把 client_token 当成
    edge 的 secret（哈希比对不通过）——后者证明「表里有记录」不等于「可以进」。
    """
    with center.websocket_connect(EDGE_ENDPOINT) as ws:
        ws.send_json(
            register_frame(
                role="client", entity_id=creds["client_id"], secret=creds["client_token"]
            )
        )
        expect_rejected(ws)

    # edge 这条 identity 确实存在，换成 client_token 当密码仍然拒绝。
    with center.websocket_connect(EDGE_ENDPOINT) as ws:
        ws.send_json(
            register_frame(role="edge", entity_id=creds["edge_id"], secret=creds["client_token"])
        )
        expect_rejected(ws)

    # 变体 C：entity_id 与 secret 都是 edge 的，却自称 client。
    # 若只看「按入口角色查表 + 比密码」，这条会被放行成 edge 会话，而客户端以为自己连的是 client。
    with center.websocket_connect(EDGE_ENDPOINT) as ws:
        ws.send_json(
            register_frame(role="client", entity_id=creds["edge_id"], secret=creds["device_secret"])
        )
        expect_rejected(ws)


def test_tok_002(
    center: TestClient,
    register_frame: RegisterFrame,
    creds: dict[str, str],
    expect_rejected: Rejected,
) -> None:
    """用 `device_secret` 连 `/ws/v1/client`：401。"""
    with center.websocket_connect(CLIENT_ENDPOINT) as ws:
        ws.send_json(
            register_frame(role="edge", entity_id=creds["edge_id"], secret=creds["device_secret"])
        )
        expect_rejected(ws)

    # client 这条 identity 存在，拿 device_secret 比对一样不通过。
    with center.websocket_connect(CLIENT_ENDPOINT) as ws:
        ws.send_json(
            register_frame(
                role="client", entity_id=creds["client_id"], secret=creds["device_secret"]
            )
        )
        expect_rejected(ws)


def test_tok_003(
    center: TestClient,
    register_frame: RegisterFrame,
    creds: dict[str, str],
    expect_rejected: Rejected,
) -> None:
    """用内置 `edge_token` 连任一 WS 端点：401。它只认 `POST /api/v1/edge/enroll`。

    这里刻意用**真实存在的** edge `entity_id`，确保拒绝原因不是「查不到这条身份」。
    """
    for endpoint, role, entity_id in (
        (EDGE_ENDPOINT, "edge", creds["edge_id"]),
        (CLIENT_ENDPOINT, "client", creds["client_id"]),
    ):
        with center.websocket_connect(endpoint) as ws:
            ws.send_json(register_frame(role=role, entity_id=entity_id, secret=creds["edge_token"]))
            error = expect_rejected(ws)
            assert "edge.json" not in error["message"]
            assert creds["edge_token"] not in str(error)


def test_tok_006(
    center: TestClient,
    register_frame: RegisterFrame,
    creds: dict[str, str],
    set_secret_hash: Callable[..., None],
    expect_rejected: Rejected,
) -> None:
    """`device_secret` 被吊销后再连：立即 401，且不回退去用内置 `edge_token`。

    吊销口径按 `specs/R1-P0P1.md` §2 注 2：夹具直接把 `secret_hash` 改成不可能匹配的值。
    错误码必须是 `E_AUTH_UNAUTHORIZED`，而不是 `E_DEVICE_RESET`
    ——后者是 reset 的语义，判定顺序属 P1-04c。
    """
    set_secret_hash(role="edge", entity_id=creds["edge_id"], value="argon2id$revoked$0$0")

    with center.websocket_connect(EDGE_ENDPOINT) as ws:
        ws.send_json(
            register_frame(role="edge", entity_id=creds["edge_id"], secret=creds["device_secret"])
        )
        error = expect_rejected(ws)

    assert error["code"] == "E_AUTH_UNAUTHORIZED"
    assert "details" not in error  # 不回显任何「哪一步错了」的信息
    assert creds["device_secret"] not in str(error)
    assert creds["edge_token"] not in str(error)


def test_client_token_reaches_client_endpoint(
    center: TestClient, register_frame: RegisterFrame, creds: dict[str, str]
) -> None:
    """对照组：正确的凭据 + 正确的入口必须放行，否则上面的用例可能只是「一律拒绝」。"""
    with center.websocket_connect(CLIENT_ENDPOINT) as ws:
        ws.send_json(
            register_frame(
                role="client", entity_id=creds["client_id"], secret=creds["client_token"]
            )
        )
        assert ws.receive_json()["ok"] is True


def test_device_secret_reaches_edge_endpoint(
    center: TestClient, register_frame: RegisterFrame, creds: dict[str, str]
) -> None:
    with center.websocket_connect(EDGE_ENDPOINT) as ws:
        ws.send_json(
            register_frame(role="edge", entity_id=creds["edge_id"], secret=creds["device_secret"])
        )
        assert ws.receive_json()["ok"] is True


def test_unknown_entity_is_rejected_without_enumeration(
    center: TestClient,
    register_frame: RegisterFrame,
    creds: dict[str, str],
    expect_rejected: Rejected,
) -> None:
    """「没这条身份」与「密码不对」的对外表现必须完全一致（`05` §3.3）。"""
    with center.websocket_connect(EDGE_ENDPOINT) as unknown:
        unknown.send_json(
            register_frame(role="edge", entity_id="dev-nobody", secret=creds["device_secret"])
        )
        unknown_error = expect_rejected(unknown)

    with center.websocket_connect(EDGE_ENDPOINT) as wrong_secret:
        wrong_secret.send_json(
            register_frame(role="edge", entity_id=creds["edge_id"], secret="not-the-secret")
        )
        wrong_error = expect_rejected(wrong_secret)

    assert unknown_error["message"] == wrong_error["message"]
    assert unknown_error.get("hint") == wrong_error.get("hint")
