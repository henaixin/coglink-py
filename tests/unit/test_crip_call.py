"""P10-01 / P10-002: SM3 standard vector and SM2 encrypted-message layout."""

from __future__ import annotations

import base64
import os

from coglink.common import sm2


def _new_keypair() -> tuple[int, str]:
    """Random private key d and public key as 04||X||Y hex."""
    d = int.from_bytes(os.urandom(32), "big") % (sm2._N - 1) + 1
    point = sm2._point_mul(d, sm2._G)
    assert point is not None
    x, y = point
    x_hex = x.to_bytes(32, "big").hex()
    y_hex = y.to_bytes(32, "big").hex()
    return d, "04" + x_hex + y_hex


def _kdf(z: bytes, klen: int) -> bytes:
    out = bytearray()
    counter = 1
    while len(out) < klen:
        out += sm2.sm3(z + counter.to_bytes(4, "big"))
        counter += 1
    return bytes(out[:klen])


def _split(cipher: bytes) -> tuple[bytes, bytes, bytes]:
    """C1x||C1y (64) || C3 (32) || C2 (rest)."""
    return cipher[:64], cipher[64:96], cipher[96:]


def _kdf_input(d: int, c1: bytes) -> tuple[bytes, bytes]:
    point = sm2._point_mul(d, (int.from_bytes(c1[:32], "big"), int.from_bytes(c1[32:], "big")))
    assert point is not None
    x2, y2 = point
    return x2.to_bytes(32, "big"), y2.to_bytes(32, "big")


def _decrypt(d: int, cipher: bytes) -> bytes:
    """Decryption lives only in the test, built on the module's curve arithmetic."""
    c1, c3, c2 = _split(cipher)
    x2, y2 = _kdf_input(d, c1)
    msg = bytes(a ^ b for a, b in zip(c2, _kdf(x2 + y2, len(c2)), strict=True))
    assert sm2.sm3(x2 + msg + y2) == c3
    return msg


def test_sm3_vector() -> None:
    assert sm2.sm3(b"abc").hex() == (
        "66c7f0f462eeedd9d1f2d46bdc10e4e24167c4875cf2f7a2297da02b8f4ba8e0"
    )


def test_sm2_roundtrip() -> None:
    d, public_key = _new_keypair()
    for msg in (b"", os.urandom(1024)):
        cipher = sm2.sm2_encrypt(public_key, msg)
        assert len(cipher) == 96 + len(msg)
        assert _decrypt(d, cipher) == msg


def test_sm2_layout() -> None:
    d, public_key = _new_keypair()
    plain = b"P10-01 C1C3C2 layout probe"
    decoded = base64.b64decode(sm2.sm2_encrypt_b64(public_key, plain.decode()))

    # No 04 prefix, fixed-length C1, C2 tracks the plaintext length.
    # 无 04 前缀由下一行的长度断言保证：带前缀时长度会是 97+len。
    assert len(decoded) == 96 + len(plain)

    c1, c3, c2 = _split(decoded)
    x2, y2 = _kdf_input(d, c1)

    # C3 binds x2||msg||y2, so the C1C3C2 order is pinned, not just "decryptable".
    assert c3 == sm2.sm3(x2 + plain + y2)
    assert c2 == bytes(a ^ b for a, b in zip(plain, _kdf(x2 + y2, len(plain)), strict=True))


def _call_params(**overrides: object) -> dict[str, object]:
    params: dict[str, object] = {
        "op": "call",
        "base_url": "https://camera.example.com",
        "username": "operator",
        "password": "s3cret",
        "method": "GET",
        "path": "/usm/camera/list",
    }
    params.update(overrides)
    return params


def test_fingerprint_derivation() -> None:
    """P10-003: fingerprint is HMAC-SHA256(secret, UA) and follows the UA."""
    import hashlib
    import hmac

    from coglink.actions import crip_call

    ua = "coglink/1.0 (Linux; Android 13; Pixel 7)"
    expected = hmac.new(
        crip_call.FINGERPRINT_SECRET.encode(), ua.encode(), hashlib.sha256
    ).hexdigest()

    assert crip_call.FINGERPRINT_SECRET == "7E#2p9!kLmNqR$sT&vWxYz@2024"
    assert crip_call.fingerprint(ua) == expected
    assert len(expected) == 64
    assert crip_call.fingerprint(ua + " ") != expected


def test_call_accepts_get_and_normalizes_case() -> None:
    """P10-004 -> P11-001: method 大小写不敏感，归一成大写。"""
    from coglink.actions import crip_call

    assert crip_call.parse_params(_call_params(method="get")).method == "GET"


def test_path_escape_rejected() -> None:
    """P10-005: scheme-relative and traversal paths are each rejected."""
    import pytest

    from coglink.actions import crip_call

    with pytest.raises(crip_call.ParamError):
        crip_call.parse_params(_call_params(path="//evil.com/x"))

    with pytest.raises(crip_call.ParamError):
        crip_call.parse_params(_call_params(path="../etc/passwd"))

    assert crip_call.parse_params(_call_params(path="/usm/camera/list")).path == (
        "/usm/camera/list"
    )


