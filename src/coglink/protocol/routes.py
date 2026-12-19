"""HTTP 与 WS 路由常量（`04` §五、§七，`05` §3.1）。

**只是常量表**：本轮不注册任何路由、不建 router。路径与参数名逐字取自 `04` 原文，
包括 `{path:path}` 与 `{id}` 的原始写法，避免实现期出现两份不一致的路径。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class HttpMethod(StrEnum):
    GET = "GET"
    POST = "POST"
    PUT = "PUT"
    DELETE = "DELETE"


@dataclass(frozen=True, slots=True)
class Route:
    """一条路由的唯一标识。方法 + 路径相同即视为同一条。"""

    method: HttpMethod
    path: str


#: 客户端 HTTP 鉴权的第二个因子：`client_token` 只证明“持有令牌”，
#: `node_id` 才说明“是哪一台终端”。所有 `/api/v1/kb/*` 请求都应带这个头。
CLIENT_NODE_HEADER = "X-CogLink-Node-Id"
KB_SEARCH_INDEX_HEADER = "X-CogLink-KB-Search-Index"

#: `04` §五 local-client 同步 HTTP API（7 条）
#: P3-04 实现 7 条；`nodes/{node_id}/status` 的读取面留给 P3-06，因此这里保留常量但
#: 本批不注册 handler。`GET submissions` 是提交列表（P3-12 的只读工具复用同一形状）。
KB_CURRENT_PATH = "/api/v1/kb/releases/current"
KB_MANIFEST_PATH = "/api/v1/kb/releases/{version}/manifest"
KB_BUNDLE_PATH = "/api/v1/kb/releases/{version}/bundle"
KB_SUBMISSIONS_PATH = "/api/v1/kb/submissions"
KB_SUBMISSION_DETAIL_PATH = "/api/v1/kb/submissions/{id}"
KB_NODE_STATUS_PATH = "/api/v1/kb/nodes/{node_id}/status"
KB_NODE_APPLIED_PATH = "/api/v1/kb/nodes/{node_id}/applied"

_KB_ROUTES: tuple[Route, ...] = (
    Route(HttpMethod.GET, KB_CURRENT_PATH),
    Route(HttpMethod.GET, KB_MANIFEST_PATH),
    Route(HttpMethod.GET, KB_BUNDLE_PATH),
    Route(HttpMethod.POST, KB_SUBMISSIONS_PATH),
    Route(HttpMethod.GET, KB_SUBMISSIONS_PATH),
    Route(HttpMethod.GET, KB_SUBMISSION_DETAIL_PATH),
    Route(HttpMethod.GET, KB_NODE_STATUS_PATH),
    Route(HttpMethod.POST, KB_NODE_APPLIED_PATH),
)

#: `05` §3.1.1 设备登记（不经过 MCP，只认内置 edge_token）
ENROLL_PATH = "/api/v1/edge/enroll"
_EDGE_ROUTES: tuple[Route, ...] = (Route(HttpMethod.POST, ENROLL_PATH),)

#: R21：控制端一次性登记。登记码本身是 bearer secret，不经过 MCP。
CLIENT_ENROLL_PATH = "/api/v1/client/enroll"
_CLIENT_ENROLL_ROUTES: tuple[Route, ...] = (Route(HttpMethod.POST, CLIENT_ENROLL_PATH),)

#: `04` §7.1 认证与令牌（签发链路属 R4，这里只有路径常量）
ADMIN_SESSION_PATH = "/api/v1/admin/session"
ADMIN_ME_PATH = "/api/v1/admin/me"
ADMIN_TOKENS_PATH = "/api/v1/admin/tokens"
ADMIN_TOKEN_DETAIL_PATH = "/api/v1/admin/tokens/{token_id}"
_ADMIN_AUTH_ROUTES: tuple[Route, ...] = (
    Route(HttpMethod.POST, ADMIN_SESSION_PATH),
    Route(HttpMethod.DELETE, ADMIN_SESSION_PATH),
    Route(HttpMethod.GET, ADMIN_ME_PATH),
    Route(HttpMethod.GET, ADMIN_TOKENS_PATH),
    Route(HttpMethod.POST, ADMIN_TOKENS_PATH),
    Route(HttpMethod.DELETE, ADMIN_TOKEN_DETAIL_PATH),
)

#: `04` §7.2 任务与连接。注 4 的 `connections/{id}/close` 是本轮唯一新增路由
#: （裁定 3「表遗漏的补登记」）；其余路径在 P4-02 前已冻结。
ADMIN_OVERVIEW_PATH = "/api/v1/admin/overview"
ADMIN_TASKS_PATH = "/api/v1/admin/tasks"
ADMIN_TASK_DETAIL_PATH = "/api/v1/admin/tasks/{task_id}"
ADMIN_TASK_CANCEL_PATH = "/api/v1/admin/tasks/{task_id}/cancel"
ADMIN_DEVICES_PATH = "/api/v1/admin/devices"
ADMIN_CONNECTIONS_PATH = "/api/v1/admin/connections"
ADMIN_CONNECTION_CLOSE_PATH = "/api/v1/admin/connections/{connection_id}/close"
_ADMIN_TASK_ROUTES: tuple[Route, ...] = (
    Route(HttpMethod.GET, ADMIN_OVERVIEW_PATH),
    Route(HttpMethod.GET, ADMIN_TASKS_PATH),
    Route(HttpMethod.GET, ADMIN_TASK_DETAIL_PATH),
    Route(HttpMethod.POST, ADMIN_TASK_CANCEL_PATH),
    Route(HttpMethod.GET, ADMIN_DEVICES_PATH),
    Route(HttpMethod.GET, ADMIN_CONNECTIONS_PATH),
    Route(HttpMethod.POST, ADMIN_CONNECTION_CLOSE_PATH),
)

#: `04` §7.3 知识库维护与分布
ADMIN_KB_RELEASES_PATH = "/api/v1/admin/kb/releases"
ADMIN_KB_RELEASE_DETAIL_PATH = "/api/v1/admin/kb/releases/{version}"
ADMIN_KB_RELEASE_DIFF_PATH = "/api/v1/admin/kb/releases/{version}/diff"
ADMIN_KB_DOCUMENTS_PATH = "/api/v1/admin/kb/documents"
ADMIN_KB_DOCUMENT_DETAIL_PATH = "/api/v1/admin/kb/documents/{path:path}"
ADMIN_KB_SEARCH_PATH = "/api/v1/admin/kb/search"
ADMIN_KB_DRAFT_PATH = "/api/v1/admin/kb/draft"
ADMIN_KB_DRAFT_FILE_PATH = "/api/v1/admin/kb/draft/files/{path:path}"
ADMIN_KB_SUBMISSIONS_PATH = "/api/v1/admin/kb/submissions"
ADMIN_KB_SUBMISSION_DETAIL_PATH = "/api/v1/admin/kb/submissions/{id}"
ADMIN_KB_SUBMISSION_REVIEW_PATH = "/api/v1/admin/kb/submissions/{id}/review"
ADMIN_KB_SUBMISSION_APPLY_PATH = "/api/v1/admin/kb/submissions/{id}/apply-to-draft"
ADMIN_KB_NODES_PATH = "/api/v1/admin/kb/nodes"
ADMIN_KB_NODE_DETAIL_PATH = "/api/v1/admin/kb/nodes/{node_id}"
_ADMIN_KB_ROUTES: tuple[Route, ...] = (
    Route(HttpMethod.GET, ADMIN_KB_RELEASES_PATH),
    Route(HttpMethod.GET, ADMIN_KB_RELEASE_DETAIL_PATH),
    Route(HttpMethod.GET, ADMIN_KB_RELEASE_DIFF_PATH),
    Route(HttpMethod.GET, ADMIN_KB_DOCUMENTS_PATH),
    Route(HttpMethod.GET, ADMIN_KB_DOCUMENT_DETAIL_PATH),
    Route(HttpMethod.GET, ADMIN_KB_SEARCH_PATH),
    Route(HttpMethod.GET, ADMIN_KB_DRAFT_PATH),
    Route(HttpMethod.GET, ADMIN_KB_DRAFT_FILE_PATH),
    Route(HttpMethod.PUT, ADMIN_KB_DRAFT_FILE_PATH),
    Route(HttpMethod.DELETE, ADMIN_KB_DRAFT_FILE_PATH),
    Route(HttpMethod.POST, ADMIN_KB_RELEASES_PATH),
    Route(HttpMethod.GET, ADMIN_KB_SUBMISSIONS_PATH),
    Route(HttpMethod.GET, ADMIN_KB_SUBMISSION_DETAIL_PATH),
    Route(HttpMethod.POST, ADMIN_KB_SUBMISSION_REVIEW_PATH),
    Route(HttpMethod.POST, ADMIN_KB_SUBMISSION_APPLY_PATH),
    Route(HttpMethod.GET, ADMIN_KB_NODES_PATH),
    Route(HttpMethod.POST, ADMIN_KB_NODES_PATH),
    Route(HttpMethod.GET, ADMIN_KB_NODE_DETAIL_PATH),
    Route(HttpMethod.DELETE, ADMIN_KB_NODE_DETAIL_PATH),
)

#: R22：客户端（控制端）管理。一个 client 对应一个 `node_id`，同时有 forward 身份与
#: knowledge 节点；管理页把连接状态与知识库分发状态合并展示。
ADMIN_CLIENTS_PATH = "/api/v1/admin/clients"
ADMIN_CLIENT_DETAIL_PATH = "/api/v1/admin/clients/{node_id}"
_ADMIN_CLIENT_ROUTES: tuple[Route, ...] = (
    Route(HttpMethod.GET, ADMIN_CLIENTS_PATH),
    Route(HttpMethod.POST, ADMIN_CLIENTS_PATH),
    Route(HttpMethod.GET, ADMIN_CLIENT_DETAIL_PATH),
    Route(HttpMethod.PUT, ADMIN_CLIENT_DETAIL_PATH),
    Route(HttpMethod.DELETE, ADMIN_CLIENT_DETAIL_PATH),
)

#: `04` §7.3 / §7.5 被控端设备与登记令牌批次
#: 三个身份写端点的路径单独命名：实现里引用常量，避免「路由表」与「路由注册」两份字面量漂移。
ADMIN_DEVICE_RESET_PATH = "/api/v1/admin/edge/devices/{device_id}/reset"
ADMIN_DEVICE_RESTORE_PATH = "/api/v1/admin/edge/devices/{device_id}/restore"
ADMIN_DEVICE_PURGE_PATH = "/api/v1/admin/edge/devices/purge"
ADMIN_EDGE_DEVICES_PATH = "/api/v1/admin/edge/devices"
ADMIN_EDGE_DEVICE_DETAIL_PATH = "/api/v1/admin/edge/devices/{device_id}"
#: R20：登记令牌批次。签发端点让现场不必登到 center 主机上跑 CLI 就能重新签发。
ADMIN_EDGE_ENROLL_TOKENS_PATH = "/api/v1/admin/edge/enroll-tokens"
ADMIN_EDGE_ENROLL_TOKEN_DETAIL_PATH = "/api/v1/admin/edge/enroll-tokens/{enroll_id}"
ADMIN_EDGE_ENROLL_EVENTS_PATH = "/api/v1/admin/edge/enroll-events"
_ADMIN_EDGE_ROUTES: tuple[Route, ...] = (
    Route(HttpMethod.GET, ADMIN_EDGE_DEVICES_PATH),
    Route(HttpMethod.POST, ADMIN_DEVICE_RESET_PATH),
    Route(HttpMethod.POST, ADMIN_DEVICE_RESTORE_PATH),
    Route(HttpMethod.POST, ADMIN_DEVICE_PURGE_PATH),
    Route(HttpMethod.GET, ADMIN_EDGE_ENROLL_TOKENS_PATH),
    Route(HttpMethod.POST, ADMIN_EDGE_ENROLL_TOKENS_PATH),
    Route(HttpMethod.DELETE, ADMIN_EDGE_ENROLL_TOKEN_DETAIL_PATH),
    Route(HttpMethod.GET, ADMIN_EDGE_ENROLL_EVENTS_PATH),
    Route(HttpMethod.DELETE, ADMIN_EDGE_DEVICE_DETAIL_PATH),
)

#: `04` §7.3 管理操作审计
ADMIN_AUDIT_PATH = "/api/v1/admin/audit"
_ADMIN_AUDIT_ROUTES: tuple[Route, ...] = (Route(HttpMethod.GET, ADMIN_AUDIT_PATH),)

#: 全部 HTTP 路由。注册实现在 R2 之后按轮次逐步加，本表先冻结路径。
HTTP_ROUTES: tuple[Route, ...] = (
    _KB_ROUTES
    + _EDGE_ROUTES
    + _CLIENT_ENROLL_ROUTES
    + _ADMIN_AUTH_ROUTES
    + _ADMIN_TASK_ROUTES
    + _ADMIN_KB_ROUTES
    + _ADMIN_CLIENT_ROUTES
    + _ADMIN_EDGE_ROUTES
    + _ADMIN_AUDIT_ROUTES
)

#: `05` §3.1 两个 WS 端点；角色由凭据决定，不由路径参数决定。
WS_CLIENT_PATH = "/ws/v1/client"
WS_EDGE_PATH = "/ws/v1/edge"

WS_ROUTES: tuple[Route, ...] = (
    Route(HttpMethod.GET, WS_CLIENT_PATH),
    Route(HttpMethod.GET, WS_EDGE_PATH),
)
