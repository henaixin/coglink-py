"""P11 W-2: R2 两阶段确认（自包含 confirm_token，见规格 §1.3）。"""

from __future__ import annotations

import base64
import hashlib
import re
import time

import pytest

from coglink.actions import confirmation, crip_call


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


def _run(monkeypatch, params: dict[str, object], handler):
    import asyncio

    import httpx

    transport = httpx.MockTransport(handler)

    def _build_client(timeout_ms: int) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport)

    async def _fake_login(client, call_params, user_agent):
        return httpx.Response(200, json={"user_token": "userToken=TK", "user_id": "u1"})

    monkeypatch.setattr(crip_call, "build_client", _build_client)
    monkeypatch.setattr(crip_call, "_login_exchange", _fake_login)
    return asyncio.run(crip_call.crip_call_action(_task(params), _sink()))


def _r2_params(**overrides: object) -> dict[str, object]:
    params: dict[str, object] = {
        "op": "call",
        "base_url": "https://camera.example.com",
        "username": "operator",
        "password": "s3cret",
        "method": "PUT",
        "path": "/am/algorithm/publish/action",
        "target": "client",
        "body": {"algorithm_uuid": "alg-1", "version": "2.0"},
    }
    params.update(overrides)
    return params


def _core(**overrides: object) -> dict[str, object]:
    core: dict[str, object] = {
        "method": "PUT",
        "path": "/am/algorithm/publish/action",
        "body": {"algorithm_uuid": "alg-1", "version": "2.0"},
        "risk": "R2",
        "target": "client",
    }
    core.update(overrides)
    return core


def _handler(read_values: list[object], seen: list[tuple[str, str]]):
    import httpx

    values = iter(read_values)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "GET":
            value = next(values)
            if isinstance(value, dict):
                # 列表读取按主键匹配；把测试数据补成一行列表。
                if request.url.path == "/usm/camera":
                    value = {"camera_id": "cam-1", **value}
                else:
                    value = {"algorithm_uuid": "alg-1", **value}
                return httpx.Response(200, json=[value])
            return httpx.Response(200, json=value)
        return httpx.Response(200, json={"ok": True})

    return handler


@pytest.fixture(autouse=True)
def _fresh_confirmation() -> object:
    confirmation.reset_for_tests()
    yield
    confirmation.reset_for_tests()


def test_r2_returns_plan_first(monkeypatch) -> None:
    """P11-007 ①：不带 token 只返回 plan + token，不发出写请求。"""
    from coglink.protocol.ws import TaskOutcome

    seen: list[tuple[str, str]] = []
    result = _run(monkeypatch, _r2_params(), _handler([{"version": "1.0"}], seen))

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data is not None
    assert result.data["risk_level"] == "R2"
    assert result.data["confirm_token"]
    assert result.data["plan"]["method"] == "PUT"
    assert [method for method, _ in seen] == ["GET"]


def test_r2_rejects_invalid_token(monkeypatch) -> None:
    """P11-007 ②：无效 token → E_INVALID_PARAMS，且不发任何请求。"""
    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    seen: list[tuple[str, str]] = []
    result = _run(monkeypatch, _r2_params(confirm_token="not-a-token"), _handler([], seen))

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code == ErrorCode.E_INVALID_PARAMS
    assert "确认无效" in result.error.message
    assert seen == []


def test_r2_executes_with_valid_token(monkeypatch) -> None:
    """P11-007 ③ / P11-008：带合法 token 才执行写，并回传 confirmation。"""
    from coglink.protocol.ws import TaskOutcome

    first = _run(monkeypatch, _r2_params(), _handler([{"version": "1.0"}], []))
    assert first.data is not None
    token = first.data["confirm_token"]

    seen: list[tuple[str, str]] = []
    second = _run(
        monkeypatch,
        _r2_params(confirm_token=token),
        _handler([{"version": "1.0"}, {"version": "2.0"}], seen),
    )

    assert second.outcome is TaskOutcome.SUCCEEDED
    data = second.data
    assert data is not None
    assert data["risk_level"] == "R2"
    assert data["before"] == {"algorithm_uuid": "alg-1", "version": "1.0"}
    assert data["after"] == {"algorithm_uuid": "alg-1", "version": "2.0"}
    assert data["verified"] is True
    assert data["before_source"] == "/am/algorithm/installed/list"
    assert [method for method, _ in seen] == ["GET", "PUT", "GET"]
    conf = data["confirmation"]
    assert set(conf) == {"token_sha256_prefix", "issued_at", "used_at"}
    assert conf["token_sha256_prefix"] == hashlib.sha256(token.encode()).hexdigest()[:8]
    assert conf["issued_at"].endswith("Z")
    assert conf["used_at"].endswith("Z")