def test_ignores_proxy_env(monkeypatch) -> None:
    """P10-021: the client never reads *_PROXY env vars; requests dial direct."""
    import asyncio

    import httpx

    from coglink.actions import crip_call

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")

    client = crip_call.build_client(30_000)
    assert client.trust_env is False
    assert client.follow_redirects is False
    asyncio.run(client.aclose())

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"public_key": "pk"})

    async def fetch() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, trust_env=False) as direct:
            params = crip_call.parse_params(_call_params())
            await crip_call.fetch_public_key(direct, params, "ua/1.0")

    asyncio.run(fetch())

    assert len(seen) == 1
    assert seen[0].url.host == "camera.example.com"
    assert "proxy-authorization" not in seen[0].headers
    assert "proxy-connection" not in seen[0].headers


def test_no_plaintext_credentials(caplog) -> None:
    """P10-006: login logs no secrets and returns no bare ``token`` key."""
    import asyncio
    import logging

    import httpx

    from coglink.actions import crip_call

    caplog.set_level(logging.DEBUG)
    _, public_key = _new_keypair()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        return httpx.Response(200, json={"user_token": "userToken=SECRET-TOKEN", "user_id": "u1"})

    async def run() -> dict[str, object]:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            params = crip_call.parse_params(_call_params(op="login"))
            return await crip_call.login(client, params, "ua/1.0")

    result = asyncio.run(run())

    assert caplog.records, "login must emit at least one log record"
    text = caplog.text
    assert "s3cret" not in text
    assert "SECRET-TOKEN" not in text
    assert "Authorization" not in text

    # P10-006 ②：真正要钉的是 `_login_data` 的投影，而不是原始 payload。
    hidden = crip_call._login_data(result, expose_token=False, token="userToken=SECRET-TOKEN")
    assert "token" not in hidden
    assert "user_token" not in hidden
    exposed = crip_call._login_data(result, expose_token=True, token="userToken=SECRET-TOKEN")
    assert "token" in exposed
    assert result["user_id"] == "u1"
    assert len(seen) == 2
    assert "s3cret" not in seen[-1].content.decode()


# --- P10-012: handler 与错误映射 --------------------------------------------


def _task(params: dict[str, object]) -> object:
    from coglink.common.ids import new_conn_id, new_request_id, new_task_id
    from coglink.protocol.ws import TaskMessage

    return TaskMessage(
        request_id=new_request_id(),
        task_id=new_task_id(),
        conn_id=new_conn_id(),
        action="crip_call",
        params=params,
        heartbeat_interval_ms=0,
        deadline_ms=1_800_000,
        stale_ttl_ms=60_000,
    )


def _sink() -> object:
    from coglink.common.ids import new_task_id
    from coglink.edge.runner import ProgressSink
    from coglink.protocol.ws import ProgressMessage

    async def _discard(message: ProgressMessage) -> None:
        return None

    return ProgressSink(task_id=new_task_id(), send=_discard)


def _run_action(monkeypatch, params: dict[str, object], handler) -> object:
    import asyncio

    import httpx

    from coglink.actions import crip_call

    transport = httpx.MockTransport(handler)

    def _build_client(timeout_ms: int) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport)

    monkeypatch.setattr(crip_call, "build_client", _build_client)
    return asyncio.run(crip_call.crip_call_action(_task(params), _sink()))


def _login_handler(public_key: str, response: object) -> object:
    """Public key succeeds; the login POST returns ``response``."""
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        assert isinstance(response, httpx.Response)
        return response

    return handler


def test_login_rejects_bad_credentials_401(monkeypatch) -> None:
    """P10-012 ②: 平台 401 必须折成 E_AUTH_UNAUTHORIZED，而不是成功。"""
    import httpx

    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    _, public_key = _new_keypair()
    handler = _login_handler(
        public_key, httpx.Response(401, json={"errorCode": 401, "message": "bad creds"})
    )

    result = _run_action(monkeypatch, _call_params(op="login"), handler)

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code == ErrorCode.E_AUTH_UNAUTHORIZED


def test_login_rejects_bad_credentials_body_code(monkeypatch) -> None:
    """P10-012 ②: 200 + body errorCode 非 0 同样是未认证。"""
    import httpx

    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    _, public_key = _new_keypair()
    handler = _login_handler(public_key, httpx.Response(200, json={"errorCode": 210014001}))

    result = _run_action(monkeypatch, _call_params(op="login"), handler)

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code == ErrorCode.E_AUTH_UNAUTHORIZED


def test_platform_5xx_is_not_failure(monkeypatch) -> None:
    """P10-012 ①: 5xx 带业务 errorCode 属正常回包，照常成功并回报状态码。"""
    import httpx

    from coglink.protocol.ws import TaskOutcome

    _, public_key = _new_keypair()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        if request.url.path.endswith("/um/user/login"):
            return httpx.Response(200, json={"user_token": "userToken=TK", "user_id": "u1"})
        return httpx.Response(500, json={"data": {"errorCode": 111}})

    result = _run_action(monkeypatch, _call_params(), handler)

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.error is None
    assert result.data is not None
    assert result.data["status"] == 500
    assert result.data["op"] == "call"
    assert result.data["executed_on"] == "edge"


