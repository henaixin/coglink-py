"""17 个 MCP 工具名（`03` §二~§四，`00` §五 冻结）。

只有名字与分组。工具入参/返回模型属 R2/R3；本轮不得出现 handler 或注册表。
唯一 MCP 入口是 local-client，center 与 edge 都不提供 MCP。
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum


class ToolName(StrEnum):
    """恰好 17 个。名称、数量、组别为冻结项，不得增删或改名。"""

    # 指令组（5）
    LJB_CALL = "ljb_call"
    LJB_CONNECT = "ljb_connect"
    LJB_DISCONNECT = "ljb_disconnect"
    LJB_SESSION = "ljb_session"
    LJB_DEVICES = "ljb_devices"

    # 检索组（7，全部离线）
    KB_SEARCH = "kb_search"
    KB_OUTLINE = "kb_outline"
    KB_READ = "kb_read"
    KB_BACKLINKS = "kb_backlinks"
    KB_STATUS = "kb_status"
    KB_EXTRACT = "kb_extract"
    KB_REINDEX = "kb_reindex"

    # 同步组（5）
    SYNC_STATUS = "sync_status"
    SYNC_SUBMIT = "sync_submit"
    SYNC_DOWNLOAD = "sync_download"
    SYNC_LIST_SUBMISSIONS = "sync_list_submissions"
    SYNC_GET_SUBMISSION = "sync_get_submission"


class ToolGroup(StrEnum):
    """`03` 的三个小节：指令组 / 检索组 / 同步组。"""

    LJB = "ljb"
    KB = "kb"
    SYNC = "sync"


#: 分组视图。每组内的顺序与 `03` 的表格顺序一致，便于人工核对。
TOOL_GROUPS: Mapping[ToolGroup, tuple[ToolName, ...]] = {
    ToolGroup.LJB: (
        ToolName.LJB_CALL,
        ToolName.LJB_CONNECT,
        ToolName.LJB_DISCONNECT,
        ToolName.LJB_SESSION,
        ToolName.LJB_DEVICES,
    ),
    ToolGroup.KB: (
        ToolName.KB_SEARCH,
        ToolName.KB_OUTLINE,
        ToolName.KB_READ,
        ToolName.KB_BACKLINKS,
        ToolName.KB_STATUS,
        ToolName.KB_EXTRACT,
        ToolName.KB_REINDEX,
    ),
    ToolGroup.SYNC: (
        ToolName.SYNC_STATUS,
        ToolName.SYNC_SUBMIT,
        ToolName.SYNC_DOWNLOAD,
        ToolName.SYNC_LIST_SUBMISSIONS,
        ToolName.SYNC_GET_SUBMISSION,
    ),
}
