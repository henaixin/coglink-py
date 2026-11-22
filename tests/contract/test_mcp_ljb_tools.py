"""P2-07：MCP 工具面契约（`specs/R2-P2.md` §2 的 MCP-LJB-* 五行）。

判据来源：`10` §3.2 对应的「组」单元格（该节无编号、无「预期」列，见注 3），
以及 `11` §7.1 / §7.2 的入参与返回形状。

**本轮不判的分句**（注 4 / 注 9，逐条登记在 §4.1，判据原文未删）：
- `MCP-LJB-CONNECT` 的 `env.shell` / `env.encoding`：`05` §二 无承载帧，加帧＝新增
  WS 消息类型（§3 禁止）。测试断言「**不返回** `env`」，把「缺字段」钉成明确行为，
  而不是让实现随手塞一个猜出来的 `env`。
- `MCP-LJB-CALL` 的 `exec` / `ssh_exec` / `http_request` 三种 action：P2 时未实现，
  R7 / P7-01、P7-02 已补齐（本文件只判 action 枚举与本地校验，执行语义在 edge 单测）。
- `MCP-LJB-DEVICES` 的「`query` 命中备注」：`principal` 无备注列（§5 第 2 条）。

每个工具都覆盖 `10` §3.2 的通用五项：正常、缺参、非法枚举、资源不存在、权限不足（如适用）。
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path

import pytest

from coglink.client.kb_tools import KbTools
from coglink.client.mcp_server import (
    CALL_ACTIONS,
    DEFAULT_DEVICE_LIMIT,
    MAX_DEVICE_LIMIT,
    DeviceSnapshot,
    LjbTools,
)
from coglink.client.sessions import (
    SNAPSHOT_STALE_AFTER,
    Credential,
    CredentialSource,
    SessionError,
    SessionState,
    SessionTable,
)
from coglink.common.time import utc_now
from coglink.protocol.errors import RETRYABLE, ErrorCode
from coglink.protocol.tools import TOOL_GROUPS, ToolGroup

# --------------------------------------------------------------------- 夹具


def _device(
    device_id: str,
    *,
    name: str | None = None,
    online: bool = True,
    os_name: str = "linux",
) -> dict[str, object]:
    return {
        "device_id": device_id,
        "name": name if name is not None else device_id,
        "online": online,
        "os": os_name,
        "arch": "x86_64",
        "agent_version": "1.0.0",
        "capabilities": ["tcp_probe", "result_cache"],
        "last_seen": "2026-11-10T12:02:00.000Z",
        "registered_at": "2026-10-01T08:00:00.000Z",
    }


def _tools(
    devices: list[dict[str, object]] | None = None,
    *,
    fetched_at: object = "now",
    credential: Credential | None = None,
    center_answers: dict[str, dict[str, object]] | None = None,
    connect_executor: object = None,
) -> LjbTools:
    """造一套工具。默认快照是「刚收到」的，避免每条用例都要处理 `stale`。

    **连接出口默认是真的在跑**：`ljb_connect` 现在必须发 `connect_request` 并等
    `connect_response`（D-3），所以夹具默认实现一个按 `05` §4.1 语义应答的 center。
    `center_answers` 用来给特定 `device_id` 安排拒绝（例如离线、不存在），
    值是 {"error": …} 形状的应答体。想测「没有连接通道」时显式传 `connect_executor=None`。
    """
    snapshot = DeviceSnapshot()
    moment = utc_now() if fetched_at == "now" else fetched_at
    snapshot.replace(devices or [], now=moment)
    if connect_executor is not None:
        return LjbTools(snapshot=snapshot, credential=credential, connect_executor=connect_executor)
    answers = center_answers or {}

    async def fake_center(
        conn_id: str, device_id: str, password: str, purpose: str
    ) -> dict[str, object]:
        del password, purpose
        scripted = answers.get(device_id)
        if scripted is not None:
            return scripted
        return {"conn_id": conn_id, "ok": True}

    return LjbTools(snapshot=snapshot, credential=credential, connect_executor=fake_center)


@pytest.fixture
def two_devices() -> list[dict[str, object]]:
    return [_device("dev-a", name="edge-01"), _device("dev-b", name="edge-02")]


@pytest.fixture
def kb_tools(tmp_path: Path) -> KbTools:
    """R3 起 `build_server` 同时挂 `kb_*`；本文件的 LJB 用例只需要一个空壳。"""
    return KbTools(workspace=tmp_path / "workspace", state_dir=tmp_path / "state")


# --------------------------------------------------------------------- 工具面规模


async def test_exactly_the_seventeen_tools_are_registered(
    two_devices: list[dict[str, object]], kb_tools: KbTools, sync_tools: object
) -> None:
    """P3-12 工具面 = 5 个 `ljb_*` + 7 个 `kb_*` + 5 个 `sync_*`。"""
    from coglink.client.mcp_server import build_server

    server = build_server(_tools(two_devices), kb_tools, sync_tools)  # type: ignore[arg-type]
    listed = await server.list_tools()

    names = sorted(tool.name for tool in listed)
    expected = sorted(
        member.value
        for group in (ToolGroup.LJB, ToolGroup.KB, ToolGroup.SYNC)
        for member in TOOL_GROUPS[group]
    )
    assert names == expected, "工具面必须是指令组 5 + 检索组 7 + 同步组 5"
    assert len(names) == 17


async def test_no_removed_write_tool_leaks_in(kb_tools: KbTools, sync_tools: object) -> None:
    """SUB-008：三个已删除的写工具不得以任何形式出现。"""
    from coglink.client.mcp_server import build_server

    listed = await build_server(_tools(), kb_tools, sync_tools).list_tools()  # type: ignore[arg-type]
    names = {tool.name for tool in listed}

    forbidden = {"sync_publish", "sync_set_submission_status", "sync_mark_applied"}
    assert not (names & forbidden), f"不得出现：{sorted(names & forbidden)}"


# --------------------------------------------------------------------- ljb_connect


async def test_ljb_connect_creates_a_ready_session(two_devices: list[dict[str, object]]) -> None:
    """正常：建会话，返回 `conn_id` / `device_id` / `credential`，状态变 `ready`。"""
    tools = _tools(two_devices)

    result = await tools.ljb_connect("dev-a", "s3cret", purpose="排查")

    assert "error" not in result, f"不该失败：{result}"
    assert result["device_id"] == "dev-a"
    assert result["purpose"] == "排查"
    conn_id = result["conn_id"]
    assert isinstance(conn_id, str) and conn_id
    assert tools.sessions.get(conn_id).state is SessionState.READY  # type: ignore[union-attr]
    assert tools.sessions.active_conn_id == conn_id


async def test_ljb_connect_does_not_return_env(two_devices: list[dict[str, object]]) -> None:
    """`env` 本轮**不返回**（注 9 第 1 条）。缺字段是明确行为，不许猜一个出来。"""
    tools = _tools(two_devices)

    result = await tools.ljb_connect("dev-a", "s3cret")

    assert "env" not in result, "`05` §二 无承载帧，不得凭空造 env"


async def test_ljb_connect_never_echoes_the_password(
    two_devices: list[dict[str, object]],
) -> None:
    """密码绝不回显、绝不进会话对象。"""
    tools = _tools(two_devices)
    secret = "pa55w0rd-should-never-appear"

    result = await tools.ljb_connect("dev-a", secret)

    serialised = repr(result) + repr(tools.sessions.all())
    assert secret not in serialised, "密码不得出现在返回或会话对象里"


async def test_ljb_connect_reports_persistent_false_with_warning(
    two_devices: list[dict[str, object]],
) -> None:
    """无安全存储：`persistent=false` 且**必须**带 warning（`11` §7.2 末段）。"""
    tools = _tools(two_devices)

    result = await tools.ljb_connect("dev-a", "s3cret")

    credential = result["credential"]
    assert credential == {"source": "memory", "persistent": False}  # type: ignore[index]
    warnings = result["warnings"]
    assert isinstance(warnings, list) and warnings, "persistent=false 时必须带 warning"
    assert any("重启" in item for item in warnings)


async def test_ljb_connect_with_persistent_credential_has_no_warning(
    two_devices: list[dict[str, object]],
) -> None:
    """有安全存储时不该凭空给 warning——warning 是有信息量的，不能恒有。"""
    tools = _tools(
        two_devices,
        credential=Credential(source=CredentialSource.KEYRING, persistent=True),
    )

    result = await tools.ljb_connect("dev-a", "s3cret")

    assert result["warnings"] == []


async def test_ljb_connect_unknown_device(two_devices: list[dict[str, object]]) -> None:
    """资源不存在：`E_DEVICE_NOT_FOUND`，可重试（码表如此）。

    **判定权在 center**（D-3 裁定）：本地快照里没有这台设备也不再自己拒绝——
    快照是陈旧副本，用它做否定判断会误杀刚上线的设备。这里让假 center 回该码。
    """
    tools = _tools(
        two_devices,
        center_answers={
            "dev-missing": {
                "error": {
                    "code": ErrorCode.E_DEVICE_NOT_FOUND.value,
                    "message": "设备不存在或未登记",
                    "retryable": RETRYABLE[ErrorCode.E_DEVICE_NOT_FOUND],
                    "source": "center",
                    "request_id": "req-01JABCDEFGHJKMNPQRSTVWXYZ0",
                }
            }
        },
    )

    result = await tools.ljb_connect("dev-missing", "s3cret")

    error = result["error"]
    assert error["code"] == ErrorCode.E_DEVICE_NOT_FOUND.value  # type: ignore[index]
    assert error["retryable"] is RETRYABLE[ErrorCode.E_DEVICE_NOT_FOUND]  # type: ignore[index]


async def test_ljb_connect_offline_device(two_devices: list[dict[str, object]]) -> None:
    """设备离线：`E_DEVICE_OFFLINE`，可重试（设备可能正在重连）。

    快照里这台是 `online=false`，但**不由快照定罪**：中间变元来自 center 的应答。
    """
    devices = [*two_devices, _device("dev-off", online=False)]
    tools = _tools(
        devices,
        center_answers={
            "dev-off": {
                "error": {
                    "code": ErrorCode.E_DEVICE_OFFLINE.value,
                    "message": "设备当前不在线",
                    "retryable": True,
                    "source": "center",
                    "request_id": "req-01JABCDEFGHJKMNPQRSTVWXYZ1",
                }
            }
        },
    )

    result = await tools.ljb_connect("dev-off", "s3cret")

    error = result["error"]
    assert error["code"] == ErrorCode.E_DEVICE_OFFLINE.value  # type: ignore[index]
    assert error["retryable"] is True  # type: ignore[index]


async def test_ljb_connect_uses_center_verdict_not_the_stale_snapshot(
    two_devices: list[dict[str, object]],
) -> None:
    """快照说离线、center 说能连：**以 center 为准**，本地必须建会话成功。

    这正是 D-3 裁定要防的误杀：快照 5 分钟前抓的，设备刚上线。
    """
    devices = [*two_devices, _device("dev-revived", online=False)]
    tools = _tools(devices)

    result = await tools.ljb_connect("dev-revived", "s3cret")

    assert "error" not in result, f"快照不该否掉 center 认可的连接：{result}"
    assert result["device_id"] == "dev-revived"


@pytest.mark.parametrize(
    ("device_id", "password"),
    [("", "s3cret"), ("dev-a", ""), ("dev-a", " "), ("   ", "s3cret")],
)
async def test_ljb_connect_rejects_blank_args(
    two_devices: list[dict[str, object]], device_id: str, password: str
) -> None:
    """缺参：`device_id` / `password` 为空都判参数非法。

    注意 `" "` 对 password 是**合法**的（密码可以有空格）——这条 parametrize 里
    `("dev-a", " ")` 因此不该失败。为免误伤，单独断言它成功。
    """
    tools = _tools(two_devices)

    result = await tools.ljb_connect(device_id, password)

    if password == " " and device_id == "dev-a":
        assert "error" not in result, "空格密码是合法密码"
    else:
        assert result["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value  # type: ignore[index]


async def test_ljb_connect_twice_gives_two_sessions(
    two_devices: list[dict[str, object]],
) -> None:
    """重复连接：**不是错误**，是「两会话并存」（`ljb_session` 复数语义的前提）。"""
    tools = _tools(two_devices)

    first = await tools.ljb_connect("dev-a", "s3cret")
    second = await tools.ljb_connect("dev-b", "s3cret")

    assert first["conn_id"] != second["conn_id"]
    assert len(tools.sessions.all()) == 2
    assert tools.sessions.active_conn_id == second["conn_id"], "最近一次连接成为活跃会话"


# --------------------------------------------------------------------- ljb_disconnect


async def test_ljb_disconnect_active_session(two_devices: list[dict[str, object]]) -> None:
    """当前会话：不传 `conn_id` 关活跃会话，返回 `{conn_id, closed: true}`。"""
    tools = _tools(two_devices)
    opened = await tools.ljb_connect("dev-a", "s3cret")

    result = await tools.ljb_disconnect()

    assert result == {"conn_id": opened["conn_id"], "closed": True}
    assert tools.sessions.all() == []
    assert tools.sessions.active_conn_id is None, "关掉活跃会话后不能留悬空指针"


async def test_ljb_disconnect_named_session(two_devices: list[dict[str, object]]) -> None:
    """指定会话：只关那一台，另一台与活跃指针不受影响。"""
    tools = _tools(two_devices)
    first = await tools.ljb_connect("dev-a", "s3cret")
    second = await tools.ljb_connect("dev-b", "s3cret")

    result = await tools.ljb_disconnect(str(first["conn_id"]))

    assert result["conn_id"] == first["conn_id"]
    remaining = tools.sessions.all()
    assert [item.conn_id for item in remaining] == [second["conn_id"]]
    assert tools.sessions.active_conn_id == second["conn_id"]


async def test_ljb_disconnect_without_any_session() -> None:
    """无会话：**幂等成功**，`{"conn_id": null, "closed": false}`，不是错误。

    R2 审核裁定：`11` §7.2 的 `closed` 布尔本身就把「到底关掉了一条没有」编码进去了，
    本来就没会话可断 = 已经断干净了。`conn_id` 用 JSON `null`，不编假 ID 补位。
    """
    tools = _tools()

    result = await tools.ljb_disconnect()

    assert result == {"conn_id": None, "closed": False}
    assert "error" not in result, "幂等成功不能夹带错误对象"


async def test_ljb_disconnect_twice_second_call_is_idempotent(
    two_devices: list[dict[str, object]],
) -> None:
    """连→断→再断：第二次成功且 `closed=false`，不报「还没连」，也不复读上一条 `conn_id`。"""
    tools = _tools(two_devices)
    opened = await tools.ljb_connect("dev-a", "s3cret")

    first = await tools.ljb_disconnect()
    second = await tools.ljb_disconnect()

    assert first == {"conn_id": opened["conn_id"], "closed": True}
    assert second == {"conn_id": None, "closed": False}
    assert "error" not in second
    assert tools.sessions.all() == []


async def test_ljb_disconnect_without_session_still_rejects_a_named_conn_id() -> None:
    """幂等只覆盖「手上没有会话」；点名了一个不存在的 `conn_id` 仍然拒。

    两者语义不同：前者是「无事可做」，后者是「这条会话不是你的」——
    静默成功会把传错 conn_id 掩盖掉。
    """
    tools = _tools()

    result = await tools.ljb_disconnect("conn-not-mine")

    assert result["error"]["code"] == ErrorCode.E_SESSION_FOREIGN.value  # type: ignore[index]


async def test_ljb_disconnect_foreign_conn_id(two_devices: list[dict[str, object]]) -> None:
    """权限/归属：不属于当前客户端的 `conn_id` → `E_SESSION_FOREIGN`（§5 第 9 条）。"""
    tools = _tools(two_devices)
    await tools.ljb_connect("dev-a", "s3cret")

    result = await tools.ljb_disconnect("conn-not-mine")

    assert result["error"]["code"] == ErrorCode.E_SESSION_FOREIGN.value  # type: ignore[index]


async def test_ljb_disconnect_on_a_lost_session(two_devices: list[dict[str, object]]) -> None:
    """对已 `lost` 的会话断开**不是错误**：会话仍属于我们，关掉它就是清理残局。"""
    tools = _tools(two_devices)
    opened = await tools.ljb_connect("dev-a", "s3cret")
    conn_id = str(opened["conn_id"])
    tools.sessions.mark_lost(conn_id)

    result = await tools.ljb_disconnect(conn_id)

    assert result == {"conn_id": conn_id, "closed": True}


# --------------------------------------------------------------------- ljb_session


async def test_ljb_session_without_sessions_is_an_empty_array() -> None:
    """无会话：返回**空数组**（复数语义），不是 null。"""
    tools = _tools()

    result = await tools.ljb_session()

    assert result["sessions"] == []
    assert result["active_conn_id"] is None


async def test_ljb_session_single(two_devices: list[dict[str, object]]) -> None:
    """单会话：形状仍是 `sessions` 数组，Agent 只需一套解析逻辑。"""
    tools = _tools(two_devices)
    opened = await tools.ljb_connect("dev-a", "s3cret", purpose="排查")

    result = await tools.ljb_session()

    sessions = result["sessions"]
    assert isinstance(sessions, list) and len(sessions) == 1
    only = sessions[0]  # type: ignore[index]
    assert only["conn_id"] == opened["conn_id"]
    assert only["state"] == SessionState.READY.value
    assert only["device_name"] == "edge-01"
    assert set(only) == {
        "conn_id",
        "device_id",
        "device_name",
        "purpose",
        "state",
        "connected_at",
        "last_activity_at",
    }


async def test_ljb_session_two_sessions_coexist(two_devices: list[dict[str, object]]) -> None:
    """**两会话并存**（`10` §3.2 的分句）：两条都返回，`active_conn_id` 指向最近那条。"""
    tools = _tools(two_devices)
    first = await tools.ljb_connect("dev-a", "s3cret")
    second = await tools.ljb_connect("dev-b", "s3cret")

    result = await tools.ljb_session()

    sessions = result["sessions"]
    assert isinstance(sessions, list) and len(sessions) == 2
    assert {item["conn_id"] for item in sessions} == {first["conn_id"], second["conn_id"]}  # type: ignore[index]
    assert result["active_conn_id"] == second["conn_id"]


async def test_ljb_session_by_conn_id(two_devices: list[dict[str, object]]) -> None:
    """传 `conn_id` 只返回那一条。"""
    tools = _tools(two_devices)
    first = await tools.ljb_connect("dev-a", "s3cret")
    await tools.ljb_connect("dev-b", "s3cret")

    result = await tools.ljb_session(str(first["conn_id"]))

    sessions = result["sessions"]
    assert isinstance(sessions, list) and len(sessions) == 1
    assert sessions[0]["conn_id"] == first["conn_id"]  # type: ignore[index]


async def test_ljb_session_lost_hints_reconnect(two_devices: list[dict[str, object]]) -> None:
    """`state=lost` 时**提示重连**（`10` §3.2 的分句）。"""
    tools = _tools(two_devices)
    opened = await tools.ljb_connect("dev-a", "s3cret")
    tools.sessions.mark_lost(str(opened["conn_id"]))

    result = await tools.ljb_session()

    session = result["sessions"][0]  # type: ignore[index]
    assert session["state"] == SessionState.LOST.value
    warnings = result["warnings"]
    assert isinstance(warnings, list)
    assert any("重新 ljb_connect" in item or "断开" in item for item in warnings)


async def test_ljb_session_never_leaks_credentials(
    two_devices: list[dict[str, object]],
) -> None:
    """返回中不含密码 / token / 凭据路径（`11` §7.2 末段）。"""
    tools = _tools(two_devices)
    await tools.ljb_connect("dev-a", "top-secret-value")

    result = await tools.ljb_session()
    text = repr(result)

    assert "top-secret-value" not in text
    for forbidden in ("password", "token", "secret", "keyring_path", "credential_ref"):
        assert forbidden not in text, f"返回里出现了 {forbidden}"


async def test_ljb_session_unknown_conn_id(two_devices: list[dict[str, object]]) -> None:
    """不存在的 `conn_id` → `E_SESSION_FOREIGN`。"""
    tools = _tools(two_devices)

    result = await tools.ljb_session("conn-nope")

    assert result["error"]["code"] == ErrorCode.E_SESSION_FOREIGN.value  # type: ignore[index]


async def test_ljb_session_does_not_change_state(two_devices: list[dict[str, object]]) -> None:
    """只读查询：调用前后会话表完全一致（不联网、不改状态）。"""
    tools = _tools(two_devices)
    await tools.ljb_connect("dev-a", "s3cret")
    before = [(item.conn_id, item.state, item.last_activity_at) for item in tools.sessions.all()]

    await tools.ljb_session()

    after = [(item.conn_id, item.state, item.last_activity_at) for item in tools.sessions.all()]
    assert before == after


# --------------------------------------------------------------------- ljb_devices


async def test_ljb_devices_empty_list() -> None:
    """空列表：`devices=[]`、`total=0`、`truncated=false`。"""
    tools = _tools([])

    result = await tools.ljb_devices()

    assert result["devices"] == []
    assert result["total"] == 0
    assert result["truncated"] is False


async def test_ljb_devices_pagination_marks_truncated() -> None:
    """多设备分页：`limit` 生效，超出时 `truncated=true`，`total` 是过滤后的总数。"""
    devices = [_device(f"dev-{index:02d}") for index in range(30)]
    tools = _tools(devices)

    result = await tools.ljb_devices(limit=5)

    listed = result["devices"]
    assert isinstance(listed, list) and len(listed) == 5
    assert result["total"] == 30
    assert result["truncated"] is True


async def test_ljb_devices_default_limit_is_twenty() -> None:
    """`limit` 默认 20（`03` §2.3）。"""
    devices = [_device(f"dev-{index:02d}") for index in range(25)]
    tools = _tools(devices)

    result = await tools.ljb_devices()

    listed = result["devices"]
    assert isinstance(listed, list) and len(listed) == DEFAULT_DEVICE_LIMIT
    assert result["truncated"] is True


async def test_ljb_devices_query_hits_name() -> None:
    """`query` 命中 `name`（不区分大小写）。"""
    devices = [_device("dev-a", name="盘古-板卡"), _device("dev-b", name="edge-02")]
    tools = _tools(devices)

    result = await tools.ljb_devices(query="盘古")

    listed = result["devices"]
    assert isinstance(listed, list) and len(listed) == 1
    assert listed[0]["device_id"] == "dev-a"  # type: ignore[index]
    assert result["total"] == 1


async def test_ljb_devices_query_hits_device_id() -> None:
    """`query` 也命中 `device_id`。"""
    devices = [_device("prod-edge-01"), _device("dev-b", name="edge-02")]
    tools = _tools(devices)

    result = await tools.ljb_devices(query="PROD")

    listed = result["devices"]
    assert isinstance(listed, list) and len(listed) == 1
    assert listed[0]["device_id"] == "prod-edge-01"  # type: ignore[index]


async def test_ljb_devices_query_and_device_id_are_mutually_exclusive(
    two_devices: list[dict[str, object]],
) -> None:
    """`device_id` 与 `query` 互斥（`11` §7.1）→ `E_INVALID_PARAMS`。"""
    tools = _tools(two_devices)

    result = await tools.ljb_devices(device_id="dev-a", query="edge")

    assert result["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value  # type: ignore[index]


async def test_ljb_devices_hides_offline_by_default(two_devices: list[dict[str, object]]) -> None:
    """默认不返回离线设备；`include_offline=true` 才带上。"""
    devices = [*two_devices, _device("dev-off", name="edge-03", online=False)]
    tools = _tools(devices)

    default_result = await tools.ljb_devices()
    all_result = await tools.ljb_devices(include_offline=True)

    assert default_result["total"] == 2
    assert all_result["total"] == 3


async def test_ljb_devices_single_online(two_devices: list[dict[str, object]]) -> None:
    """单台在线：只答「在不在、是什么」。"""
    tools = _tools(two_devices)

    result = await tools.ljb_devices(device_id="dev-a")

    assert result["online"] is True
    assert result["device_id"] == "dev-a"
    assert result["name"] == "edge-01"


async def test_ljb_devices_single_offline(two_devices: list[dict[str, object]]) -> None:
    """单台离线：**不是错误**，`online=false` 就是答案。"""
    devices = [*two_devices, _device("dev-off", online=False)]
    tools = _tools(devices)

    result = await tools.ljb_devices(device_id="dev-off")

    assert "error" not in result
    assert result["online"] is False


async def test_ljb_devices_single_omits_execution_environment(
    two_devices: list[dict[str, object]],
) -> None:
    """单台**不含** `shell` / `encoding` / `disk_free`（`03` §2.3 的刻意设计）。

    也不含 `os_version`：内核版本随时变，快照值会被误当成实时值。
    """
    tools = _tools(two_devices)

    result = await tools.ljb_devices(device_id="dev-a")

    for forbidden in ("shell", "encoding", "disk_free", "os_version"):
        assert forbidden not in result, f"单台查询不得返回 {forbidden}"


async def test_ljb_devices_single_missing(two_devices: list[dict[str, object]]) -> None:
    """资源不存在：`E_DEVICE_NOT_FOUND`。"""
    tools = _tools(two_devices)

    result = await tools.ljb_devices(device_id="dev-nope")

    assert result["error"]["code"] == ErrorCode.E_DEVICE_NOT_FOUND.value  # type: ignore[index]


async def test_ljb_devices_fresh_snapshot_is_not_stale(
    two_devices: list[dict[str, object]],
) -> None:
    """刚收到的快照 `stale=false`。"""
    tools = _tools(two_devices)

    result = await tools.ljb_devices()

    assert result["stale"] is False
    assert isinstance(result["fetched_at"], str)


async def test_ljb_devices_snapshot_older_than_five_minutes_is_stale(
    two_devices: list[dict[str, object]],
) -> None:
    """快照超 5 分钟标 `stale=true`（从**收到时刻**起算，注 9 第 3 条）。"""
    old = utc_now() - SNAPSHOT_STALE_AFTER - timedelta(seconds=1)
    tools = _tools(two_devices, fetched_at=old)

    result = await tools.ljb_devices()

    assert result["stale"] is True


async def test_ljb_devices_without_any_snapshot_is_stale() -> None:
    """从未收到过快照：`fetched_at=null` 且 `stale=true`——不假装有数据。"""
    tools = LjbTools(snapshot=DeviceSnapshot())

    result = await tools.ljb_devices()

    assert result["fetched_at"] is None
    assert result["stale"] is True


@pytest.mark.parametrize("limit", [0, -1, MAX_DEVICE_LIMIT + 1])
async def test_ljb_devices_rejects_bad_limit(
    two_devices: list[dict[str, object]], limit: int
) -> None:
    """非法枚举/边界：`limit` 超范围 → `E_INVALID_PARAMS`。"""
    tools = _tools(two_devices)

    result = await tools.ljb_devices(limit=limit)

    assert result["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value  # type: ignore[index]


async def test_ljb_devices_rejects_empty_query(two_devices: list[dict[str, object]]) -> None:
    """`query` 长度必须 1..100（`11` §7.1）。"""
    tools = _tools(two_devices)

    result = await tools.ljb_devices(query="")

    assert result["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value  # type: ignore[index]


# --------------------------------------------------------------------- ljb_call


async def test_ljb_call_without_a_session(two_devices: list[dict[str, object]]) -> None:
    """无会话：`E_TASK_NOT_STARTED`（还没连）。"""
    tools = _tools(
        two_devices,
    )
    tools.with_executor(_fake_executor({}))

    result = await tools.ljb_call("tcp_probe", {"host": "10.0.0.1", "port": 443})

    assert result["error"]["code"] == ErrorCode.E_TASK_NOT_STARTED.value  # type: ignore[index]


async def test_ljb_call_unknown_action(two_devices: list[dict[str, object]]) -> None:
    """未知 action：`E_INVALID_PARAMS`，且**不发给 edge**。"""
    tools = _tools(two_devices)
    await tools.ljb_connect("dev-a", "s3cret")
    calls: list[str] = []
    tools.with_executor(_fake_executor({}, seen=calls))

    result = await tools.ljb_call("rm_rf", {})

    assert result["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value  # type: ignore[index]
    assert calls == [], "未知 action 不该下发"


async def test_ljb_call_tcp_probe_succeeds(two_devices: list[dict[str, object]]) -> None:
    """正常一次：`tcp_probe` 走通，返回 `task_id` / `outcome` / `data`。"""
    tools = _tools(two_devices)
    await tools.ljb_connect("dev-a", "s3cret")
    tools.with_executor(
        _fake_executor(
            {
                "task_id": "task-1",
                "outcome": "succeeded",
                "data": {"connected": True, "latency_ms": 3},
            }
        )
    )

    result = await tools.ljb_call("tcp_probe", {"host": "10.0.0.1", "port": 443})

    assert result["outcome"] == "succeeded"
    assert result["task_id"] == "task-1"


async def test_ljb_call_refreshes_last_activity(two_devices: list[dict[str, object]]) -> None:
    """成功下发后 `last_activity_at` 前进，并把活跃指针指向该会话（`03` §2.3 定义）。"""
    tools = _tools(two_devices)
    opened = await tools.ljb_connect("dev-a", "s3cret")
    conn_id = str(opened["conn_id"])
    before = tools.sessions.get(conn_id).last_activity_at  # type: ignore[union-attr]
    tools.with_executor(_fake_executor({"task_id": "t", "outcome": "succeeded", "data": {}}))

    await tools.ljb_call("tcp_probe", {})

    after = tools.sessions.get(conn_id).last_activity_at  # type: ignore[union-attr]
    assert after >= before
    assert tools.sessions.active_conn_id == conn_id


async def test_ljb_call_on_a_lost_session_reports_the_original_session(
    two_devices: list[dict[str, object]],
) -> None:
    """**禁止静默切换**（`03` §2.3）：会话 `lost` 时不得换设备重试，用原会话报错。

    这是全文件最危险的一处：偷偷切到另一台会让命令打到错的机器上。
    """
    tools = _tools(two_devices)
    first = await tools.ljb_connect("dev-a", "s3cret")
    await tools.ljb_connect("dev-b", "s3cret")
    # 让 dev-a 成为活跃会话后再断开它。
    tools.sessions.touch(str(first["conn_id"]))
    tools.sessions.mark_lost(str(first["conn_id"]))
    calls: list[str] = []
    tools.with_executor(_fake_executor({"task_id": "t", "outcome": "succeeded"}, seen=calls))

    result = await tools.ljb_call("tcp_probe", {})

    assert result["error"]["code"] == ErrorCode.E_SESSION_PEER_GONE.value  # type: ignore[index]
    assert calls == [], "不得在 lost 会话上静默改打另一台设备"
    assert tools.sessions.active_conn_id == first["conn_id"], "活跃指针不得被挪走"


async def test_ljb_call_without_executor_fails_loudly(
    two_devices: list[dict[str, object]],
) -> None:
    """未接传输层：明确 `E_INTERNAL`，**不返回假的 `succeeded`**（TASK-017）。"""
    tools = _tools(two_devices)
    await tools.ljb_connect("dev-a", "s3cret")

    result = await tools.ljb_call("tcp_probe", {})

    assert result["error"]["code"] == ErrorCode.E_INTERNAL.value  # type: ignore[index]
    assert "outcome" not in result, "不能伪造 outcome"


async def test_ljb_call_propagates_executor_error_body(
    two_devices: list[dict[str, object]],
) -> None:
    """执行器返回的错误体原样上抛（传输层已经组好统一错误对象）。"""
    tools = _tools(two_devices)
    await tools.ljb_connect("dev-a", "s3cret")
    error_body = {"error": {"code": ErrorCode.E_TASK_UNKNOWN.value, "retryable": False}}
    tools.with_executor(_fake_executor(error_body))

    result = await tools.ljb_call("tcp_probe", {})

    assert result == error_body


async def test_ljb_call_rejects_non_object_args(two_devices: list[dict[str, object]]) -> None:
    """`args` 必须是对象。"""
    tools = _tools(two_devices)
    await tools.ljb_connect("dev-a", "s3cret")

    result = await tools.ljb_call("tcp_probe", ["not", "an", "object"])

    assert result["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value  # type: ignore[index]


def test_call_actions_match_the_frozen_contract() -> None:
    """`ljb_call` 的 action 枚举来自 `03` §二 / `11` §8，七项不多不少。"""
    assert CALL_ACTIONS == (
        "tcp_probe",
        "http_request",
        "exec",
        "ssh_exec",
        "crip_call",
        "crip_scan",
        "serial_exec",
    )


def test_call_actions() -> None:
    """P10-019：`ljb_call` 的 action 枚举与 center 已实现动作集合完全一致。"""
    from coglink.center.forward.tasks import SUPPORTED_ACTIONS

    assert CALL_ACTIONS == (
        "tcp_probe",
        "http_request",
        "exec",
        "ssh_exec",
        "crip_call",
        "crip_scan",
        "serial_exec",
    )
    assert set(CALL_ACTIONS) == set(SUPPORTED_ACTIONS)


# --------------------------------------------------------------------- 会话表单元


def test_session_table_rejects_duplicate_conn_id() -> None:
    """重复 `conn_id` 直接拒，不静默覆盖。"""
    table = SessionTable()
    table.open(conn_id="c1", device_id="d1", device_name="n1")

    with pytest.raises(SessionError):
        table.open(conn_id="c1", device_id="d2", device_name="n2")


def test_session_table_blocks_illegal_transitions() -> None:
    """`connecting` 不能直接 `degraded`；`lost` 只能回 `ready`。"""
    table = SessionTable()
    table.open(conn_id="c1", device_id="d1", device_name="n1")

    with pytest.raises(SessionError):
        table.mark_degraded("c1")

    table.mark_lost("c1")
    with pytest.raises(SessionError):
        table.mark_degraded("c1")


def test_session_table_keeps_active_pointer_on_lost() -> None:
    """`mark_lost` **不动** `active_conn_id`——指针跟着用户的选择，不跟着"谁还活着"。"""
    table = SessionTable()
    table.open(conn_id="c1", device_id="d1", device_name="n1")
    table.open(conn_id="c2", device_id="d2", device_name="n2")

    table.mark_lost("c1")

    assert table.active_conn_id == "c2"


@pytest.mark.asyncio
async def test_tools_are_usable_from_async_context() -> None:
    """工具方法都是协程，必须在事件循环里调用（防止有人改成同步阻塞实现）。"""
    tools = _tools()
    assert asyncio.iscoroutinefunction(tools.ljb_session)
    assert asyncio.iscoroutinefunction(tools.ljb_devices)


# --------------------------------------------------------------------- 辅助


def _fake_executor(payload: dict[str, object], *, seen: list[str] | None = None) -> object:
    """造一个记录调用并返回固定体的执行出口。"""

    async def _run(
        conn_id: str,
        action: str,
        args: dict[str, object],
        timeouts: dict[str, object],
    ) -> dict[str, object]:
        if seen is not None:
            seen.append(action)
        return payload

    return _run


# --------------------------------------------------------------------- MCP 声明层


async def test_every_tool_is_callable_through_the_mcp_layer(
    two_devices: list[dict[str, object]], kb_tools: KbTools, sync_tools: object
) -> None:
    """5 个包装函数必须真能经 MCP 声明层调到实现，而不只是「注册成功」。

    直接调 `LjbTools` 的方法会绕过 `@server.tool` 的包装函数——那层如果写错了
    （参数顺序、缺省值、名字），单测照样全绿而线上全错。这里逐个走一遍。
    """
    from coglink.client.mcp_server import build_server

    tools = _tools(two_devices)
    tools.with_executor(_fake_executor({"task_id": "t-1", "outcome": "succeeded", "data": {}}))
    server = build_server(tools, kb_tools, sync_tools)  # type: ignore[arg-type]

    connected = await server.call_tool("ljb_connect", {"device_id": "dev-a", "password": "pw"})
    assert connected.structured_content is not None
    payload = connected.structured_content
    conn_id = payload["conn_id"]
    assert payload["device_id"] == "dev-a"

    listed = await server.call_tool("ljb_devices", {})
    assert listed.structured_content["total"] == 2

    single = await server.call_tool("ljb_devices", {"device_id": "dev-a"})
    assert single.structured_content["online"] is True

    sessions = await server.call_tool("ljb_session", {})
    entries = sessions.structured_content["sessions"]
    assert [item["conn_id"] for item in entries] == [conn_id]

    called = await server.call_tool("ljb_call", {"action": "tcp_probe", "args": {}})
    assert called.structured_content["task_id"] == "t-1"

    closed = await server.call_tool("ljb_disconnect", {"conn_id": conn_id})
    assert closed.structured_content == {"conn_id": conn_id, "closed": True}


async def test_mcp_layer_rejects_unknown_tool(
    two_devices: list[dict[str, object]], kb_tools: KbTools, sync_tools: object
) -> None:
    """工具面之外的名字必须不可调用。"""
    from mcp.server.mcpserver.exceptions import ToolError

    from coglink.client.mcp_server import build_server

    server = build_server(_tools(two_devices), kb_tools, sync_tools)  # type: ignore[arg-type]

    with pytest.raises(ToolError):
        await server.call_tool("sync_publish", {})


# ---------------------------------------------------------- MCP-003 / MCP-004


#: `ErrorObject.to_wire()` 的必填字段（`03` §1.2）。`hint` / `details` 是可选，
#: `exclude_none=True` 下不给就不出现——因此**不能**要求错误体恒定 7 键。
REQUIRED_ERROR_FIELDS = frozenset({"code", "message", "retryable", "source", "request_id"})

ALLOWED_ERROR_FIELDS = REQUIRED_ERROR_FIELDS | {"hint", "details"}


async def test_mcp_003_error_path_sets_is_error_true(
    two_devices: list[dict[str, object]], kb_tools: KbTools, sync_tools: object
) -> None:
    """MCP-003：**任一 `ljb_*` 的错误路径必须 `isError=true`**，text 是统一错误对象。

    判据原文（`specs/R2-P2.md` §2）：「`isError=true`，text JSON 为统一错误对象」。
    这里用 `device_id=""` 做代表——它是纯本地校验失败，在**发帧之前**就返回，
    不依赖传输层，最稳定的一条错误路径。（「设备不存在」自 D-3 起由 center 判定，
    本地快照不再自己拒绝，因此不能再拿它当本地错误路径的代表。）
    """
    from coglink.client.mcp_server import build_server

    server = build_server(_tools(two_devices), kb_tools, sync_tools)  # type: ignore[arg-type]
    result = await server.call_tool("ljb_connect", {"device_id": "", "password": "pw"})

    assert result.is_error is True, "错误路径必须置 isError=true（MCP-003）"
    assert result.content, "错误也必须带内容，不能是空 content"
    assert result.content[0].type == "text"

    body = json.loads(result.content[0].text)  # type: ignore[union-attr]
    assert list(body) == ["error"], "顶层只能有 error 一个键（统一错误对象）"

    error = body["error"]
    missing = REQUIRED_ERROR_FIELDS - set(error)
    assert not missing, f"错误对象缺必填字段：{sorted(missing)}"
    extra = set(error) - ALLOWED_ERROR_FIELDS
    assert not extra, f"出现表外字段：{sorted(extra)}"
    assert error["code"] == "E_INVALID_PARAMS"
    assert error["retryable"] is False, "E_INVALID_PARAMS 按码表不可重试"
    assert error["source"] == "local-client", "工具面产生的错误 source 恒为 local-client"
    assert error["request_id"].startswith("req-"), "ERR-002 要求带 request_id"


async def test_mcp_003_every_tool_error_path_sets_is_error_true(
    two_devices: list[dict[str, object]], kb_tools: KbTools, sync_tools: object
) -> None:
    """MCP-003 不只看一个工具：**5 个工具各自的错误路径都必须是 `isError=true`**。

    只测 `ljb_connect` 会漏掉「某个包装函数忘了转换」——那正是这次整改的成因，
    `to_result()` 抽出来之前，5 个包装函数各写一遍很容易不一致。
    """
    from coglink.client.mcp_server import build_server

    server = build_server(_tools(two_devices), kb_tools, sync_tools)  # type: ignore[arg-type]

    # 每个工具给一组**必然失败**的参数，断言同一条判据。
    cases: list[tuple[str, dict[str, object], str]] = [
        ("ljb_connect", {"device_id": "", "password": "pw"}, "E_INVALID_PARAMS"),
        ("ljb_disconnect", {"conn_id": "conn-9999"}, "E_SESSION_FOREIGN"),
        ("ljb_session", {"conn_id": "conn-9999"}, "E_SESSION_FOREIGN"),
        ("ljb_devices", {"device_id": "dev-a", "query": "x"}, "E_INVALID_PARAMS"),
        ("ljb_call", {"action": "rm_rf"}, "E_INVALID_PARAMS"),
    ]

    for name, arguments, expected_code in cases:
        result = await server.call_tool(name, arguments)
        assert result.is_error is True, f"{name} 的错误路径没有置 isError=true"
        body = json.loads(result.content[0].text)  # type: ignore[union-attr]
        assert list(body) == ["error"], f"{name} 的错误体顶层必须只有 error"
        assert body["error"]["code"] == expected_code, (
            f"{name} 期望 {expected_code}，实际 {body['error']['code']}"
        )
        assert set(body["error"]) >= REQUIRED_ERROR_FIELDS


async def test_mcp_004_success_path_sets_is_error_false(
    two_devices: list[dict[str, object]], kb_tools: KbTools, sync_tools: object
) -> None:
    """MCP-004：**成功路径必须 `isError=false`**，结构符合 `03`。

    同时钉住「text 与 structuredContent 是同一份数据」：两者由同一 `payload`
    序列化而来，若哪天只改了一边，这条会红。
    """
    from coglink.client.mcp_server import build_server

    server = build_server(_tools(two_devices), kb_tools, sync_tools)  # type: ignore[arg-type]

    listed = await server.call_tool("ljb_devices", {})
    assert listed.is_error is False, "成功路径必须置 isError=false（MCP-004）"
    assert listed.structured_content is not None, "成功路径要给结构体，方便程序读"
    assert "error" not in listed.structured_content, "成功体不能混进 error"

    # 列表返回 `{devices, total, truncated, fetched_at, stale}` 五个键。
    assert set(listed.structured_content) == {
        "devices",
        "total",
        "truncated",
        "fetched_at",
        "stale",
    }
    assert listed.structured_content["total"] == 2
    assert listed.structured_content["truncated"] is False
    assert json.loads(listed.content[0].text) == listed.structured_content  # type: ignore[union-attr]

    connected = await server.call_tool("ljb_connect", {"device_id": "dev-a", "password": "pw"})
    assert connected.is_error is False
    assert connected.structured_content is not None
    assert "env" not in connected.structured_content, "env 本轮不返回（注 9 第 1 条）"
    assert json.loads(connected.content[0].text) == connected.structured_content  # type: ignore[union-attr]


def test_mcp_003_payload_classification_is_decided_by_the_error_key() -> None:
    """`to_result()` 的分支判据只有「有没有 `error` 键」这一处，不猜别的字段。

    业务数据里出现 `message` / `code` 之类的键（例如某天 `result` 带 `code`）
    不能被误判成错误——所以这条直连单测钉住分类函数本身。
    """
    from coglink.client.mcp_server import failure_result, success_result, to_result

    assert to_result({"conn_id": "conn-0001", "closed": True}).is_error is False

    # 业务体里有 code/message，但没有顶层 error —— 仍是成功。
    looks_like_error_but_is_not = {"code": "E_SOMETHING", "message": "这是数据不是错误"}
    assert to_result(looks_like_error_but_is_not).is_error is False

    failed = to_result({"error": {"code": "E_BUSY"}})
    assert failed.is_error is True
    assert failed.structured_content is None, "错误分支不塞 structuredContent（§2 只规定 text）"

    assert failure_result({"error": {"code": "E_BUSY"}}).is_error is True
    assert success_result({"a": 1}).is_error is False


def test_touch_on_unknown_session_raises() -> None:
    """`touch` 一个不存在的会话：`E_SESSION_FOREIGN`，不静默忽略。"""
    table = SessionTable()

    with pytest.raises(SessionError) as excinfo:
        table.touch("conn-nope")

    assert excinfo.value.code_name == "E_SESSION_FOREIGN"


def test_transition_on_unknown_session_raises() -> None:
    """对不存在的会话迁移状态：同样 `E_SESSION_FOREIGN`。"""
    table = SessionTable()

    with pytest.raises(SessionError) as excinfo:
        table.mark_ready("conn-nope")

    assert excinfo.value.code_name == "E_SESSION_FOREIGN"


async def test_connect_reports_a_conflicting_conn_id(two_devices: list[dict[str, object]]) -> None:
    """会话号冲突：center 回 `E_CONFLICT`，本地原样带回，不静默覆盖。

    `conn_id` 现在是 `conn-<ULID>`（`05` §4.1），碰撞概率极低；但真撞上时 center
    会拒（同一 `conn_id` 只能绑一个 edge），本地必须把那个码原样交出去，
    而不是当成「连上了」——否则会话表会指向一条 center 根本不认的会话。
    """

    async def conflicting(
        conn_id: str, device_id: str, password: str, purpose: str
    ) -> dict[str, object]:
        del conn_id, device_id, password, purpose
        return {
            "error": {
                "code": ErrorCode.E_CONFLICT.value,
                "message": "conn_id 已被占用",
                "retryable": False,
                "source": "center",
                "request_id": "req-01JABCDEFGHJKMNPQRSTVWXYZ2",
            }
        }

    tools = _tools(two_devices, connect_executor=conflicting)

    result = await tools.ljb_connect("dev-a", "pw")

    assert result["error"]["code"] == ErrorCode.E_CONFLICT.value
    assert tools.sessions.all() == [], "center 拒绝了就不能在本地留下会话"


async def test_ljb_connect_without_a_transport_fails_explicitly(
    two_devices: list[dict[str, object]],
) -> None:
    """没有连接通道时明确失败，**不假装连上了**（D-3 前的行为要彻底消失）。"""
    tools = LjbTools(snapshot=DeviceSnapshot())
    tools.snapshot.replace(two_devices)

    result = await tools.ljb_connect("dev-a", "pw")

    assert result["error"]["code"] == ErrorCode.E_INTERNAL.value  # type: ignore[index]
    assert tools.sessions.all() == []


# --- R18-B3: ljb_call 的 schema 校验错误也要统一对象 --------------------------


@pytest.mark.parametrize("bad_args", [["echo", "hi"], "echo hi", 3])
async def test_ljb_call_schema_error_returns_unified_object(
    two_devices: list[dict[str, object]], kb_tools: KbTools, sync_tools: object, bad_args: object
) -> None:
    """R18-B3 ①②：args 类型错误不得回框架英文，必须是五字段统一错误对象。"""
    from coglink.client.mcp_server import build_server

    server = build_server(_tools(two_devices), kb_tools, sync_tools)  # type: ignore[arg-type]

    result = await server.call_tool("ljb_call", {"action": "exec", "args": bad_args})

    assert result.is_error is True
    assert result.content and result.content[0].type == "text"
    text = result.content[0].text
    body = json.loads(text)
    assert list(body) == ["error"]
    error = body["error"]
    assert not (REQUIRED_ERROR_FIELDS - set(error))
    assert error["code"] == "E_INVALID_PARAMS"
    assert error["retryable"] is False
    assert error["source"] == "local-client"
    assert error["request_id"].startswith("req-")
    assert "validation error" not in text
    assert "dict_type" not in text
    assert any("\u4e00" <= char <= "\u9fff" for char in error["message"])