def test_fingerprint_header_matches_sent_ua() -> None:
    """P10-003 补充: 实际发出的 UA 必须就是算指纹用的 UA，平台按此校验指纹。"""
    import asyncio

    import httpx

    from coglink.actions import crip_call

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"public_key": "pk"})

    async def fetch() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
            params = crip_call.parse_params(_call_params())
            await crip_call.fetch_public_key(client, params, crip_call._USER_AGENT)

    asyncio.run(fetch())

    assert len(seen) == 1
    request = seen[0]
    expected = crip_call.fingerprint(crip_call._USER_AGENT)
    assert request.headers["user-agent"] == crip_call._USER_AGENT
    assert request.headers["x-fingerprint"] == expected


def test_custom_user_agent_is_sent_with_matching_fingerprint() -> None:
    """P10-013: 谁算的指纹就发谁的 UA——跨 UA 调用也不能退化回默认 UA。"""
    import asyncio

    import httpx

    from coglink.actions import crip_call

    ua = "custom-agent/9.9"
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"public_key": "pk"})

    async def fetch() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
            params = crip_call.parse_params(_call_params())
            await crip_call.fetch_public_key(client, params, ua)

    asyncio.run(fetch())

    assert len(seen) == 1
    request = seen[0]
    assert request.headers["user-agent"] == ua
    assert request.headers["x-fingerprint"] == crip_call.fingerprint(ua)


def test_token_prefix_is_preserved_in_authorization() -> None:
    """R10-18: ``userToken=`` is part of the token and must reach the header."""
    import asyncio

    import httpx

    from coglink.actions import crip_call

    token = crip_call._user_token({"user_token": "userToken=ABC"})
    assert token == "userToken=ABC"

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": None})

    async def fetch() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
            params = crip_call.parse_params(_call_params())
            await crip_call.call_api(client, params, token or "")

    asyncio.run(fetch())

    assert len(seen) == 1
    assert seen[0].headers["authorization"] == "Bearer userToken=ABC"


# --- R11: 写方法放行、档位判定与 R1 ------------------------------------------


def _write_params(**overrides: object) -> dict[str, object]:
    params = _call_params(method="PUT", path="/usm/camera/change", target="client")
    params.update(overrides)
    return params


def test_rejects_unknown_method() -> None:
    """P11-001 ①: 只接受 GET/POST/PUT/PATCH/DELETE，其余是参数错。"""
    import pytest

    from coglink.actions import crip_call

    for method in ("CONNECT", "", "TRACE"):
        with pytest.raises(crip_call.ParamError):
            crip_call.parse_params(_write_params(method=method))

    assert crip_call.parse_params(_write_params(method="post", confirmed=True)).method == "POST"


def test_rejects_unknown_op() -> None:
    """P11-001 ②: op 只允许 login/call。"""
    import pytest

    from coglink.actions import crip_call

    with pytest.raises(crip_call.ParamError):
        crip_call.parse_params(_call_params(op="delete"))


def test_write_requires_explicit_target() -> None:
    """P11-002: 写方法没有缺省执行位置必须报错，给了 target 才放行。"""
    import pytest

    from coglink.actions import crip_call

    for method in ("POST", "PUT", "PATCH", "DELETE"):
        with pytest.raises(crip_call.ParamError):
            crip_call.parse_params(
                _write_params(method=method, target=None, confirmed=True, confirm_token="t")
            )

    allowed = crip_call.parse_params(_write_params(method="POST", target="client", confirmed=True))
    assert allowed.target == "client"
    assert crip_call.parse_params(_call_params()).target is None


def test_risk_classification(monkeypatch) -> None:
    """P11-035: 判定表抽样 + risk 只许提升 + 提升到 R2 先出占位 plan。"""
    import httpx
    import pytest

    from coglink.actions import crip_call
    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    assert crip_call.classify_risk("GET", "/usm/camera/list") == "R0"
    assert crip_call.classify_risk("DELETE", "/usm/camera") == "R2"
    assert crip_call.classify_risk("POST", "/am/algorithm/package") == "R2"
    assert crip_call.classify_risk("PUT", "/usm/camera/name") == "R1"
    assert crip_call.classify_risk("CONNECT", "/usm/camera") == "R2"
    assert crip_call.classify_risk("PUT", "") == "R2"

    # 降低档位两例
    with pytest.raises(crip_call.ParamError):
        crip_call.parse_params(_write_params(method="POST", risk="R0", confirmed=True))
    with pytest.raises(crip_call.ParamError):
        crip_call.parse_params(
            _write_params(method="DELETE", path="/usm/camera", risk="R1", confirm_token="t")
        )

    # 提升一例：R1 路径传 R2 -> risk_level=R2，先给占位 plan，不发写请求
    upgraded = crip_call.parse_params(_write_params(risk="R2", confirm_token="t"))
    assert upgraded.risk == "R2"
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    result = _run_action(monkeypatch, _write_params(risk="R2", confirm_token="t"), handler)
    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code == ErrorCode.E_INVALID_PARAMS
    assert "R2 需要确认" in result.error.message
    assert seen == []


def test_r1_requires_confirmed(monkeypatch) -> None:
    """P11-006: R1 不带 confirmed=true -> E_INVALID_PARAMS 且不发任何请求。"""
    import httpx

    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    result = _run_action(monkeypatch, _write_params(body={"name": "cam-01"}), handler)

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code == ErrorCode.E_INVALID_PARAMS
    assert "R1 需要确认" in result.error.message
    assert seen == []