def test_plan_contents(monkeypatch) -> None:
    """P11-036：plan 字段齐全、impact 非空，token 是长度 >40 的 base64url。"""
    seen: list[tuple[str, str]] = []
    result = _run(monkeypatch, _r2_params(), _handler([{"version": "1.0"}], seen))

    assert result.data is not None
    data = result.data
    plan = data["plan"]
    assert {"method", "path", "body", "before", "impact"} <= set(plan)
    assert plan["method"] == "PUT"
    assert plan["path"] == "/am/algorithm/publish/action"
    assert plan["body"] == {"algorithm_uuid": "alg-1", "version": "2.0"}
    assert plan["before"] == {"algorithm_uuid": "alg-1", "version": "1.0"}
    assert plan["unverified_fields"] == []
    assert isinstance(plan["impact"], list) and plan["impact"]
    assert all(isinstance(item, str) and item for item in plan["impact"])

    token = data["confirm_token"]
    assert isinstance(token, str)
    assert len(token) > 40
    assert re.fullmatch(r"[A-Za-z0-9_-]+", token)
    assert base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    assert seen and all(method == "GET" for method, _ in seen)


def test_token_expires(monkeypatch) -> None:
    """P11-028：签发超过 5 分钟 → 「确认已过期」，不发请求。"""
    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    issued = int(time.time() * 1000) - 6 * 60 * 1000
    token = confirmation.issue(_core(), now_ms=issued)

    seen: list[tuple[str, str]] = []
    result = _run(
        monkeypatch,
        _r2_params(confirm_token=token),
        _handler([{"version": "1.0"}], seen),
    )

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code == ErrorCode.E_INVALID_PARAMS
    assert "确认已过期" in result.error.message
    assert seen == []


def test_token_bound_to_params_core(monkeypatch) -> None:
    """P11-029：改动 body 后旧 token 失效 → 「确认无效」，不发写请求。"""
    from coglink.protocol.ws import TaskOutcome

    first = _run(monkeypatch, _r2_params(), _handler([{"version": "1.0"}], []))
    token = first.data["confirm_token"]

    seen: list[tuple[str, str]] = []
    result = _run(
        monkeypatch,
        _r2_params(body={"version": "3.0"}, confirm_token=token),
        _handler([], seen),
    )

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert "确认无效" in result.error.message
    assert seen == []


def test_before_drift_not_blocking(monkeypatch) -> None:
    """P11-039：T1 之后 before 漂移，T2 同 token 仍执行，结果用 T2 重读值。"""
    from coglink.protocol.ws import TaskOutcome

    first = _run(monkeypatch, _r2_params(), _handler([{"version": "1.0"}], []))
    token = first.data["confirm_token"]

    result = _run(
        monkeypatch,
        _r2_params(confirm_token=token),
        _handler([{"version": "1.1"}, {"version": "2.0"}], []),
    )

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data is not None
    assert result.data["before"] == {"algorithm_uuid": "alg-1", "version": "1.1"}
    assert result.data["before"] != {"algorithm_uuid": "alg-1", "version": "1.0"}


def test_token_binds_params_only(monkeypatch) -> None:
    """P11-040：op=call 时 before 变化不影响 token（它不进 params_core）。"""
    from coglink.protocol.ws import TaskOutcome

    first = _run(monkeypatch, _r2_params(), _handler([{"version": "1.0"}], []))
    token = first.data["confirm_token"]

    seen: list[tuple[str, str]] = []
    result = _run(
        monkeypatch,
        _r2_params(before={"version": "0.9"}, confirm_token=token),
        _handler([{"version": "1.0"}, {"version": "2.0"}], seen),
    )

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data is not None
    assert result.data["before_source"] == "/am/algorithm/installed/list"
    assert [method for method, _ in seen].count("PUT") == 1


def test_token_single_use(monkeypatch) -> None:
    """P11-042：同一 token 第二次使用 → 「确认已使用」，不再发写请求。"""
    from coglink.protocol.ws import TaskOutcome

    first = _run(monkeypatch, _r2_params(), _handler([{"version": "1.0"}], []))
    token = first.data["confirm_token"]

    second = _run(
        monkeypatch,
        _r2_params(confirm_token=token),
        _handler([{"version": "1.0"}, {"version": "2.0"}], []),
    )
    assert second.outcome is TaskOutcome.SUCCEEDED

    seen: list[tuple[str, str]] = []
    third = _run(
        monkeypatch,
        _r2_params(confirm_token=token),
        _handler([{"version": "1.0"}], seen),
    )

    assert third.outcome is TaskOutcome.FAILED
    assert third.error is not None
    assert "确认已使用" in third.error.message
    assert seen == []


