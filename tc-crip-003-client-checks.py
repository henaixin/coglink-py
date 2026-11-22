#!/usr/bin/env python3
"""TC-CRIP-003 客户端检查脚本（1.3.3 重建版）。

原脚本（`tc-crip-003-client-checks.py`）与 1.3.2 结果 JSON 未随仓库交付，这里按
`TC-CRIP-003-遗留问题与测试方法.md` 的 7 组结构与 7 条问题重建，保持「同一脚本、
同一断言、同一份数据，只换客户端版本」的可比性原则。

用法：

    python tc-crip-003-client-checks.py --json tc-crip-003-results-1.3.3.json
    python tc-crip-003-client-checks.py --show-version

退出码：0 = FAIL 为 0；1 = 有 FAIL。

所有检查都在本进程内走 `build_server()` 的 MCP 声明层（与真机脚本同一条工具面），
不建真实会话、不碰现场设备；登录失败用 `httpx.MockTransport` 造真实回包形状。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import tempfile
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

import coglink
from coglink.actions import crip_call
from coglink.client.kb_tools import KbTools
from coglink.client.mcp_server import DeviceSnapshot, LjbTools, build_server
from coglink.client.sync_tools import SyncTools
from coglink.common import sm2
from coglink.common.time import utc_now
from coglink.edge.__main__ import build_registry

BASE = "http://crip.example.test"
UA = "coglink-edge/1.0 (crip_call)"


# ---------------------------------------------------------------- 基础设施


def _new_keypair() -> tuple[int, str]:
    d = int.from_bytes(__import__("os").urandom(32), "big") % (sm2._N - 1) + 1
    point = sm2._point_mul(d, sm2._G)
    assert point is not None
    x, y = point
    return d, "04" + x.to_bytes(32, "big").hex() + y.to_bytes(32, "big").hex()


def _login_mock(response: httpx.Response) -> Any:
    """公钥 200 + 登录 POST 返回指定响应；用于复刻真实失败形状。"""
    _, public_key = _new_keypair()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        return response

    transport = httpx.MockTransport(handler)

    def build_client(timeout_ms: int) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport)

    return patch.object(crip_call, "build_client", build_client)


@contextmanager
def _unreachable_client() -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    transport = httpx.MockTransport(handler)

    def build_client(timeout_ms: int) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport)

    with patch.object(crip_call, "build_client", build_client):
        yield


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:  # pragma: no cover - 直接调用
        self.records.append(record)


@contextmanager
def _capture_crip_logs() -> Any:
    logger = logging.getLogger("coglink.actions.crip_call")
    handler = _Capture()
    old_level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)


class Case:
    def __init__(self, case_id: str, group: str, name: str, run: Callable[[], Any]) -> None:
        self.id = case_id
        self.group = group
        self.name = name
        self.run = run


def _code(body: object) -> str | None:
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            return str(code) if code is not None else None
    return None


def _actual(body: object) -> str:
    text = json.dumps(body, ensure_ascii=False, default=str)
    return text[:500]


# ---------------------------------------------------------------- 场景装配


async def _call(server: Any, tool: str, args: dict[str, object]) -> tuple[Any, object]:
    try:
        result = await server.call_tool(tool, args)
    except Exception as exc:  # schema 层异常（旧版会把 dict_type 抛到这里）
        return None, f"EXC:{type(exc).__name__}:{exc}"
    if not result.content:
        return result, {}
    text = result.content[0].text
    try:
        body = json.loads(text)
    except ValueError:
        body = text
    return result, body


def _expect_code(code: str) -> Callable[[object, object], tuple[str, str]]:
    def check(_result: Any, body: object) -> tuple[str, str]:
        actual = _code(body)
        return ("PASS" if actual == code else "FAIL", _actual(body))

    return check


def _self_check(result: Any, body: object) -> tuple[str, str]:
    """用于自带断言的用例：run() 已经返回 ("PASS"/"FAIL", actual)。"""
    return (str(result), str(body))


def _expect_unified(result: Any, body: object) -> tuple[str, str]:
    error = body.get("error") if isinstance(body, dict) else None
    text = json.dumps(body, ensure_ascii=False, default=str)
    ok = (
        getattr(result, "is_error", False) is True
        and isinstance(error, dict)
        and {"code", "message", "retryable", "source", "request_id"} <= set(error)
        and error.get("code") == "E_INVALID_PARAMS"
        and "dict_type" not in text
        and "validation error" not in text
        and any("\u4e00" <= char <= "\u9fff" for char in str(error.get("message", "")))
    )
    return ("PASS" if ok else "FAIL", text[:500])


# ---------------------------------------------------------------- 主流程


async def run(json_path: Path | None) -> int:
    tmp = Path(tempfile.mkdtemp(prefix="tc-crip-003-"))
    tools = LjbTools(
        snapshot=DeviceSnapshot(
            devices=[
                {
                    "device_id": "dev-a",
                    "device_code": "AAAA-BBBB-CCCC",
                    "name": "Alpha",
                    "online": True,
                    "os": "linux",
                    "arch": "x86_64",
                    "agent_version": "1.3.3",
                },
                {
                    "device_id": "dev-b",
                    "name": "Beta",
                    "online": True,
                    "os": "windows",
                    "arch": "amd64",
                    "agent_version": "1.3.2",
                },
                {
                    "device_id": "dev-c",
                    "name": "Gamma",
                    "online": False,
                    "os": "linux",
                    "arch": "x86_64",
                    "agent_version": "1.3.1",
                },
            ],
            fetched_at=utc_now(),
        ),
        local_registry=build_registry(),
    )
    server = build_server(
        tools,
        KbTools(workspace=tmp / "kb", state_dir=tmp / "kb-state"),
        SyncTools(
            node_id="tc-crip-003",
            workspace=tmp / "sync",
            state_dir=tmp / "sync-state",
            api_url="http://center.test",
        ),
    )

    state: dict[str, object] = {}
    cases: list[Case] = []

    def add(case_id: str, group: str, name: str, fn: Callable[[], Any]) -> None:
        cases.append(Case(case_id, group, name, fn))

    # -- L：动作白名单与 args 形状（6） --------------------------------------
    async def l_unknown() -> tuple[Any, object]:
        return await _call(server, "ljb_call", {"action": "rm_rf"})

    add("L-01", "L", "未知 action → E_INVALID_PARAMS", l_unknown)

    async def l_args_list() -> tuple[Any, object]:
        return await _call(server, "ljb_call", {"action": "exec", "args": ["echo", "hi"]})

    add(
        "L-02",
        "L",
        "args 类型错误 → 统一错误对象（#4）",
        l_args_list,
    )

    async def l_target_bad() -> tuple[Any, object]:
        return await _call(
            server,
            "ljb_call",
            {"action": "exec", "args": {"command": "echo hi", "target": "bad"}},
        )

    add("L-03", "L", "未知 target → E_INVALID_PARAMS", l_target_bad)

    async def l_default_target() -> tuple[Any, object]:
        return await _call(
            server,
            "ljb_call",
            {
                "action": "crip_call",
                "args": {
                    "op": "call",
                    "base_url": BASE,
                    "username": "u",
                    "password": "p",
                    "method": "POST",
                    "path": "/x",
                },
            },
        )

    add("L-04", "L", "缺省 target 非 GET → E_INVALID_PARAMS", l_default_target)

    async def l_invalid_log_level() -> tuple[Any, object]:
        with _capture_crip_logs() as captured:
            result, body = await _call(
                server,
                "ljb_call",
                {"action": "crip_call", "args": {"op": "login", "base_url": ""}},
            )
        records = [item for item in captured.records if "参数非法" in item.getMessage()]
        level = records[0].levelno if records else logging.NOTSET
        ok = _code(body) == "E_INVALID_PARAMS" and level >= logging.WARNING
        return ("PASS" if ok else "FAIL", f"level={level} " + _actual(body))

    add("L-05", "L", "参数非法日志 ≥ warning（#6）", l_invalid_log_level)

    async def l_unreachable_log() -> tuple[Any, object]:
        with _capture_crip_logs() as captured, _unreachable_client():
            _result, body = await _call(
                server,
                "ljb_call",
                {
                    "action": "crip_call",
                    "args": {
                        "op": "login",
                        "base_url": "http://127.0.0.1:1",
                        "username": "u",
                        "password": "p",
                    },
                },
            )
        records = [item for item in captured.records if "不可达" in item.getMessage()]
        text = records[0].getMessage() if records else ""
        ok = (
            bool(records)
            and records[0].levelno >= logging.WARNING
            and "base_url=http://127.0.0.1:1" in text
            and "127.0.0.1:1" in text
            and "ConnectError" in text
            and _code(body) == "E_TASK_FAILED"
        )
        return ("PASS" if ok else "FAIL", text or _actual(body))

    add("L-06", "L", "不可达日志含 base_url/底层异常（#5）", l_unreachable_log)

    # -- C：crip_call 参数/确认/返回体（22） ---------------------------------
    c_args: list[tuple[str, str, dict[str, object]]] = [
        ("C-01", "op 缺失", {"base_url": BASE}),
        ("C-02", "op 非法", {"op": "nope", "base_url": BASE, "username": "u", "password": "p"}),
        ("C-03", "base_url 缺失", {"op": "login"}),
        (
            "C-04",
            "base_url scheme 非法",
            {"op": "login", "base_url": "ftp://x", "username": "u", "password": "p"},
        ),
        ("C-05", "username 缺失", {"op": "login", "base_url": BASE, "password": "p"}),
        ("C-06", "password 缺失", {"op": "login", "base_url": BASE, "username": "u"}),
        (
            "C-07",
            "op=call method 缺失",
            {"op": "call", "base_url": BASE, "username": "u", "password": "p", "path": "/x"},
        ),
        (
            "C-08",
            "method 非法",
            {
                "op": "call",
                "base_url": BASE,
                "username": "u",
                "password": "p",
                "method": "TRACE",
                "path": "/x",
            },
        ),
        (
            "C-09",
            "path 缺失",
            {
                "op": "call",
                "base_url": BASE,
                "username": "u",
                "password": "p",
                "method": "GET",
            },
        ),
        (
            "C-10",
            "body 非 dict",
            {
                "op": "call",
                "base_url": BASE,
                "username": "u",
                "password": "p",
                "method": "POST",
                "path": "/x",
                "target": "client",
                "confirmed": True,
                "body": ["x"],
            },
        ),
        (
            "C-11",
            "写操作缺 target",
            {
                "op": "call",
                "base_url": BASE,
                "username": "u",
                "password": "p",
                "method": "POST",
                "path": "/x",
                "confirmed": True,
            },
        ),
        (
            "C-12",
            "R1 缺 confirmed",
            {
                "op": "call",
                "base_url": BASE,
                "username": "u",
                "password": "p",
                "method": "POST",
                "path": "/x",
                "target": "client",
            },
        ),
        (
            "C-13",
            "confirm_token 用于 R1",
            {
                "op": "call",
                "base_url": BASE,
                "username": "u",
                "password": "p",
                "method": "POST",
                "path": "/x",
                "target": "client",
                "confirmed": True,
                "confirm_token": "x",
            },
        ),
        (
            "C-17",
            "threshold 缺 job_id",
            {
                "op": "threshold",
                "base_url": BASE,
                "username": "u",
                "password": "p",
                "target": "client",
                "confirmed": True,
                "algorithm_id": 28,
                "patches": [{"name": "det_th", "vals": [0.5]}],
            },
        ),
        (
            "C-18",
            "threshold 缺 target",
            {
                "op": "threshold",
                "base_url": BASE,
                "username": "u",
                "password": "p",
                "confirmed": True,
                "job_id": "job-1",
                "algorithm_id": 28,
                "patches": [{"name": "det_th", "vals": [0.5]}],
            },
        ),
        (
            "C-19",
            "threshold 缺 confirmed",
            {
                "op": "threshold",
                "base_url": BASE,
                "username": "u",
                "password": "p",
                "target": "client",
                "job_id": "job-1",
                "algorithm_id": 28,
                "patches": [{"name": "det_th", "vals": [0.5]}],
            },
        ),
        (
            "C-20",
            "batch 缺 confirmed",
            {
                "op": "batch",
                "base_url": BASE,
                "username": "u",
                "password": "p",
                "items": [],
            },
        ),
        (
            "C-21",
            "batch items 非数组",
            {
                "op": "batch",
                "base_url": BASE,
                "username": "u",
                "password": "p",
                "confirmed": True,
                "items": {},
            },
        ),
        (
            "C-22",
            "batch item 含 target",
            {
                "op": "batch",
                "base_url": BASE,
                "username": "u",
                "password": "p",
                "confirmed": True,
                "items": [
                    {"op": "call", "method": "GET", "path": "/x", "target": "client"}
                ],
            },
        ),
    ]
    for case_id, name, args in c_args:

        def _make(args: dict[str, object]) -> Callable[[], Any]:
            async def _run() -> tuple[Any, object]:
                return await _call(server, "ljb_call", {"action": "crip_call", "args": args})

            return _run

        add(case_id, "C", f"{name} → E_INVALID_PARAMS", _make(args))

    async def c_bad_credentials() -> tuple[Any, object]:
        response = httpx.Response(
            400, json={"data": {"errorCode": 210020030, "errorMsg": "1,用户名或密码不正确。"}}
        )
        with _login_mock(response):
            return await _call(
                server,
                "ljb_call",
                {
                    "action": "crip_call",
                    "args": {
                        "op": "call",
                        "base_url": BASE,
                        "username": "tc-probe-nonexistent",
                        "password": "NotARealPassword123",
                        "method": "GET",
                        "path": "/usm/camera/group",
                    },
                },
            )

    add("C-14", "C", "错凭据 op=call → E_AUTH_UNAUTHORIZED（判据更新）", c_bad_credentials)

    async def c_login_false_success() -> tuple[Any, object]:
        response = httpx.Response(
            400, json={"data": {"errorCode": 210020030, "errorMsg": "1,用户名或密码不正确。"}}
        )
        with _login_mock(response):
            _result, body = await _call(
                server,
                "ljb_call",
                {
                    "action": "crip_call",
                    "args": {
                        "op": "login",
                        "base_url": BASE,
                        "username": "tc-probe-nonexistent",
                        "password": "NotARealPassword123",
                    },
                },
            )
        data = body.get("data") if isinstance(body, dict) else None
        ok = (
            isinstance(body, dict)
            and body.get("outcome") == "failed"
            and isinstance(data, dict)
            and data.get("authenticated") is False
            and _code(body) == "E_AUTH_UNAUTHORIZED"
        )
        return ("PASS" if ok else "FAIL", _actual(body))

    add("C-15", "C", "错凭据 op=login → failed/authenticated=false（#1）", c_login_false_success)

    async def c_local_source() -> tuple[Any, object]:
        _result, body = await _call(
            server,
            "ljb_call",
            {"action": "crip_call", "args": {"base_url": BASE}},
        )
        error = body.get("error") if isinstance(body, dict) else None
        source = error.get("source") if isinstance(error, dict) else None
        return ("PASS" if source == "local-client" else "FAIL", _actual(body))

    add("C-16", "C", "本机执行 source=local-client（#2）", c_local_source)

    # -- A：其余动作的会话门禁与校验顺序（8） --------------------------------
    async def a_deadline(ms: int) -> tuple[Any, object]:
        return await _call(
            server,
            "ljb_call",
            {"action": "exec", "args": {"command": "echo hi"}, "deadline_ms": ms},
        )

    add("A-01", "A", "deadline_ms=-1 先回 E_INVALID_PARAMS（#3）", lambda: a_deadline(-1))
    add(
        "A-02",
        "A",
        "deadline_ms=1800001 先回 E_TTL_EXCEED（#3）",
        lambda: a_deadline(1_800_001),
    )
    add(
        "A-03",
        "A",
        "deadline_ms=1800000 无会话仍 E_TASK_NOT_STARTED",
        lambda: a_deadline(1_800_000),
    )

    async def a_serial_empty() -> tuple[Any, object]:
        return await _call(server, "ljb_call", {"action": "serial_exec", "args": {}})

    add("A-04", "A", "serial_exec 空参数先回 E_INVALID_PARAMS（#3）", a_serial_empty)

    async def a_serial_port() -> tuple[Any, object]:
        return await _call(
            server,
            "ljb_call",
            {"action": "serial_exec", "args": {"op": "exec", "target": "client"}},
        )

    add("A-05", "A", "serial_exec 缺 port 不抛 KeyError（#3 边界）", a_serial_port)

    async def a_tcp() -> tuple[Any, object]:
        return await _call(
            server,
            "ljb_call",
            {"action": "tcp_probe", "args": {"host": "127.0.0.1", "port": 443}},
        )

    add("A-06", "A", "tcp_probe 无会话 → E_TASK_NOT_STARTED", a_tcp)

    async def a_exec() -> tuple[Any, object]:
        return await _call(
            server, "ljb_call", {"action": "exec", "args": {"command": "echo hi"}}
        )

    add("A-07", "A", "exec 无会话 → E_TASK_NOT_STARTED", a_exec)

    async def a_http() -> tuple[Any, object]:
        return await _call(
            server,
            "ljb_call",
            {"action": "http_request", "args": {"method": "GET", "url": "http://127.0.0.1:1"}},
        )

    add("A-08", "A", "http_request 无会话 → E_TASK_NOT_STARTED", a_http)

    # -- S：connect/session/disconnect 生命周期（7） -------------------------
    async def s_connect() -> tuple[Any, object]:
        _result, body = await _call(server, "ljb_connect", {"device_id": "local", "password": ""})
        if isinstance(body, dict) and isinstance(body.get("conn_id"), str):
            state["conn_id"] = body["conn_id"]
            return ("PASS", _actual(body))
        return ("FAIL", _actual(body))

    add("S-01", "S", "本机会话建立", s_connect)

    async def s_session_one() -> tuple[Any, object]:
        _result, body = await _call(
            server, "ljb_session", {"conn_id": str(state.get("conn_id", ""))}
        )
        sessions = body.get("sessions") if isinstance(body, dict) else None
        ok = isinstance(sessions, list) and len(sessions) == 1
        return ("PASS" if ok else "FAIL", _actual(body))

    add("S-02", "S", "按 conn_id 查会话返回单条", s_session_one)

    async def s_session_active() -> tuple[Any, object]:
        _result, body = await _call(server, "ljb_session", {})
        ok = isinstance(body, dict) and body.get("active_conn_id") == state.get("conn_id")
        return ("PASS" if ok else "FAIL", _actual(body))

    add("S-03", "S", "session 暴露 active_conn_id", s_session_active)

    async def s_disconnect() -> tuple[Any, object]:
        _result, body = await _call(
            server, "ljb_disconnect", {"conn_id": str(state.get("conn_id", ""))}
        )
        ok = isinstance(body, dict) and body.get("closed") is True
        return ("PASS" if ok else "FAIL", _actual(body))

    add("S-04", "S", "断开本机会话 closed=true", s_disconnect)

    async def s_session_after() -> tuple[Any, object]:
        _result, body = await _call(server, "ljb_session", {})
        ok = isinstance(body, dict) and body.get("sessions") == []
        return ("PASS" if ok else "FAIL", _actual(body))

    add("S-05", "S", "断开后 sessions 为空", s_session_after)

    async def s_disconnect_none() -> tuple[Any, object]:
        _result, body = await _call(server, "ljb_disconnect", {})
        ok = isinstance(body, dict) and body.get("closed") is False
        return ("PASS" if ok else "FAIL", _actual(body))

    add("S-06", "S", "无会话断开幂等 closed=false", s_disconnect_none)

    async def s_disconnect_foreign() -> tuple[Any, object]:
        return await _call(server, "ljb_disconnect", {"conn_id": "conn-unknown"})

    add("S-07", "S", "非本客户端 conn_id → E_SESSION_FOREIGN", s_disconnect_foreign)

    # -- D：ljb_devices 分页/互斥/边界（7） ---------------------------------
    async def d_limit_0() -> tuple[Any, object]:
        return await _call(server, "ljb_devices", {"limit": 0})

    add("D-01", "D", "limit=0 → E_INVALID_PARAMS", d_limit_0)

    async def d_limit_big() -> tuple[Any, object]:
        return await _call(server, "ljb_devices", {"limit": 101})

    add("D-02", "D", "limit=101 → E_INVALID_PARAMS", d_limit_big)

    async def d_query_empty() -> tuple[Any, object]:
        return await _call(server, "ljb_devices", {"query": ""})

    add("D-03", "D", "query 空串 → E_INVALID_PARAMS", d_query_empty)

    async def d_mutex() -> tuple[Any, object]:
        return await _call(
            server, "ljb_devices", {"device_id": "dev-a", "query": "a"}
        )

    add("D-04", "D", "device_id 与 query 互斥", d_mutex)

    async def d_page() -> tuple[Any, object]:
        _result, body = await _call(server, "ljb_devices", {"limit": 1})
        ok = (
            isinstance(body, dict)
            and body.get("total") == 2
            and body.get("truncated") is True
            and isinstance(body.get("devices"), list)
            and len(body["devices"]) == 1
        )
        return ("PASS" if ok else "FAIL", _actual(body))

    add("D-05", "D", "limit=1 时 total=2/truncated=true", d_page)

    async def d_query() -> tuple[Any, object]:
        _result, body = await _call(server, "ljb_devices", {"query": "alpha"})
        devices = body.get("devices") if isinstance(body, dict) else None
        ok = (
            isinstance(devices, list)
            and len(devices) == 1
            and devices[0].get("device_id") == "dev-a"
        )
        return ("PASS" if ok else "FAIL", _actual(body))

    add("D-06", "D", "query 过滤命中 dev-a", d_query)

    async def d_not_found() -> tuple[Any, object]:
        return await _call(server, "ljb_devices", {"device_id": "nope"})

    add("D-07", "D", "单设备不存在 → E_DEVICE_NOT_FOUND", d_not_found)

    # -- X：crip_scan（3） ---------------------------------------------------
    async def x_missing_base() -> tuple[Any, object]:
        return await _call(server, "ljb_call", {"action": "crip_scan", "args": {}})

    add("X-01", "X", "crip_scan 缺 base_url → E_INVALID_PARAMS", x_missing_base)

    async def x_bad_credentials() -> tuple[Any, object]:
        response = httpx.Response(
            400, json={"data": {"errorCode": 210020030, "errorMsg": "1,用户名或密码不正确。"}}
        )
        with _login_mock(response):
            return await _call(
                server,
                "ljb_call",
                {
                    "action": "crip_scan",
                    "args": {
                        "base_url": BASE,
                        "username": "tc-probe-nonexistent",
                        "password": "NotARealPassword123",
                    },
                },
            )

    add("X-02", "X", "crip_scan 错凭据 → E_AUTH_UNAUTHORIZED（判据更新）", x_bad_credentials)

    async def x_chinese() -> tuple[Any, object]:
        _result, body = await _call(server, "ljb_call", {"action": "crip_scan", "args": {}})
        message = {}
        if isinstance(body, dict) and isinstance(body.get("error"), dict):
            message = body["error"].get("message", "")
        text = str(message)
        has_chinese = any("\u4e00" <= char <= "\u9fff" for char in text)
        ok = (
            _code(body) == "E_INVALID_PARAMS"
            and has_chinese
            and "must be a non-empty string" not in text
        )
        return ("PASS" if ok else "FAIL", _actual(body))

    add("X-03", "X", "crip_scan 文案中文（#7）", x_chinese)

    # -- P / 真实账号：环境不具备 -------------------------------------------
    for case_id, name in (
        ("P-01", "正常登录"),
        ("P-02", "带登录态转发"),
        ("P-03", "阈值写入真实生效"),
        ("P-04", "exec 等动作真实执行"),
    ):
        add(case_id, "P", f"{name}（缺设备密码+平台凭据）", lambda: None)
    add("Q-01", "Q", "真实账号试错（默认跳过）", lambda: None)

    # ---------------------------------------------------------------- 执行
    blocked_ids = {"P-01", "P-02", "P-03", "P-04"}
    skip_ids = {"Q-01"}
    checks: dict[str, Callable[[Any, object], tuple[str, str]]] = {}
    for case_id, _name, _args in c_args:
        checks[case_id] = _expect_code("E_INVALID_PARAMS")
    checks.update(
        {
            "L-01": _expect_code("E_INVALID_PARAMS"),
            "L-03": _expect_code("E_INVALID_PARAMS"),
            "L-04": _expect_code("E_INVALID_PARAMS"),
            "C-14": _expect_code("E_AUTH_UNAUTHORIZED"),
            "A-01": _expect_code("E_INVALID_PARAMS"),
            "A-02": _expect_code("E_TTL_EXCEED"),
            "A-03": _expect_code("E_TASK_NOT_STARTED"),
            "A-04": _expect_code("E_INVALID_PARAMS"),
            "A-05": _expect_code("E_INVALID_PARAMS"),
            "A-06": _expect_code("E_TASK_NOT_STARTED"),
            "A-07": _expect_code("E_TASK_NOT_STARTED"),
            "A-08": _expect_code("E_TASK_NOT_STARTED"),
            "S-07": _expect_code("E_SESSION_FOREIGN"),
            "D-01": _expect_code("E_INVALID_PARAMS"),
            "D-02": _expect_code("E_INVALID_PARAMS"),
            "D-03": _expect_code("E_INVALID_PARAMS"),
            "D-04": _expect_code("E_INVALID_PARAMS"),
            "D-07": _expect_code("E_DEVICE_NOT_FOUND"),
            "X-01": _expect_code("E_INVALID_PARAMS"),
            "X-02": _expect_code("E_AUTH_UNAUTHORIZED"),
            "L-02": _expect_unified,
            "L-05": _self_check,
            "L-06": _self_check,
            "C-15": _self_check,
            "C-16": _self_check,
            "S-01": _self_check,
            "S-02": _self_check,
            "S-03": _self_check,
            "S-04": _self_check,
            "S-05": _self_check,
            "S-06": _self_check,
            "D-05": _self_check,
            "D-06": _self_check,
            "X-03": _self_check,
        }
    )

    items: list[dict[str, object]] = []
    for case in cases:
        if case.id in blocked_ids:
            items.append(
                {
                    "id": case.id,
                    "group": case.group,
                    "name": case.name,
                    "status": "BLOCKED",
                    "actual": "缺设备密码 + 平台有效凭据",
                }
            )
            continue
        if case.id in skip_ids:
            items.append(
                {
                    "id": case.id,
                    "group": case.group,
                    "name": case.name,
                    "status": "SKIP",
                    "actual": "真实账号试错需 --login-probe，默认关闭",
                }
            )
            continue
        try:
            result, body = await case.run()
        except Exception as exc:  # 脚本自身失败也必须落成 FAIL，不中断整轮
            items.append(
                {
                    "id": case.id,
                    "group": case.group,
                    "name": case.name,
                    "status": "FAIL",
                    "actual": f"EXC:{type(exc).__name__}:{exc}",
                }
            )
            continue
        checker = checks.get(case.id)
        if checker is None:
            status, actual = "FAIL", "缺少断言"
        else:
            status, actual = checker(result, body)
        items.append(
            {
                "id": case.id,
                "group": case.group,
                "name": case.name,
                "status": status,
                "actual": actual,
            }
        )

    summary = {
        "total": len(items),
        "PASS": sum(1 for item in items if item["status"] == "PASS"),
        "FAIL": sum(1 for item in items if item["status"] == "FAIL"),
        "BLOCKED": sum(1 for item in items if item["status"] == "BLOCKED"),
        "SKIP": sum(1 for item in items if item["status"] == "SKIP"),
    }
    report = {
        "version": coglink.__version__,
        "summary": summary,
        "items": items,
    }
    print(f"client {coglink.__version__}：{json.dumps(summary, ensure_ascii=False)}")
    for item in items:
        if item["status"] == "FAIL":
            print(f"[FAIL] {item['id']} {item['name']} :: {item['actual']}")
    if json_path is not None:
        json_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"已写入 {json_path}")
    return 0 if summary["FAIL"] == 0 else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TC-CRIP-003 客户端检查")
    parser.add_argument("--json", type=Path, default=None, help="结果 JSON 输出路径")
    parser.add_argument("--show-version", action="store_true", help="只打印客户端版本与模块路径")
    args = parser.parse_args(argv)
    if args.show_version:
        print(coglink.__version__, coglink.__file__)
        return 0
    return asyncio.run(run(args.json))


if __name__ == "__main__":
    sys.exit(main())