def test_r1_reads_before_and_after(monkeypatch) -> None:
    """P11-006: 顺序 GET(读原值) -> PUT(写) -> GET(回读)，before_source=api。"""
    import httpx

    from coglink.protocol.ws import TaskOutcome

    _, public_key = _new_keypair()
    calls: list[str] = []
    reads = iter(
        [
            [{"camera_id": "cam-1", "name": "old-name"}],
            [{"camera_id": "cam-1", "name": "cam-01"}],
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        if path.endswith("/um/user/login"):
            return httpx.Response(200, json={"user_token": "userToken=TK", "user_id": "u1"})
        calls.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json=next(reads))
        return httpx.Response(200, json={"ok": True})

    result = _run_action(
        monkeypatch,
        _write_params(body={"camera_id": "cam-1", "name": "cam-01"}, confirmed=True),
        handler,
    )

    assert calls == ["GET", "PUT", "GET"]
    assert result.outcome is TaskOutcome.SUCCEEDED
    data = result.data
    assert data is not None
    assert data["risk_level"] == "R1"
    assert data["before"] == {"camera_id": "cam-1", "name": "old-name"}
    assert data["after"] == {"camera_id": "cam-1", "name": "cam-01"}
    assert data["verified"] is True
    assert data["before_source"].startswith("/")  # C-03：成功读原值时记录路径


def test_center_validation_allows_write_methods() -> None:
    """R11：center 入口放行 PUT/DELETE/upload，写方法必须显式 target。"""
    import inspect

    import pytest

    from coglink.center.forward import tasks as tasks_mod
    from coglink.common.errors import CogLinkError

    validator = None
    for _, cls in inspect.getmembers(tasks_mod, inspect.isclass):
        if "_validate_crip_call_params" in cls.__dict__:
            validator = cls._validate_crip_call_params
            break
    assert validator is not None

    base = {
        "op": "call",
        "base_url": "https://example.com",
        "username": "u",
        "password": "p",
        "path": "/api/x",
    }
    validator({**base, "method": "PUT", "target": "client"})
    validator({**base, "method": "DELETE", "target": "edge"})
    validator({**base, "method": "patch", "target": "client"})
    validator(
        {
            "op": "upload",
            "base_url": "https://example.com",
            "username": "u",
            "password": "p",
            "target": "client",
            "local_path": "/tmp/x.bin",
            "upload_path": "/am/algorithm/large_file_upload",
            "merge_path": "/am/algorithm/large_file_merge",
            "chunk_size_mb": 32,
            "chunk_timeout_ms": 120000,
        }
    )
    with pytest.raises(CogLinkError):
        validator({**base, "method": "PUT"})  # 缺 target 必须拒绝
    with pytest.raises(CogLinkError):
        validator(
            {
                "op": "upload",
                "base_url": "https://example.com",
                "username": "u",
                "password": "p",
                "target": "client",
                "local_path": "/tmp/x.bin",
                "merge_path": "/am/algorithm/large_file_merge",
            }
        )  # 缺 upload_path 必须拒绝


# --- P6 第2批: 5xx 映射 / 敏感字段 / 未验证字段 -------------------------------


def _write_5xx_handler(public_key: str, status: int, payload: dict[str, object]) -> object:
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        if path.endswith("/um/user/login"):
            return httpx.Response(200, json={"user_token": "userToken=TK", "user_id": "u1"})
        if request.method == "GET":
            return httpx.Response(200, json={"name": "old-name"})
        return httpx.Response(status, json=payload)

    return handler


def test_write_5xx_uses_body_code(monkeypatch) -> None:
    """P11-003 ①: 5xx 写失败按 body errorCode 映射，不直接判 E_TASK_FAILED。"""
    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    _, public_key = _new_keypair()
    result = _run_action(
        monkeypatch,
        _write_params(body={"name": "cam-01"}, confirmed=True),
        _write_5xx_handler(public_key, 500, {"errorCode": 40301}),
    )

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_AUTH_FORBIDDEN
    assert result.error.details["error_code"] == 40301
    assert result.error.details["status"] == 500


def test_unknown_body_code_maps_to_internal(monkeypatch) -> None:
    """P11-003 ②: 未知 errorCode -> E_INTERNAL，但保留原值与 status。"""
    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    _, public_key = _new_keypair()
    result = _run_action(
        monkeypatch,
        _write_params(body={"name": "cam-01"}, confirmed=True),
        _write_5xx_handler(public_key, 500, {"errorCode": 99999}),
    )

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code == ErrorCode.E_INTERNAL
    assert result.error.details["error_code"] == 99999
    assert result.error.details["status"] == 500


def test_write_error_details_scrubbed(monkeypatch) -> None:
    """P11-004: 写失败 details 不得泄漏 password / authorization 值。"""
    from coglink.protocol.ws import TaskOutcome

    _, public_key = _new_keypair()
    result = _run_action(
        monkeypatch,
        _write_params(body={"name": "cam-01"}, confirmed=True),
        _write_5xx_handler(
            public_key,
            500,
            {
                "errorCode": 50001,
                "echo": "opaque-echo",
                "authorization": "opaque-authz",
                "token": "opaque-token",
            },
        ),
    )

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    details = result.error.details
    # 顶层键仍被键名过滤挡掉。
    assert "authorization" not in details
    assert "token" not in details
    # body 是字符串，键过滤管不到；必须对 body 内联掩码，值不得出现。
    assert details.get("redacted") is not True
    body = details["body"]
    assert isinstance(body, str)
    assert "opaque-authz" not in repr(details)
    assert "opaque-token" not in repr(details)
    assert '"authorization":"***"' in body
    # token 会被下游 redact_text 再掩一次（值为 ******），只要键在、原值不在即可。
    assert '"token":' in body
    assert "opaque-token" not in body
    # 只掩敏感键，非敏感字段保持可见。
    assert "opaque-echo" in body


def test_scrub_details_drops_secret_keys() -> None:
    """M14: 值不触发兜底时，敏感键必须由 _SECRET_KEYS 键名过滤单独挡掉。

    写失败 details 的 body 是原始文本，键过滤作用在 details 这一层，
    因此直接钉住 _scrub_details 的键过滤语义。
    """
    from coglink.actions import crip_call

    cleaned = crip_call._scrub_details(
        {"authorization": "opaque-authz", "token": "opaque-token", "keep": 1},
        (),
    )

    assert cleaned == {"keep": 1}


def test_unverified_field_guard(monkeypatch) -> None:
    """P11-031: R1 结果与 R2 plan 都要回传未验证字段，缺确认一律拦截。"""
    import httpx

    from coglink.actions import crip_call
    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    _, public_key = _new_keypair()
    field = "camera_type"
    # 字段名按 fields.md 的「待现场确认」项固定，不从常量自身取值。
    assert field in crip_call.UNVERIFIED_FIELDS
    assert "confidence" in crip_call.UNVERIFIED_FIELDS

    blocked = _run_action(
        monkeypatch,
        _write_params(body={field: "v"}, confirmed=True),
        _write_5xx_handler(public_key, 200, {}),
    )
    assert blocked.outcome is TaskOutcome.FAILED
    assert blocked.error is not None
    assert blocked.error.code == ErrorCode.E_INVALID_PARAMS
    assert "未验证字段" in blocked.error.message

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        if path.endswith("/um/user/login"):
            return httpx.Response(200, json={"user_token": "userToken=TK", "user_id": "u1"})
        if request.method == "GET":
            return httpx.Response(200, json=[{field: "v"}])
        return httpx.Response(200, json={})

    allowed = _run_action(
        monkeypatch,
        _write_params(body={field: "v"}, confirmed=True, acknowledge_unverified=True),
        handler,
    )
    assert allowed.outcome is TaskOutcome.SUCCEEDED
    assert allowed.data is not None
    assert allowed.data["unverified_fields"] == [field]

    r2_params = _call_params(
        method="PUT", path="/am/algorithm/package", target="client", body={field: "v"}
    )
    r2_blocked = _run_action(monkeypatch, r2_params, handler)
    assert r2_blocked.outcome is TaskOutcome.FAILED
    assert r2_blocked.error is not None
    assert r2_blocked.error.code == ErrorCode.E_INVALID_PARAMS

    r2_plan = _run_action(monkeypatch, {**r2_params, "acknowledge_unverified": True}, handler)
    assert r2_plan.outcome is TaskOutcome.SUCCEEDED
    assert r2_plan.data is not None
    assert r2_plan.data["plan"]["unverified_fields"] == [field]


def test_t2_skips_unverified_check(monkeypatch) -> None:
    """P11-031: R2 的 T2 不重复校验 acknowledge_unverified，结果重算字段。"""
    import httpx

    from coglink.protocol.ws import TaskOutcome

    _, public_key = _new_keypair()
    field = "camera_type"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        if path.endswith("/um/user/login"):
            return httpx.Response(200, json={"user_token": "userToken=TK", "user_id": "u1"})
        if request.method == "GET":
            return httpx.Response(200, json=[{field: "v"}])
        return httpx.Response(200, json={})

    r2_params = _call_params(
        method="PUT", path="/am/algorithm/package", target="client", body={field: "v"}
    )
    plan = _run_action(monkeypatch, {**r2_params, "acknowledge_unverified": True}, handler)
    assert plan.outcome is TaskOutcome.SUCCEEDED
    assert plan.data is not None
    token = plan.data["confirm_token"]

    result = _run_action(monkeypatch, {**r2_params, "confirm_token": token}, handler)
    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data is not None
    assert result.data["unverified_fields"] == [field]


# --- P6 第3批: 日志脱敏 / 写请求不重试 ----------------------------------------


def test_write_logs_no_plaintext_values(monkeypatch, caplog) -> None:
    """P11-005: R1 写请求的日志只记白名单字段，绝不出现密码值。"""
    import logging

    import httpx

    from coglink.protocol.ws import TaskOutcome

    caplog.set_level(logging.DEBUG)
    _, public_key = _new_keypair()
    password = "Lit3ral-Passw0rd-XYZ"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        if path.endswith("/um/user/login"):
            return httpx.Response(200, json={"user_token": "userToken=TK", "user_id": "u1"})
        if request.method == "GET":
            return httpx.Response(200, json={"name": "old-name"})
        return httpx.Response(200, json={"ok": True})

    result = _run_action(
        monkeypatch,
        _write_params(password=password, body={"name": "cam-01"}, confirmed=True),
        handler,
    )

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert password not in caplog.text
    assert "userToken=TK" not in caplog.text


def test_write_no_auto_retry(monkeypatch) -> None:
    """P11-025: 写请求失联（E_TASK_UNKNOWN）后只发一次写，不自动重试。"""
    import httpx

    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    _, public_key = _new_keypair()
    writes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        if path.endswith("/um/user/login"):
            return httpx.Response(200, json={"user_token": "userToken=TK", "user_id": "u1"})
        if request.method == "GET":
            return httpx.Response(200, json={"name": "old-name"})
        writes.append(request.method)
        raise httpx.ReadTimeout("write outcome unknown", request=request)

    result = _run_action(
        monkeypatch,
        _write_params(body={"name": "cam-01"}, confirmed=True),
        handler,
    )

    assert writes == ["PUT"]
    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_TASK_UNKNOWN
    assert result.error.retryable is False


def test_upload_unverified_field_guard() -> None:
    """P11-031: op=upload 也解析 acknowledge_unverified，命中未验证字段即拦截。"""
    import asyncio

    from coglink.actions import crip_upload
    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    params: dict[str, object] = {
        "op": "upload",
        "base_url": "https://example.com",
        "username": "u",
        "password": "p",
        "local_path": "/tmp/coglink-upload.bin",
        "upload_path": "/am/algorithm/large_file_upload",
        "merge_path": "/am/algorithm/large_file_merge",
        "save_path": "/am/algorithm/publish/action",
        "target": "client",
        "metadata": {"camera_type": 1},
    }
    result = asyncio.run(crip_upload.upload_action(_task(params), _sink()))
    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code == ErrorCode.E_INVALID_PARAMS
    assert "未验证字段" in result.error.message


def test_upload_token_binds_target(monkeypatch, tmp_path) -> None:
    """P11: token 绑定 target，T2 换执行位置必须判确认无效且零网络请求。"""
    import asyncio

    from coglink.actions import confirmation, crip_upload
    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    local_path = tmp_path / "pkg.bin"
    local_path.write_bytes(b"x")
    base: dict[str, object] = {
        "op": "upload",
        "base_url": "https://example.com",
        "username": "u",
        "password": "p",
        "local_path": str(local_path),
        "upload_path": "/am/algorithm/large_file_upload",
        "merge_path": "/am/algorithm/large_file_merge",
        "save_path": "/am/algorithm/publish/action",
        "target": "edge",
    }
    merge_result: dict[str, object] = {"name": "pkg", "version": "1.0.0", "bytes": 1}
    token = confirmation.issue(
        crip_upload._params_core(crip_upload.parse_upload_params(base), merge_result)
    )

    def _forbidden(*args: object, **kwargs: object) -> object:
        raise AssertionError("验证未通过却发起了网络请求")

    monkeypatch.setattr(crip_upload, "build_client", _forbidden)

    result = asyncio.run(
        crip_upload.upload_action(
            _task(
                {
                    **base,
                    "target": "client",
                    "confirm_token": token,
                    "merge_result": merge_result,
                }
            ),
            _sink(),
        )
    )
    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_INVALID_PARAMS
    assert "确认无效" in result.error.message


def test_upload_rejects_oversized_local_file(tmp_path) -> None:
    """P11-030: local_path 实际文件 > 4 GiB 时参数层直接拒绝。"""
    import pytest

    from coglink.actions import crip_upload

    path = tmp_path / "big.bin"
    with open(path, "wb") as handle:
        handle.truncate(crip_upload.MAX_PACKAGE_BYTES + 1)
    params: dict[str, object] = {
        "base_url": "https://example.com",
        "username": "u",
        "password": "p",
        "local_path": str(path),
        "upload_path": "/am/algorithm/large_file_upload",
        "merge_path": "/am/algorithm/large_file_merge",
        "target": "client",
    }
    with pytest.raises(crip_upload.UploadParamError):
        crip_upload.parse_upload_params(params)


def test_r1_cannot_bypass_unverified_with_token(monkeypatch) -> None:
    """R1 带假 confirm_token 不得跳过未验证字段拦截，且零写请求。"""
    import pytest

    from coglink.actions import crip_call
    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    field = sorted(crip_call.UNVERIFIED_FIELDS)[0]
    params = _write_params(body={field: 1}, confirmed=True, confirm_token="bogus-token")

    with pytest.raises(crip_call.ParamError):
        crip_call.parse_params(dict(params))

    def handler(request: object) -> object:
        import httpx

        assert isinstance(request, httpx.Request)
        raise AssertionError(f"不应发出任何请求：{request.method} {request.url.path}")

    result = _run_action(monkeypatch, params, handler)

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code == ErrorCode.E_INVALID_PARAMS
    assert "未验证字段" in str(getattr(result.error, "message", "")) + repr(result.error.details)


# --- P15 R15 C-02 / C-03 ---------------------------------------------------


def _crip_login_handler(public_key: str, extra):
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        if path.endswith("/um/user/login"):
            return httpx.Response(200, json={"user_token": "userToken=TK"})
        return extra(request)

    return handler


def test_verify_three_states() -> None:
    """C-02：_verify 三态；动作型路径判定为无回读语义。"""
    from coglink.actions import crip_call

    assert crip_call._verify(None, {"a": 1}, readable=False) is None
    assert crip_call._verify({"a": 1}, {"a": 1}) is True
    assert crip_call._verify({"a": 2}, {"a": 1}) is False
    assert crip_call._is_action_write("/vam/stream/job/run")
    assert crip_call._is_action_write("/vam/stream/job/stop")
    assert not crip_call._is_action_write("/usm/camera/change")


def test_action_write_reports_no_readback(monkeypatch) -> None:
    """C-02：纯动作型写接口 -> verified=None + verify_reason=no_readback。"""
    import httpx

    from coglink.protocol.ws import TaskOutcome

    _, public_key = _new_keypair()

    def extra(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    params = _write_params(
        method="POST", path="/vam/stream/job/test", body={"job_id": "j1"}, confirmed=True
    )
    result = _run_action(monkeypatch, params, _crip_login_handler(public_key, extra))

    assert result.outcome is TaskOutcome.SUCCEEDED
    data = result.data or {}
    assert data["verified"] is None
    assert data["verify_reason"] == "no_readback_semantics"
    assert data["before_source"] == "unavailable"


def test_readable_write_mismatch_is_false(monkeypatch) -> None:
    """C-03/C-02：可回读接口回读不一致 -> verified=False，before_source 记路径。"""
    import httpx

    from coglink.protocol.ws import TaskOutcome

    _, public_key = _new_keypair()
    reads = iter(
        [
            [{"camera_id": "cam-1", "name": "old"}],
            [{"camera_id": "cam-1", "name": "different"}],
        ]
    )

    def extra(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/usm/camera/list":
            return httpx.Response(200, json=next(reads))
        return httpx.Response(200, json={"ok": True})

    params = _write_params(
        method="PUT",
        path="/usm/camera/change",
        body={"camera_id": "cam-1", "name": "new"},
        confirmed=True,
    )
    result = _run_action(monkeypatch, params, _crip_login_handler(public_key, extra))

    assert result.outcome is TaskOutcome.SUCCEEDED
    data = result.data or {}
    assert data["before_source"] == "/usm/camera/list"
    assert data["verified"] is False
    assert "verify_reason" not in data


def test_before_unavailable_marks_source(monkeypatch) -> None:
    """C-03：原值读不到 -> before_source=unavailable 且带路径与原因。"""
    import httpx

    from coglink.protocol.ws import TaskOutcome

    _, public_key = _new_keypair()

    def extra(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/usm/camera/list":
            return httpx.Response(500, json={"errorCode": 500})
        return httpx.Response(200, json={"ok": True})

    params = _write_params(
        method="PUT",
        path="/usm/camera/change",
        body={"camera_id": "cam-1", "name": "new"},
        confirmed=True,
    )
    result = _run_action(monkeypatch, params, _crip_login_handler(public_key, extra))

    assert result.outcome is TaskOutcome.SUCCEEDED
    data = result.data or {}
    assert data["before_source"] == "unavailable"
    detail = data["before_source_detail"]
    assert detail["path"] == "/usm/camera/list"
    assert detail["reason"] == "http_500"
    assert data["verified"] is None


from coglink.actions import crip_call  # noqa: E402  (新增 R15 用例使用模块级引用)


def test_r15_c05_unverified_plural_field_is_flagged() -> None:
    """C-05：写接口实际字段是复数 camera_types，也必须命中保护。"""
    params = crip_call.parse_params(
        {
            "op": "call",
            "base_url": "http://example.invalid",
            "username": "u",
            "password": "p",
            "method": "POST",
            "path": "/usm/camera/add",
            "target": "edge",
            "confirmed": True,
            "body": {"camera_types": [1]},
        }
    )
    assert crip_call._unverified_fields(params) == ["camera_types"]


def test_r15_c05_unverified_write_is_rejected() -> None:
    """C-05：含未验证字段且未 acknowledge 的写请求被拒绝，且不发起网络请求。"""
    import asyncio
    from types import SimpleNamespace

    payload = {
        "op": "call",
        "base_url": "http://example.invalid",
        "username": "u",
        "password": "p",
        "method": "POST",
        "path": "/usm/camera/add",
        "target": "edge",
        "confirmed": True,
        "body": {"camera_types": [1]},
    }
    task = SimpleNamespace(request_id="r", task_id="t", params=payload)

    class _Sink:
        async def report(self, *_args: object, **_kwargs: object) -> None:
            raise AssertionError("未验证字段检查不应走到网络阶段")

    result = asyncio.run(crip_call.crip_call_action(task, _Sink()))
    assert result.outcome.value == "failed"
    assert result.error is not None
    assert result.error.code.value == "E_INVALID_PARAMS"
    assert "未验证字段" in result.error.message


def test_r15_c06_readonly_post_whitelist() -> None:
    """C-06：只读 POST 查询判 R0；/callback/test 会真实发包，仍判 R1。"""
    assert crip_call.classify_risk("POST", "/cb/log/search") == "R0"
    assert crip_call.classify_risk("POST", "/urp/callback/test") == "R1"


# --- R18-B1: 真实平台登录失败形状（400 + data.errorCode） -------------------


def _nested_login_failure() -> object:
    import httpx

    return httpx.Response(
        400,
        json={"data": {"errorCode": 210020030, "errorMsg": "1,用户名或密码不正确。"}},
    )


def test_login_rejects_nested_business_error_400(monkeypatch) -> None:
    """R18-B1 ①：真实平台是 400 + data.errorCode，必须判 failed/authenticated=false。"""
    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    _, public_key = _new_keypair()
    handler = _login_handler(public_key, _nested_login_failure())

    result = _run_action(monkeypatch, _call_params(op="login"), handler)

    assert result.outcome is TaskOutcome.FAILED
    assert result.data is not None
    assert result.data["authenticated"] is False
    assert result.error is not None
    assert result.error.code == ErrorCode.E_AUTH_UNAUTHORIZED
    assert result.error.details is not None
    assert result.error.details["error_code"] == 210020030
    assert result.error.details["status"] == 400
    assert "210020030" in result.error.message
    assert "用户名或密码不正确" in result.error.message


def test_login_rejects_non_json_error_response(monkeypatch) -> None:
    """R18-B1 ②：400 + 非 JSON（网关页）也要折成统一错误，不抛异常。"""
    import httpx

    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    _, public_key = _new_keypair()
    handler = _login_handler(public_key, httpx.Response(400, text="<html>bad gateway</html>"))

    result = _run_action(monkeypatch, _call_params(op="login"), handler)

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code == ErrorCode.E_AUTH_UNAUTHORIZED


def test_login_rejects_nested_business_error_with_200(monkeypatch) -> None:
    """R18-B1 ③：200 + data.errorCode 同样不是成功。"""
    import httpx

    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    _, public_key = _new_keypair()
    handler = _login_handler(
        public_key, httpx.Response(200, json={"data": {"errorCode": 210014001}})
    )

    result = _run_action(monkeypatch, _call_params(op="login"), handler)

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code == ErrorCode.E_AUTH_UNAUTHORIZED


def test_login_rejects_missing_token_with_200(monkeypatch) -> None:
    """R18-B1 ④：200 但无 user_token，op=login 不得返回成功。"""
    import httpx

    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    _, public_key = _new_keypair()
    handler = _login_handler(public_key, httpx.Response(200, json={"user_id": "u1"}))

    result = _run_action(monkeypatch, _call_params(op="login"), handler)

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code == ErrorCode.E_AUTH_UNAUTHORIZED


def test_login_success_still_reports_authenticated(monkeypatch) -> None:
    """R18-B1 ⑤（反向防回归）：有效凭据必须仍成功。"""
    import httpx

    from coglink.protocol.ws import TaskOutcome

    _, public_key = _new_keypair()
    handler = _login_handler(
        public_key, httpx.Response(200, json={"user_token": "userToken=TK", "user_id": "u1"})
    )

    result = _run_action(monkeypatch, _call_params(op="login"), handler)

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data is not None
    assert result.data["authenticated"] is True
    assert result.error is None
    assert "token" not in result.data
    assert "user_token" not in result.data


# --- R18-B3: 日志口径（不可达带 base_url/底层异常；错误路径不留 info） --------


def test_unreachable_log_has_base_url_and_cause(monkeypatch, caplog) -> None:
    """R18-B3 ③：不可达日志 warning，且含 base_url、主机端口、底层异常。"""
    import logging

    import httpx

    caplog.set_level(logging.INFO, logger="coglink.actions.crip_call")
    _, public_key = _new_keypair()

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    result = _run_action(
        monkeypatch, _call_params(op="login", base_url="http://127.0.0.1:1"), handler
    )

    assert result.error is not None
    assert result.error.details == {"reachable": False}
    records = [record for record in caplog.records if "不可达" in record.getMessage()]
    assert records, "必须留下不可达日志"
    assert records[0].levelno >= logging.WARNING
    text = records[0].getMessage()
    assert "base_url=http://127.0.0.1:1" in text
    assert "127.0.0.1:1" in text
    assert "ConnectError" in text


def test_invalid_params_log_is_not_info(monkeypatch, caplog) -> None:
    """R18-B3 ④：参数非法的日志级别不得是 info。"""
    import logging

    caplog.set_level(logging.INFO, logger="coglink.actions.crip_call")

    def handler(request: object) -> object:
        raise AssertionError("参数非法时不应发请求")

    result = _run_action(monkeypatch, _call_params(op="login", base_url=""), handler)

    assert result.error is not None
    records = [record for record in caplog.records if "参数非法" in record.getMessage()]
    assert records, "必须留下参数非法日志"
    assert records[0].levelno >= logging.WARNING


def test_scrub_details_masks_url_userinfo() -> None:
    """R18：flow 的 executed_steps 会记录 stream_url，URL 里的摄像头密码必须脱敏。"""
    from coglink.actions import crip_call

    cleaned = crip_call._scrub_details(
        {"path": "/usm/camera/add", "body": {"stream_url": "rtsp://admin:s3cret@10.0.0.1/live"}},
        (),
    )

    text = str(cleaned)
    assert "s3cret" not in text
    assert "admin:******@" in text