def test_token_invalid_after_key_rotation(monkeypatch) -> None:
    """P11-043：换密钥（等价重启）后旧 token 验签失败。"""
    from coglink.protocol.ws import TaskOutcome

    first = _run(monkeypatch, _r2_params(), _handler([{"version": "1.0"}], []))
    token = first.data["confirm_token"]

    confirmation.reset_for_tests()

    seen: list[tuple[str, str]] = []
    result = _run(
        monkeypatch,
        _r2_params(confirm_token=token),
        _handler([{"version": "1.0"}], seen),
    )

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert "确认无效（签名不符）" in result.error.message
    assert seen == []


# --- P6 第3批: 回读不一致 / before 来源 / 档位提升 ---------------------------


def _r1_params(**overrides: object) -> dict[str, object]:
    params: dict[str, object] = {
        "op": "call",
        "base_url": "https://camera.example.com",
        "username": "operator",
        "password": "s3cret",
        "method": "PUT",
        "path": "/usm/camera/change",
        "target": "client",
        "body": {"camera_id": "cam-1", "name": "cam-01"},
        "confirmed": True,
    }
    params.update(overrides)
    return params


def test_verified_false_no_rollback(monkeypatch) -> None:
    """P11-033: 回读与写入不一致 -> verified=false，且不再发写请求。"""
    from coglink.protocol.ws import TaskOutcome

    seen: list[tuple[str, str]] = []
    result = _run(
        monkeypatch,
        _r1_params(),
        _handler(
            [
                [{"camera_id": "cam-1", "name": "old-name"}],
                [{"camera_id": "cam-1", "name": "still-old"}],
            ],
            seen,
        ),
    )

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data is not None
    assert result.data["verified"] is False
    assert result.data["before"] == {"camera_id": "cam-1", "name": "old-name"}
    assert result.data["after"] == {"camera_id": "cam-1", "name": "still-old"}
    assert result.data["before"] != result.data["after"]
    assert [method for method, _ in seen].count("PUT") == 1


def test_before_from_user(monkeypatch) -> None:
    """P11-034: 无详情接口 + 入参 before -> before_source=user，写前无 GET。"""
    from coglink.protocol.ws import TaskOutcome

    seen: list[tuple[str, str]] = []
    result = _run(
        monkeypatch,
        _r1_params(
            path="/usm/camera/threshold",
            body={"threshold": 5},
            before={"threshold": 3},
        ),
        _handler([{"threshold": 5}], seen),
    )

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data is not None
    assert result.data["before_source"] == "user"
    assert result.data["before"] == {"threshold": 3}
    # 写请求之前没有 GET；写之后只有一次回读 GET。
    assert [method for method, _ in seen] == ["PUT", "GET"]


def test_before_from_api(monkeypatch) -> None:
    """P11-041: 有详情接口 -> before_source=api，且发出读原值 GET。"""
    from coglink.protocol.ws import TaskOutcome

    seen: list[tuple[str, str]] = []
    result = _run(
        monkeypatch,
        _r1_params(),
        _handler(
            [
                [{"camera_id": "cam-1", "name": "old-name"}],
                [{"camera_id": "cam-1", "name": "cam-01"}],
            ],
            seen,
        ),
    )

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data is not None
    assert result.data["before_source"] == "/usm/camera/list"
    assert result.data["before"] == {"camera_id": "cam-1", "name": "old-name"}
    assert [method for method, _ in seen] == ["GET", "PUT", "GET"]
    assert seen[0][1] == "/usm/camera/list"
    assert seen[0][0] == "GET"


def test_risk_upgrade_takes_effect(monkeypatch) -> None:
    """P11-038: R1 路径传 risk=R2 -> risk_level=R2、先出 plan、无 token 不写。"""
    from coglink.protocol.ws import TaskOutcome

    seen: list[tuple[str, str]] = []
    result = _run(monkeypatch, _r1_params(risk="R2"), _handler([{"name": "old-name"}], seen))

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data is not None
    assert result.data["risk_level"] == "R2"
    assert result.data["confirm_token"]
    assert result.data["plan"]["method"] == "PUT"
    assert "PUT" not in [method for method, _ in seen]
