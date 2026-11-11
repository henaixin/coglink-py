"""P0-02 契约：17 个工具名、WS 消息类型、HTTP 路由的常量面。

名称全部从 `03` §二~§四、`04` §五/§七、`05` §二/§3.1 原文抄录。
本轮只允许「常量/枚举/模型骨架」，因此这里同时守住「protocol 里不许有 handler」。
"""

from __future__ import annotations

import ast
from pathlib import Path

from coglink.protocol.routes import HTTP_ROUTES, WS_ROUTES, HttpMethod, Route
from coglink.protocol.tools import TOOL_GROUPS, ToolGroup, ToolName
from coglink.protocol.ws import PROTOCOL_VERSION, WsMessageType

# `03` §二 指令组（5）
LJB_TOOLS = {"ljb_call", "ljb_connect", "ljb_disconnect", "ljb_session", "ljb_devices"}

# `03` §三 检索组（7）
KB_TOOLS = {
    "kb_search",
    "kb_outline",
    "kb_read",
    "kb_backlinks",
    "kb_status",
    "kb_extract",
    "kb_reindex",
}

# `03` §四 同步组（5）
SYNC_TOOLS = {
    "sync_status",
    "sync_submit",
    "sync_download",
    "sync_list_submissions",
    "sync_get_submission",
}

ALL_TOOLS = LJB_TOOLS | KB_TOOLS | SYNC_TOOLS

# `05` §二 消息类型；`ping` 与 `pong` 同属一行，故 13 行 / 14 个 type 值。
WS_TYPES = {
    "register",
    "registered",
    "peers",
    "peers_update",
    "ping",
    "pong",
    "connect_request",
    "connect_response",
    "conn_close",
    "task",
    "progress",
    "control",
    "result",
    "error",
}


def test_exactly_17_tools() -> None:
    """MCP-001 的常量面判据：恰好 17 个，名称与 `03` 完全一致。"""
    assert len(ToolName) == 17


def test_tool_names_match_contract() -> None:
    assert {tool.value for tool in ToolName} == ALL_TOOLS


def test_tool_groups_cover_all_tools_once() -> None:
    """三组互不重叠且并集为全体，避免同一个工具出现在两组。"""
    collected: list[str] = []
    for group in ToolGroup:
        collected.extend(tool.value for tool in TOOL_GROUPS[group])
    assert sorted(collected) == sorted(ALL_TOOLS)
    assert len(collected) == len(set(collected))


def test_group_sizes() -> None:
    """5 / 7 / 5，对应 03 的三个小节标题。"""
    assert len(TOOL_GROUPS[ToolGroup.LJB]) == 5
    assert len(TOOL_GROUPS[ToolGroup.KB]) == 7
    assert len(TOOL_GROUPS[ToolGroup.SYNC]) == 5


def test_removed_write_tools_are_absent() -> None:
    """`03` §4.3：审核与发布不进工具面，这三个名字不得存在。"""
    for removed in ("sync_publish", "sync_set_submission_status", "sync_mark_applied"):
        assert removed not in {tool.value for tool in ToolName}


def test_ws_message_types_match_contract() -> None:
    assert {ws_type.value for ws_type in WsMessageType} == WS_TYPES


def test_protocol_version_is_one() -> None:
    """`05` §3.3：center 只接受 `protocol=1`。"""
    assert PROTOCOL_VERSION == 1


def test_ws_routes() -> None:
    """`05` §3.1：两个 WS 端点，角色由凭据决定而不是由路径参数决定。"""
    assert {route.path for route in WS_ROUTES} == {"/ws/v1/client", "/ws/v1/edge"}


def test_route_is_hashable_and_unique() -> None:
    """同一 method+path 不得重复登记。"""
    assert len(set(HTTP_ROUTES)) == len(HTTP_ROUTES)
    assert all(isinstance(route, Route) for route in HTTP_ROUTES)


def test_enroll_route_present() -> None:
    """`05` §3.1.1：内置令牌只认这一个端点。"""
    assert Route(HttpMethod.POST, "/api/v1/edge/enroll") in HTTP_ROUTES


def test_local_client_kb_routes_present() -> None:
    """`04` §五 的 7 条同步 API 必须都在常量表里。"""
    expected = {
        ("GET", "/api/v1/kb/releases/current"),
        ("GET", "/api/v1/kb/releases/{version}/manifest"),
        ("GET", "/api/v1/kb/releases/{version}/bundle"),
        ("POST", "/api/v1/kb/submissions"),
        ("GET", "/api/v1/kb/submissions/{id}"),
        ("GET", "/api/v1/kb/nodes/{node_id}/status"),
        ("POST", "/api/v1/kb/nodes/{node_id}/applied"),
    }
    actual = {(route.method.value, route.path) for route in HTTP_ROUTES}
    assert expected <= actual


def test_admin_identity_routes_present() -> None:
    """`04` §7.5：本轮只允许这三个设备身份写端点。"""
    expected = {
        ("POST", "/api/v1/admin/edge/devices/{device_id}/reset"),
        ("POST", "/api/v1/admin/edge/devices/{device_id}/restore"),
        ("POST", "/api/v1/admin/edge/devices/purge"),
    }
    actual = {(route.method.value, route.path) for route in HTTP_ROUTES}
    assert expected <= actual


def test_auth_routes_present() -> None:
    """`04` §7.1 的签发链路属 R4，但路径常量本轮就要在表里（常量不是实现）。"""
    expected = {
        ("POST", "/api/v1/admin/session"),
        ("DELETE", "/api/v1/admin/session"),
        ("GET", "/api/v1/admin/me"),
    }
    actual = {(route.method.value, route.path) for route in HTTP_ROUTES}
    assert expected <= actual


def test_all_routes_use_v1_prefix() -> None:
    """`04` §七：所有 HTTP 接口统一前缀，知识库读接口在 `/api/v1/kb`。"""
    for route in HTTP_ROUTES:
        assert route.path.startswith(("/api/v1/", "/ws/v1/"))


def test_no_handler_in_protocol_package() -> None:
    """`specs/R1-P0P1.md` §3：本轮 protocol 只许有常量/枚举/模型，不许有 handler 或注册表。"""
    protocol_dir = Path(__file__).resolve().parents[2] / "src" / "coglink" / "protocol"
    offenders: list[str] = []
    for path in sorted(protocol_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            is_function = isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef)
            if is_function and node.name.startswith(("handle_", "on_", "dispatch_")):
                offenders.append(f"{path.name}:{node.name}")
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] in {"fastapi", "starlette", "uvicorn"}:
                        offenders.append(f"{path.name}: import {alias.name}")
    assert offenders == [], f"protocol 内出现处理逻辑：{offenders}"
