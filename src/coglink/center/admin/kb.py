"""P4-04 Admin KB API：19 条知识库维护与分布路由（`04` §7.3 KB 段、`specs/R4-P4.md` 注 9/10）。

分工：

- **业务**全部委托 R3 已冻结的服务：`ReleaseService` / `DraftService` /
  `SubmissionService` / `NodeSyncService`；本模块只补管理面需要的聚合读与节点身份管理；
- **角色**由 `AdminGate` 统一判定（服务端，不靠页面隐藏）：viewer 不可读草稿；
  operator 可读草稿、可审核、可 apply-to-draft，但不可发布、不可改草稿、不可管节点；
  admin 全权；
- **审计**：所有写操作成功/失败都写 `admin_audit`；403 由 gate 先写再抛；
- **节点身份**：`POST /nodes` 一次生成一个 `node_id`，同时写入 `forward.principal(role='client')`
  与 `knowledge.kb_node`，两者同值——这是 R3 401 的根因（两处 id 不一致），
  唯一创建入口是这里；明文 `client_token` 只在该响应里出现一次。

路径常量取自 `protocol.routes`，不在本模块另写字面量。
"""

from __future__ import annotations

import base64
import binascii
import json
import secrets
import sqlite3
from collections.abc import Mapping
from datetime import timedelta
from typing import cast

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from coglink.center.admin.audit import (
    ACTION_CLIENT_CREATE,
    ACTION_CLIENT_DELETE,
    ACTION_CLIENT_UPDATE,
    ACTION_KB_APPLY,
    ACTION_KB_DRAFT_DELETE,
    ACTION_KB_DRAFT_PUT,
    ACTION_KB_NODE_CREATE,
    ACTION_KB_NODE_DISABLE,
    ACTION_KB_RELEASE,
    ACTION_KB_REVIEW,
    RESOURCE_CLIENT,
    RESOURCE_KB_DRAFT,
    RESOURCE_KB_NODE,
    RESOURCE_KB_RELEASE,
    RESOURCE_KB_SUBMISSION,
    AdminAudit,
    IdempotencyStore,
)
from coglink.center.admin.auth import (
    ADMIN_ROLES,
    ALL_ADMIN_ROLES,
    OPERATOR_ROLES,
    AdminPrincipal,
)
from coglink.center.admin.gate import AdminGate, client_ip
from coglink.center.admin.idempotent import remember_response, replay_response
from coglink.center.admin.tasks import normalize_limit
from coglink.center.forward.registry import ConnectionRegistry
from coglink.center.http import (
    error_response,
    json_response,
    params_error,
    read_json_object,
    request_id_of,
)
from coglink.center.knowledge.bundle import change_wire
from coglink.center.knowledge.draft import Draft, DraftService
from coglink.center.knowledge.paths import validate_relative_path
from coglink.center.knowledge.release import ReleaseRecord, ReleaseService
from coglink.center.knowledge.submission import Submission, SubmissionService
from coglink.center.knowledge.sync import NodeSyncService
from coglink.common.config import CenterKnowledge
from coglink.common.credentials import generate_secret, hash_secret
from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.ids import new_ulid
from coglink.common.log import get_logger
from coglink.common.time import to_rfc3339, utc_now, utc_now_rfc3339
from coglink.kb.version import version_key
from coglink.protocol.admin import (
    ClientCreateRequest,
    ClientUpdateRequest,
    DraftFileDeleteRequest,
    DraftFilePutRequest,
    SubmissionReviewRequest,
)
from coglink.protocol.errors import ErrorCode
from coglink.protocol.routes import (
    ADMIN_CLIENT_DETAIL_PATH,
    ADMIN_CLIENTS_PATH,
    ADMIN_KB_DOCUMENT_DETAIL_PATH,
    ADMIN_KB_DOCUMENTS_PATH,
    ADMIN_KB_DRAFT_FILE_PATH,
    ADMIN_KB_DRAFT_PATH,
    ADMIN_KB_NODE_DETAIL_PATH,
    ADMIN_KB_NODES_PATH,
    ADMIN_KB_RELEASE_DETAIL_PATH,
    ADMIN_KB_RELEASE_DIFF_PATH,
    ADMIN_KB_RELEASES_PATH,
    ADMIN_KB_SEARCH_PATH,
    ADMIN_KB_SUBMISSION_APPLY_PATH,
    ADMIN_KB_SUBMISSION_DETAIL_PATH,
    ADMIN_KB_SUBMISSION_REVIEW_PATH,
    ADMIN_KB_SUBMISSIONS_PATH,
)
from coglink.protocol.ws import WsRole

__all__ = ["AdminKbService", "build_admin_kb_router"]

logger = get_logger(__name__)

SCOPE_KB_RELEASE = "admin.kb.release"

#: `GET /submissions` 的状态值域（`11` §3.3 的 CHECK）。
SUBMISSION_STATUSES = frozenset({"pending", "accepted", "rejected"})


def _encode_draft_cursor(revision: int, path: str) -> str:
    raw = f"{revision}\0{path}".encode()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_draft_cursor(cursor: str) -> tuple[int, str]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        revision, separator, path = raw.partition("\0")
        if not separator or not revision or not path:
            raise ValueError
        return int(revision), path
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise CogLinkError(
            ErrorCode.E_INVALID_PARAMS,
            "cursor 不是合法的草稿文件 cursor",
            details={"field": "cursor"},
        ) from exc

#: 搜索返回上限。`04` 只写 `q` / `scope`，没给分页；这里用固定的小上限，避免把
#: 整库正文一次倒给页面。
_SEARCH_LIMIT = 50
_SNIPPET_RADIUS = 60


def _encode_document_cursor(version: str, path: str) -> str:
    raw = json.dumps({"version": version, "path": path}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_document_cursor(cursor: str) -> tuple[str, str]:
    if not cursor:
        raise ValueError("cursor 不能为空")
    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError("cursor 不是合法的 base64url") from exc
    if not isinstance(payload, dict):
        raise ValueError("cursor 内容必须是对象")
    version = payload.get("version")
    path = payload.get("path")
    if not isinstance(version, str) or not version or not isinstance(path, str) or not path:
        raise ValueError("cursor 缺少 version 或 path")
    return version, path


def _encode_search_cursor(path: str, action: str | None) -> str:
    raw = json.dumps({"path": path, "action": action}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_search_cursor(cursor: str) -> tuple[str, str | None]:
    if not cursor:
        raise CogLinkError(
            ErrorCode.E_INVALID_PARAMS,
            "cursor 不能为空",
            details={"field": "cursor"},
        )
    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise CogLinkError(
            ErrorCode.E_INVALID_PARAMS,
            "cursor 不是合法的搜索 cursor",
            details={"field": "cursor"},
        ) from exc
    if not isinstance(payload, dict):
        raise CogLinkError(
            ErrorCode.E_INVALID_PARAMS,
            "cursor 内容必须是对象",
            details={"field": "cursor"},
        )
    path = payload.get("path")
    action = payload.get("action")
    if (
        not isinstance(path, str)
        or not path
        or (action is not None and not isinstance(action, str))
    ):
        raise CogLinkError(
            ErrorCode.E_INVALID_PARAMS,
            "cursor 缺少 path 或 action 非法",
            details={"field": "cursor"},
        )
    return path, action


def _actor_id(actor: AdminPrincipal) -> str:
    """审计与 `updated_by` 里的操作者：页面会话用用户名，Bearer 用 token_id。"""
    return actor.username or actor.token_id


def _required_text(body: Mapping[str, object], key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value:
        raise CogLinkError(
            ErrorCode.E_INVALID_PARAMS,
            f"字段 {key} 必须是非空字符串",
            details={"field": key},
        )
    return value


def _optional_text(body: Mapping[str, object], key: str) -> str | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise CogLinkError(
            ErrorCode.E_INVALID_PARAMS,
            f"字段 {key} 必须是字符串",
            details={"field": key},
        )
    return value


def _required_int(body: Mapping[str, object], key: str) -> int:
    value = body.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise CogLinkError(
            ErrorCode.E_INVALID_PARAMS,
            f"字段 {key} 必须是整数",
            details={"field": key},
        )
    return value


def _optional_int_query(value: int | None, *, field: str) -> int | None:
    if value is None:
        return None
    if value < 0:
        raise CogLinkError(ErrorCode.E_INVALID_PARAMS, f"{field} 不能为负数")
    return value


def _content_from_request(parsed: DraftFilePutRequest) -> bytes:
    if parsed.content is not None:
        return parsed.content.encode("utf-8")
    value = parsed.content_base64
    assert value is not None
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise CogLinkError(
            ErrorCode.E_INVALID_PARAMS,
            "content_base64 不是合法的 base64",
            details={"field": "content_base64"},
        ) from exc


def _release_wire(record: ReleaseRecord) -> dict[str, object]:
    return {
        "release_id": record.release_id,
        "version": record.version,
        "base_version": record.base_version,
        "summary": record.summary,
        "manifest_md5": record.manifest_md5,
        "file_count": record.file_count,
        "size": record.size,
        "created_by": record.created_by,
        "created_at": record.created_at,
    }


def _node_row_wire(row: sqlite3.Row, *, latest_version: str | None) -> dict[str, object]:
    applied = cast(str | None, row["applied_version"])
    update_available = latest_version is not None and (
        applied is None or version_key(latest_version) > version_key(applied)
    )
    return {
        "node_id": str(row["node_id"]),
        "name": str(row["name"]),
        "enabled": int(row["enabled"]) == 1,
        "created_at": str(row["created_at"]),
        "applied_version": applied,
        "latest_version": latest_version,
        "update_available": update_available,
        "last_status": row["last_status"],
        "last_check_at": row["last_check_at"],
        "last_sync_at": row["last_sync_at"],
        "last_error_code": row["last_error_code"],
    }


class AdminKbService:
    """管理面知识库服务：聚合读 + 七个写操作的业务与审计。"""

    def __init__(
        self,
        *,
        knowledge: SingleWriter,
        forward: SingleWriter,
        audit: AdminAudit,
        registry: ConnectionRegistry,
        config: CenterKnowledge,
    ) -> None:
        self._knowledge = knowledge
        self._forward = forward
        self._audit = audit
        self._registry = registry
        self._release = ReleaseService(knowledge)
        self._draft = DraftService(knowledge, self._release)
        self._submissions = SubmissionService(
            knowledge,
            self._release,
            self._draft,
            max_file_bytes=config.max_file_mb * 1024 * 1024,
            max_files=config.max_submission_files,
        )
        self._sync = NodeSyncService(knowledge)

    # ------------------------------------------------------------------ 读

    async def list_releases(
        self, *, limit: int | None = None, cursor: str | None = None
    ) -> dict[str, object]:
        size = normalize_limit(limit)
        where = ""
        params: list[object] = []
        if cursor is not None:
            anchor = await self._knowledge.fetch_one(
                "SELECT major, minor FROM kb_release WHERE version = ?", (cursor,)
            )
            if anchor is None:
                raise CogLinkError(
                    ErrorCode.E_INVALID_PARAMS,
                    "cursor 不是已存在的版本",
                    details={"field": "cursor"},
                )
            major = int(anchor["major"])
            minor = int(anchor["minor"])
            where = " WHERE (r.major < ? OR (r.major = ? AND r.minor < ?))"
            params.extend([major, major, minor])
        rows = await self._knowledge.fetch_all(
            "SELECT r.release_id, r.version, r.base_version, r.summary, r.manifest_md5,"
            " r.created_at, r.created_by, COUNT(f.path) AS file_count,"
            " COALESCE(SUM(f.size), 0) AS size"
            " FROM kb_release AS r LEFT JOIN kb_release_file AS f ON f.release_id = r.release_id"
            f"{where} GROUP BY r.release_id"
            " ORDER BY r.major DESC, r.minor DESC LIMIT ?",
            (*params, size + 1),
        )
        has_more = len(rows) > size
        page = rows[:size]
        releases = [
            {
                "release_id": str(row["release_id"]),
                "version": str(row["version"]),
                "base_version": row["base_version"],
                "summary": str(row["summary"]),
                "manifest_md5": str(row["manifest_md5"]),
                "file_count": int(row["file_count"]),
                "size": int(row["size"]),
                "created_by": str(row["created_by"]),
                "created_at": str(row["created_at"]),
            }
            for row in page
        ]
        next_cursor = str(page[-1]["version"]) if has_more and page else None
        latest = releases[0]["version"] if releases and cursor is None else None
        count_row = await self._knowledge.fetch_one("SELECT COUNT(*) AS total FROM kb_release")
        return {
            "releases": releases,
            "total": int(count_row["total"]) if count_row is not None else 0,
            "latest_version": latest,
            "next_cursor": next_cursor,
            "limit": size,
        }

    async def get_release(self, version: str) -> dict[str, object]:
        row = await self._knowledge.fetch_one(
            "SELECT release_id, version, base_version, summary, manifest_md5, created_at,"
            " created_by FROM kb_release WHERE version = ?",
            (version,),
        )
        if row is None:
            raise CogLinkError(
                ErrorCode.E_KB_VERSION_NOT_FOUND,
                f"知识库版本不存在：{version}",
                details={"version": version},
            )
        manifest = await self._release.get_manifest(version)
        return {
            "release_id": str(row["release_id"]),
            "version": str(row["version"]),
            "base_version": row["base_version"],
            "summary": str(row["summary"]),
            "manifest_md5": str(row["manifest_md5"]),
            "created_by": str(row["created_by"]),
            "created_at": str(row["created_at"]),
            "file_count": len(manifest.files),
            "size": sum(item.size for item in manifest.files),
            "files": [
                {"path": item.path, "md5": item.md5, "size": item.size} for item in manifest.files
            ],
        }

    async def diff(self, version: str, from_version: str) -> dict[str, object]:
        changes = await self._release.diff(from_version, version)
        return {
            "from_version": from_version,
            "to_version": version,
            "changes": [change_wire(item) for item in changes],
        }

    async def list_documents(
        self,
        *,
        version: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> dict[str, object]:
        resolved = await self._resolve_version(version)
        manifest = await self._release.get_manifest(resolved)
        size = normalize_limit(limit)
        documents = sorted(manifest.files, key=lambda item: item.path.encode("utf-8"))
        start = 0
        if cursor is not None:
            try:
                cursor_version, cursor_path = _decode_document_cursor(cursor)
            except ValueError as exc:
                raise CogLinkError(ErrorCode.E_INVALID_PARAMS, f"cursor 非法：{exc}") from exc
            if cursor_version != resolved:
                raise CogLinkError(
                    ErrorCode.E_INVALID_PARAMS,
                    "cursor 与 version 不匹配",
                    details={"field": "cursor"},
                )
            paths = [item.path for item in documents]
            if cursor_path not in paths:
                raise CogLinkError(
                    ErrorCode.E_INVALID_PARAMS,
                    "cursor 不是该版本中已存在的路径",
                    details={"field": "cursor"},
                )
            start = paths.index(cursor_path) + 1
        page = documents[start : start + size]
        has_more = start + size < len(documents)
        next_cursor = _encode_document_cursor(resolved, page[-1].path) if has_more else None
        return {
            "version": resolved,
            "documents": [{"path": item.path, "md5": item.md5, "size": item.size} for item in page],
            "total": len(documents),
            "limit": size,
            "next_cursor": next_cursor,
        }

    async def get_document(self, *, path: str, version: str | None = None) -> dict[str, object]:
        resolved = await self._resolve_version(version)
        manifest = await self._release.get_manifest(resolved)
        item = next((entry for entry in manifest.files if entry.path == path), None)
        if item is None:
            raise _path_missing(path, resolved)
        content = await self._release.blob_content(item.md5)
        return {
            "version": resolved,
            "path": item.path,
            "md5": item.md5,
            "size": item.size,
            "content": content.decode("utf-8", errors="replace"),
        }

    async def search(
        self,
        *,
        query: str,
        scope: str,
        version: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> dict[str, object]:
        if not query:
            raise CogLinkError(ErrorCode.E_INVALID_PARAMS, "q 不能为空")
        if len(query) > 200:
            raise CogLinkError(ErrorCode.E_INVALID_PARAMS, "q 最长 200 字符")
        if scope not in {"release", "draft"}:
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS,
                "scope 只能是 release 或 draft",
                details={"field": "scope", "value": scope},
            )

        size = normalize_limit(limit)
        candidates: list[tuple[str, str | None, str]] = []
        resolved: str | None = None
        if scope == "release":
            resolved = await self._resolve_version(version)
            manifest = await self._release.get_manifest(resolved)
            for item in manifest.files:
                content = await self._release.blob_content(item.md5)
                candidates.append((item.path, None, content.decode("utf-8", errors="replace")))
        else:
            draft = await self._draft.get_draft()
            for draft_item in draft.files:
                if draft_item.action == "delete" or draft_item.blob_md5 is None:
                    candidates.append((draft_item.path, draft_item.action, ""))
                else:
                    content = await self._release.blob_content(draft_item.blob_md5)
                    candidates.append(
                        (
                            draft_item.path,
                            draft_item.action,
                            content.decode("utf-8", errors="replace"),
                        )
                    )

        needle = query.casefold()
        hits: list[dict[str, object]] = []
        for path, action, text in candidates:
            if action == "delete":
                haystack = path.casefold()
                count = haystack.count(needle)
            else:
                haystack = text.casefold()
                count = haystack.count(needle) if text else 0
            if count == 0:
                continue
            if text:
                index = haystack.index(needle)
                start = max(0, index - _SNIPPET_RADIUS)
                end = min(len(text), index + len(query) + _SNIPPET_RADIUS)
                snippet = text[start:end]
            else:
                snippet = "该文件已标记删除"
            hits.append(
                {
                    "path": path,
                    "action": action,
                    "matches": count,
                    "snippet": snippet,
                }
            )
        total = len(hits)
        start = 0
        if cursor is not None:
            cursor_path, cursor_action = _decode_search_cursor(cursor)
            for index, hit in enumerate(hits):
                if hit["path"] == cursor_path and hit["action"] == cursor_action:
                    start = index + 1
                    break
            else:
                raise CogLinkError(
                    ErrorCode.E_INVALID_PARAMS,
                    "cursor 不是当前搜索结果中的项目",
                    details={"field": "cursor"},
                )
        page = hits[start : start + size]
        has_more = start + size < total
        return {
            "query": query,
            "scope": scope,
            "version": resolved,
            "total": total,
            "hits": page,
            "limit": size,
            "next_cursor": (
                _encode_search_cursor(str(page[-1]["path"]), cast(str | None, page[-1]["action"]))
                if has_more and page
                else None
            ),
        }

    async def get_draft(
        self, *, limit: int | None = None, cursor: str | None = None
    ) -> dict[str, object]:
        payload = (await self._draft.get_draft()).to_wire()
        if limit is None and cursor is None:
            raw_files = payload.get("files")
            payload["total"] = len(raw_files) if isinstance(raw_files, list) else 0
            return payload
        size = normalize_limit(limit)
        raw_revision = payload.get("revision")
        revision = raw_revision if isinstance(raw_revision, int) else 0
        raw_files = payload.get("files")
        files = list(raw_files) if isinstance(raw_files, list) else []
        start = 0
        if cursor is not None:
            cursor_revision, cursor_path = _decode_draft_cursor(cursor)
            if cursor_revision != revision:
                raise CogLinkError(
                    ErrorCode.E_INVALID_PARAMS,
                    "草稿已更新，分页 cursor 已过期",
                    details={
                        "field": "cursor",
                        "reason": "stale_revision",
                        "cursor_revision": cursor_revision,
                        "current_revision": revision,
                    },
                )
            paths = [
                str(item.get("path", "")) if isinstance(item, Mapping) else ""
                for item in files
            ]
            try:
                start = paths.index(cursor_path) + 1
            except ValueError as exc:
                raise CogLinkError(
                    ErrorCode.E_INVALID_PARAMS,
                    "cursor 不是已存在的草稿文件",
                    details={"field": "cursor"},
                ) from exc
        page = files[start : start + size + 1]
        has_more = len(page) > size
        payload["files"] = page[:size]
        payload["total"] = len(files)
        payload["limit"] = size
        payload["next_cursor"] = (
            (
                _encode_draft_cursor(revision, str(page[size - 1].get("path", "")))
                if isinstance(page[size - 1], Mapping)
                else ""
            )
            if has_more
            else None
        )
        return payload

    async def get_draft_file(self, path: str) -> dict[str, object]:
        draft = await self._draft.get_draft()
        item = next((entry for entry in draft.files if entry.path == path), None)
        if item is None:
            raise _path_missing(path, draft.base_version)
        content: str | None = None
        if item.blob_md5 is not None:
            raw = await self._release.blob_content(item.blob_md5)
            content = raw.decode("utf-8", errors="replace")
        return {
            "path": item.path,
            "action": item.action,
            "md5": item.blob_md5,
            "size": item.size,
            "content": content,
            "updated_at": item.updated_at,
        }

    async def list_submissions(
        self,
        *,
        status: str | None = "pending",
        staged: bool | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> dict[str, object]:
        size = normalize_limit(limit)
        if status is not None and status not in SUBMISSION_STATUSES:
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS,
                "status 不合法",
                details={"field": "status", "value": status},
            )

        def read(conn: sqlite3.Connection) -> tuple[list[str], str | None, int, int]:
            clauses: list[str] = []
            params: list[object] = []
            if status is not None:
                clauses.append("status = ?")
                params.append(status)
            if staged is True:
                clauses.append("staged_at IS NOT NULL AND published_version IS NULL")
            elif staged is False:
                clauses.append("staged_at IS NULL")
            count_clause = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            count = conn.execute(
                "SELECT COUNT(*) FROM kb_submission" + count_clause, tuple(params)
            ).fetchone()
            if cursor is not None:
                anchor = conn.execute(
                    "SELECT created_at FROM kb_submission WHERE submission_id = ?", (cursor,)
                ).fetchone()
                if anchor is None:
                    raise CogLinkError(
                        ErrorCode.E_INVALID_PARAMS,
                        "cursor 不是已存在的提交",
                        details={"field": "cursor"},
                    )
                clauses.append("(created_at < ? OR (created_at = ? AND submission_id < ?))")
                params.extend([anchor["created_at"], anchor["created_at"], cursor])
            clause = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = conn.execute(
                "SELECT submission_id FROM kb_submission"
                f"{clause} ORDER BY created_at DESC, submission_id DESC LIMIT ?",
                (*params, size + 1),
            ).fetchall()
            ids = [str(row["submission_id"]) for row in rows]
            page = ids[:size]
            next_cursor = page[-1] if len(ids) > size else None
            pending = conn.execute(
                "SELECT COUNT(*) FROM kb_submission WHERE status = 'pending'"
            ).fetchone()
            return (
                page,
                next_cursor,
                0 if pending is None else int(pending[0]),
                0 if count is None else int(count[0]),
            )

        ids, next_cursor, pending_total, total = await self._knowledge.transaction(read)
        submissions: list[dict[str, object]] = []
        for submission_id in ids:
            submissions.append((await self._submissions.get(submission_id)).to_wire())
        return {
            "submissions": submissions,
            "total": total,
            "next_cursor": next_cursor,
            "pending_total": pending_total,
            "limit": size,
        }

    async def get_submission(self, submission_id: str) -> dict[str, object]:
        return (await self._submissions.get(submission_id)).to_wire()

    async def list_nodes(self) -> dict[str, object]:
        latest = await self._latest_version()
        rows = await self._knowledge.fetch_all(
            "SELECT n.node_id, n.name, n.enabled, n.created_at,"
            " a.applied_version, a.last_status, a.last_check_at, a.last_sync_at,"
            " a.last_error_code"
            " FROM kb_node AS n LEFT JOIN kb_node_applied AS a ON a.node_id = n.node_id"
            " ORDER BY n.created_at, n.node_id"
        )
        nodes = [_node_row_wire(row, latest_version=latest) for row in rows]
        return {"nodes": nodes, "total": len(nodes), "latest_version": latest}

    async def get_node(self, node_id: str) -> dict[str, object]:
        row = await self._knowledge.fetch_one(
            "SELECT node_id, name, enabled, created_at FROM kb_node WHERE node_id = ?",
            (node_id,),
        )
        if row is None:
            raise CogLinkError(
                ErrorCode.E_NOT_FOUND,
                "知识库节点不存在",
                details={"node_id": node_id},
            )
        status = await self._sync.status(node_id)
        events = await self._knowledge.fetch_all(
            "SELECT event_id, kind, from_version, to_version, mode, status, error_code,"
            " bytes, duration_ms, request_id, created_at FROM kb_sync_event"
            " WHERE node_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 50",
            (node_id,),
        )
        return {
            "node": {
                "node_id": str(row["node_id"]),
                "name": str(row["name"]),
                "enabled": int(row["enabled"]) == 1,
                "created_at": str(row["created_at"]),
            },
            "status": status.to_wire(),
            "events": [
                {
                    "event_id": str(event["event_id"]),
                    "kind": str(event["kind"]),
                    "from_version": event["from_version"],
                    "to_version": event["to_version"],
                    "mode": event["mode"],
                    "status": str(event["status"]),
                    "error_code": event["error_code"],
                    "bytes": event["bytes"],
                    "duration_ms": event["duration_ms"],
                    "request_id": str(event["request_id"]),
                    "created_at": str(event["created_at"]),
                }
                for event in events
            ],
        }

    # ------------------------------------------------------------------ 写

    async def put_draft_file(
        self,
        path: str,
        *,
        content: bytes,
        expected_revision: int,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
    ) -> dict[str, object]:
        async def audit(draft: Draft) -> None:
            await self._audit.record(
                action=ACTION_KB_DRAFT_PUT,
                actor=actor,
                request_id=request_id,
                ip=ip,
                result="ok",
                resource_id=path,
                resource_type=RESOURCE_KB_DRAFT,
                detail={"reason": "manual_edit", "revision": draft.revision},
            )

        try:
            draft = await self._draft.put_file(
                path=path,
                content=content,
                expected_revision=expected_revision,
                updated_by=_actor_id(actor),
                before_commit=audit,
            )
        except CogLinkError as exc:
            await self._audit_error(
                ACTION_KB_DRAFT_PUT, actor, request_id, ip, path, RESOURCE_KB_DRAFT, exc
            )
            raise
        return draft.to_wire()

    async def delete_draft_file(
        self,
        path: str,
        *,
        expected_revision: int,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
    ) -> dict[str, object]:
        async def audit(draft: Draft) -> None:
            await self._audit.record(
                action=ACTION_KB_DRAFT_DELETE,
                actor=actor,
                request_id=request_id,
                ip=ip,
                result="ok",
                resource_id=path,
                resource_type=RESOURCE_KB_DRAFT,
                detail={"reason": "manual_delete", "revision": draft.revision},
            )

        try:
            draft = await self._draft.delete_file(
                path=path,
                expected_revision=expected_revision,
                updated_by=_actor_id(actor),
                before_commit=audit,
            )
        except CogLinkError as exc:
            await self._audit_error(
                ACTION_KB_DRAFT_DELETE, actor, request_id, ip, path, RESOURCE_KB_DRAFT, exc
            )
            raise
        return draft.to_wire()

    async def publish(
        self,
        *,
        summary: str,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
        expected_revision: int | None = None,
    ) -> dict[str, object]:
        async def audit(record: ReleaseRecord) -> None:
            await self._audit.record(
                action=ACTION_KB_RELEASE,
                actor=actor,
                request_id=request_id,
                ip=ip,
                result="ok",
                resource_id=record.version,
                resource_type=RESOURCE_KB_RELEASE,
                detail={
                    "reason": "manual_publish",
                    "version": record.version,
                    "summary": summary,
                    "file_count": record.file_count,
                },
            )

        try:
            record = await self._release.publish(
                summary=summary,
                created_by=_actor_id(actor),
                expected_revision=expected_revision,
                before_commit=audit,
            )
        except CogLinkError as exc:
            await self._audit_error(
                ACTION_KB_RELEASE, actor, request_id, ip, None, RESOURCE_KB_RELEASE, exc
            )
            raise
        return _release_wire(record)

    async def review(
        self,
        submission_id: str,
        *,
        status: str,
        comment: str | None,
        stage: bool = False,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
    ) -> dict[str, object]:
        async def audit(submission: Submission) -> None:
            await self._audit.record(
                action=ACTION_KB_REVIEW,
                actor=actor,
                request_id=request_id,
                ip=ip,
                result="ok",
                resource_id=submission.submission_id,
                resource_type=RESOURCE_KB_SUBMISSION,
                detail={
                    "reason": "submission_review",
                    "status": status,
                    "stage": stage,
                },
            )

        try:
            submission = await self._submissions.review(
                submission_id,
                status=status,
                comment=comment,
                reviewed_by=_actor_id(actor),
                before_commit=audit,
            )
        except CogLinkError as exc:
            await self._audit_error(
                ACTION_KB_REVIEW,
                actor,
                request_id,
                ip,
                submission_id,
                RESOURCE_KB_SUBMISSION,
                exc,
            )
            raise

        payload = submission.to_wire()
        if not (stage and status == "accepted"):
            return payload

        async def stage_audit(draft: Draft) -> None:
            await self._audit.record(
                action=ACTION_KB_APPLY,
                actor=actor,
                request_id=request_id,
                ip=ip,
                result="ok",
                resource_id=submission_id,
                resource_type=RESOURCE_KB_SUBMISSION,
                detail={"reason": "review_stage", "revision": draft.revision},
            )

        # 审核与“并入待发布”是两笔事务：审核成功后即使 apply 失败，提交仍是 accepted；
        # 这里把失败作为**回执字段**返回（HTTP 200），不再追加一条 review error 审计，
        # 避免同一次操作出现 review ok + review error 两条互相矛盾。
        try:
            draft = await self._submissions.apply_to_draft(
                submission_id,
                expected_revision=None,
                updated_by=_actor_id(actor),
                before_commit=stage_audit,
            )
        except CogLinkError as exc:
            await self._audit_error(
                ACTION_KB_APPLY,
                actor,
                request_id,
                ip,
                submission_id,
                RESOURCE_KB_SUBMISSION,
                exc,
            )
            payload["staged"] = False
            payload["stage_error"] = {
                "code": str(exc.code),
                "message": exc.message,
                "hint": exc.hint,
            }
            return payload
        except Exception:
            internal = CogLinkError(
                ErrorCode.E_INTERNAL,
                "审核已通过，但加入待发布时发生内部错误",
                hint="稍后在提交详情重试“加入待发布”；若持续失败请查 center 日志",
            )
            await self._audit_error(
                ACTION_KB_APPLY,
                actor,
                request_id,
                ip,
                submission_id,
                RESOURCE_KB_SUBMISSION,
                internal,
            )
            payload["staged"] = False
            payload["stage_error"] = {
                "code": str(internal.code),
                "message": internal.message,
                "hint": internal.hint,
            }
            return payload

        refreshed = await self._submissions.get(submission_id)
        payload.update(refreshed.to_wire())
        payload["staged"] = True
        payload["draft_revision"] = draft.revision
        return payload

    async def apply_to_draft(
        self,
        submission_id: str,
        *,
        expected_revision: int | None,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
    ) -> dict[str, object]:
        async def audit(draft: Draft) -> None:
            await self._audit.record(
                action=ACTION_KB_APPLY,
                actor=actor,
                request_id=request_id,
                ip=ip,
                result="ok",
                resource_id=submission_id,
                resource_type=RESOURCE_KB_SUBMISSION,
                detail={"reason": "apply_to_draft", "revision": draft.revision},
            )

        try:
            draft = await self._submissions.apply_to_draft(
                submission_id,
                expected_revision=expected_revision,
                updated_by=_actor_id(actor),
                before_commit=audit,
            )
        except CogLinkError as exc:
            await self._audit_error(
                ACTION_KB_APPLY,
                actor,
                request_id,
                ip,
                submission_id,
                RESOURCE_KB_SUBMISSION,
                exc,
            )
            raise
        return draft.to_wire()

    async def create_node(
        self,
        *,
        name: str,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
    ) -> dict[str, object]:
        """一次生成 `node_id`，同时写 forward.principal 与 knowledge.kb_node。

        两个库不能共享事务，所以顺序是「forward 先、knowledge 后」；knowledge 失败时
        把刚写入的 principal **删除**作为补偿，绝不留一个「HTTP 能认证、知识库却没有节点」
        的半身份。审计绑定在**最后一笔**业务写（knowledge）的事务里：审计写失败时
        knowledge 回滚，再补偿删除 forward 侧，整笔操作不留下成功痕迹。
        """
        node_id = new_ulid()
        token = generate_secret()
        sealed = hash_secret(token)
        created_at = utc_now_rfc3339()

        def write_principal(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO principal (principal_id, role, entity_id, secret_hash, enabled,"
                " created_at) VALUES (?, 'client', ?, ?, 1, ?)",
                (new_ulid(), node_id, sealed, created_at),
            )

        def write_node(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO kb_node (node_id, name, enabled, created_at) VALUES (?, ?, 1, ?)",
                (node_id, name, created_at),
            )

        async def audit(_: None) -> None:
            await self._audit.record(
                action=ACTION_KB_NODE_CREATE,
                actor=actor,
                request_id=request_id,
                ip=ip,
                result="ok",
                resource_id=node_id,
                resource_type=RESOURCE_KB_NODE,
                detail={"reason": "node_create", "name": name},
            )

        try:
            await self._forward.transaction(write_principal)
        except Exception:
            await self._audit.record(
                action=ACTION_KB_NODE_CREATE,
                actor=actor,
                request_id=request_id,
                ip=ip,
                result="error",
                resource_id=None,
                resource_type=RESOURCE_KB_NODE,
                detail={"reason": "node_create_failed", "name": name},
                error_code=str(ErrorCode.E_INTERNAL),
            )
            raise

        try:
            await self._knowledge.transaction(write_node, before_commit=audit)
        except Exception:
            # 第二个库失败（含审计写失败）：用补偿删除回滚 forward 侧的刚写入行。
            await self._forward.execute(
                "DELETE FROM principal WHERE role = 'client' AND entity_id = ?",
                (node_id,),
            )
            await self._audit.record(
                action=ACTION_KB_NODE_CREATE,
                actor=actor,
                request_id=request_id,
                ip=ip,
                result="error",
                resource_id=None,
                resource_type=RESOURCE_KB_NODE,
                detail={"reason": "node_create_failed", "name": name},
                error_code=str(ErrorCode.E_INTERNAL),
            )
            raise

        return {
            "node_id": node_id,
            "name": name,
            "enabled": True,
            "created_at": created_at,
            "client_token": token.reveal(),
        }

    async def delete_node(
        self,
        node_id: str,
        *,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
    ) -> dict[str, object]:
        row = await self._knowledge.fetch_one(
            "SELECT node_id FROM kb_node WHERE node_id = ?", (node_id,)
        )
        if row is None:
            raise CogLinkError(
                ErrorCode.E_NOT_FOUND,
                "知识库节点不存在",
                details={"node_id": node_id},
            )

        def disable_principal(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE principal SET enabled = 0 WHERE role = 'client' AND entity_id = ?",
                (node_id,),
            )

        def disable_node(conn: sqlite3.Connection) -> None:
            conn.execute("UPDATE kb_node SET enabled = 0 WHERE node_id = ?", (node_id,))

        disconnected = False

        async def audit(_: None) -> None:
            nonlocal disconnected
            disconnected = await self._registry.disconnect(node_id, reason="node_disabled")
            await self._audit.record(
                action=ACTION_KB_NODE_DISABLE,
                actor=actor,
                request_id=request_id,
                ip=ip,
                result="ok",
                resource_id=node_id,
                resource_type=RESOURCE_KB_NODE,
                detail={
                    "reason": "node_disable",
                    "client_token_revoked": True,
                    "ws_disconnected": disconnected,
                },
            )

        try:
            await self._forward.transaction(disable_principal)
        except Exception:
            await self._audit.record(
                action=ACTION_KB_NODE_DISABLE,
                actor=actor,
                request_id=request_id,
                ip=ip,
                result="error",
                resource_id=node_id,
                resource_type=RESOURCE_KB_NODE,
                detail={"reason": "node_disable_failed"},
                error_code=str(ErrorCode.E_INTERNAL),
            )
            raise

        try:
            # 审计与 knowledge 侧禁用同事务；失败时回滚并恢复 forward 侧。
            await self._knowledge.transaction(disable_node, before_commit=audit)
        except Exception:
            await self._forward.execute(
                "UPDATE principal SET enabled = 1 WHERE role = 'client' AND entity_id = ?",
                (node_id,),
            )
            await self._audit.record(
                action=ACTION_KB_NODE_DISABLE,
                actor=actor,
                request_id=request_id,
                ip=ip,
                result="error",
                resource_id=node_id,
                resource_type=RESOURCE_KB_NODE,
                detail={"reason": "node_disable_failed"},
                error_code=str(ErrorCode.E_INTERNAL),
            )
            raise

        return {
            "node_id": node_id,
            "enabled": False,
            "client_token_revoked": True,
            "ws_disconnected": disconnected,
        }

    # ---------------------------------------------------------- R22 客户端管理

    async def list_clients(
        self, *, limit: int | None = None, cursor: str | None = None
    ) -> dict[str, object]:
        """合并 forward 身份、knowledge 节点、分发状态与在线连接。

        以 `principal(role='client')` 为主表排序；只有 `kb_node` 没有 principal 的
        孤儿节点也列出来（`has_principal=false`），方便管理员发现历史遗留。
        """
        latest = await self._latest_version()
        principals = await self._forward.fetch_all(
            "SELECT entity_id, name, enabled, client_version, created_at, last_seen_at"
            " FROM principal WHERE role = 'client'"
            " ORDER BY created_at DESC, entity_id"
        )
        nodes = await self._knowledge.fetch_all(
            "SELECT node_id, name, enabled, created_at FROM kb_node"
        )
        applied = await self._knowledge.fetch_all(
            "SELECT node_id, applied_version, last_status, last_check_at, last_sync_at,"
            " last_error_code FROM kb_node_applied"
        )
        principal_map = {str(row["entity_id"]): row for row in principals}
        node_map = {str(row["node_id"]): row for row in nodes}
        applied_map = {str(row["node_id"]): row for row in applied}

        # 列表以 principal 为“客户端”的唯一来源；只有 kb_node 没有 principal 的历史行
        # 不是可登录的客户端，不在这里展示（旧“分发状态”页仍可看到它）。
        ordered: list[str] = [str(row["entity_id"]) for row in principals]

        clients: list[dict[str, object]] = []
        for node_id in ordered:
            principal = principal_map.get(node_id)
            node = node_map.get(node_id)
            status = applied_map.get(node_id)
            principal_enabled = principal is not None and int(principal["enabled"]) == 1
            node_enabled = node is not None and int(node["enabled"]) == 1
            if principal is not None and node is not None:
                enabled = principal_enabled and node_enabled
            elif principal is not None:
                enabled = principal_enabled
            elif node is not None:
                enabled = node_enabled
            else:  # pragma: no cover - ordered 来自两张表
                enabled = False

            applied_version = (
                None if status is None else cast(str | None, status["applied_version"])
            )
            update_available = latest is not None and (
                applied_version is None or version_key(latest) > version_key(applied_version)
            )
            clients.append(
                {
                    "node_id": node_id,
                    "name": (
                        str(node["name"])
                        if node is not None
                        else (None if principal is None else principal["name"])
                    ),
                    "enabled": enabled,
                    "principal_enabled": principal_enabled,
                    "node_enabled": node_enabled,
                    "has_principal": principal is not None,
                    "has_node": node is not None,
                    "online": self._registry.has_role_connection(
                        node_id, role=WsRole.CLIENT
                    ),
                    "client_version": (
                        None if principal is None else principal["client_version"]
                    ),
                    "last_seen_at": (
                        None if principal is None else principal["last_seen_at"]
                    ),
                    "created_at": (
                        str(principal["created_at"])
                        if principal is not None
                        else str(node["created_at"])  # type: ignore[index]
                    ),
                    "applied_version": applied_version,
                    "latest_version": latest,
                    "update_available": update_available,
                    "last_status": None if status is None else status["last_status"],
                    "last_check_at": (
                        None if status is None else status["last_check_at"]
                    ),
                    "last_sync_at": None if status is None else status["last_sync_at"],
                    "last_error_code": (
                        None if status is None else status["last_error_code"]
                    ),
                }
            )
        total = len(clients)
        if limit is not None or cursor is not None:
            size = normalize_limit(limit)
            start = 0
            if cursor is not None:
                ids = [str(item["node_id"]) for item in clients]
                try:
                    start = ids.index(cursor) + 1
                except ValueError as exc:
                    raise CogLinkError(
                        ErrorCode.E_INVALID_PARAMS,
                        "cursor 不是已存在的客户端",
                        details={"field": "cursor"},
                    ) from exc
            page = clients[start : start + size + 1]
            has_more = len(page) > size
            return {
                "clients": page[:size],
                "total": total,
                "limit": size,
                "next_cursor": str(page[size - 1]["node_id"]) if has_more else None,
                "latest_version": latest,
            }
        return {"clients": clients, "total": total, "latest_version": latest}

    async def get_client(self, node_id: str) -> dict[str, object]:
        listing = await self.list_clients()
        item = next(
            (
                entry
                for entry in cast(list[dict[str, object]], listing["clients"])
                if entry["node_id"] == node_id
            ),
            None,
        )
        if item is None:
            raise CogLinkError(
                ErrorCode.E_NOT_FOUND,
                "客户端不存在",
                details={"node_id": node_id},
            )
        status = await self._sync.status(node_id)
        events = await self._knowledge.fetch_all(
            "SELECT event_id, kind, from_version, to_version, mode, status, error_code,"
            " bytes, duration_ms, request_id, created_at FROM kb_sync_event"
            " WHERE node_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 50",
            (node_id,),
        )
        return {
            "client": item,
            "status": status.to_wire(),
            "events": [
                {
                    "event_id": str(event["event_id"]),
                    "kind": str(event["kind"]),
                    "from_version": event["from_version"],
                    "to_version": event["to_version"],
                    "mode": event["mode"],
                    "status": str(event["status"]),
                    "error_code": event["error_code"],
                    "bytes": event["bytes"],
                    "duration_ms": event["duration_ms"],
                    "request_id": str(event["request_id"]),
                    "created_at": str(event["created_at"]),
                }
                for event in events
            ],
        }

    async def create_client(
        self,
        *,
        name: str,
        ttl_hours: int,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
    ) -> dict[str, object]:
        """签发一次性激活码；不直接生成 token，终端兑换后才得到 node_id + token。"""
        normalized = name.strip()
        if not normalized:
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS, "name 不能为空", details={"field": "name"}
            )
        code = f"client_enroll-{secrets.token_hex(16)}"
        enroll_id = new_ulid()
        created_at = utc_now_rfc3339()
        expires_at = to_rfc3339(utc_now() + timedelta(hours=ttl_hours))

        def write(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO client_enroll_token"
                " (enroll_id, name, token_hash, created_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (enroll_id, normalized, hash_secret(code), created_at, expires_at),
            )

        async def audit(_: None) -> None:
            await self._audit.record(
                action=ACTION_CLIENT_CREATE,
                actor=actor,
                request_id=request_id,
                ip=ip,
                result="ok",
                resource_id=enroll_id,
                resource_type=RESOURCE_CLIENT,
                detail={
                    "reason": "client_enroll_create",
                    "name": normalized,
                    "expires_at": expires_at,
                    "ttl_hours": ttl_hours,
                },
            )

        await self._forward.transaction(write, before_commit=audit)
        return {
            "code": code,
            "name": normalized,
            "expires_at": expires_at,
            "ttl_hours": ttl_hours,
        }

    async def update_client(
        self,
        node_id: str,
        *,
        name: str | None,
        enabled: bool | None,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
    ) -> dict[str, object]:
        principal = await self._forward.fetch_one(
            "SELECT entity_id, name, enabled FROM principal"
            " WHERE role = 'client' AND entity_id = ?",
            (node_id,),
        )
        node = await self._knowledge.fetch_one(
            "SELECT node_id, name, enabled FROM kb_node WHERE node_id = ?", (node_id,)
        )
        if principal is None:
            raise CogLinkError(
                ErrorCode.E_NOT_FOUND,
                "客户端身份不存在",
                hint="只有 kb_node 没有 principal 的孤儿节点请用删除清理",
                details={"node_id": node_id, "has_node": node is not None},
            )

        new_name = None if name is None else name.strip()
        if new_name is not None and not new_name:
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS, "name 不能为空", details={"field": "name"}
            )
        old_principal_name = principal["name"]
        old_principal_enabled = int(principal["enabled"])
        old_node_name = None if node is None else str(node["name"])
        old_node_enabled = None if node is None else int(node["enabled"])

        def update_principal(conn: sqlite3.Connection) -> None:
            if new_name is not None:
                conn.execute(
                    "UPDATE principal SET name = ? WHERE role = 'client' AND entity_id = ?",
                    (new_name, node_id),
                )
            if enabled is not None:
                conn.execute(
                    "UPDATE principal SET enabled = ?"
                    " WHERE role = 'client' AND entity_id = ?",
                    (1 if enabled else 0, node_id),
                )

        def update_node(conn: sqlite3.Connection) -> None:
            if new_name is not None:
                conn.execute("UPDATE kb_node SET name = ? WHERE node_id = ?", (new_name, node_id))
            if enabled is not None:
                conn.execute(
                    "UPDATE kb_node SET enabled = ? WHERE node_id = ?",
                    (1 if enabled else 0, node_id),
                )

        async def audit(_: None) -> None:
            await self._audit.record(
                action=ACTION_CLIENT_UPDATE,
                actor=actor,
                request_id=request_id,
                ip=ip,
                result="ok",
                resource_id=node_id,
                resource_type=RESOURCE_CLIENT,
                detail={
                    "reason": "client_update",
                    "name": new_name,
                    "enabled": enabled,
                },
            )

        try:
            if node is None:
                # 半残状态：只有 principal，没有 kb_node；仍然允许改名/启停。
                await self._forward.transaction(update_principal, before_commit=audit)
            else:
                await self._forward.transaction(update_principal)
                try:
                    await self._knowledge.transaction(update_node, before_commit=audit)
                except Exception:
                    # 第二个库失败：把 forward 侧恢复到旧值。
                    await self._forward.execute(
                        "UPDATE principal SET name = ?, enabled = ?"
                        " WHERE role = 'client' AND entity_id = ?",
                        (old_principal_name, old_principal_enabled, node_id),
                    )
                    raise
        except Exception as exc:
            await self._audit_error(
                ACTION_CLIENT_UPDATE,
                actor,
                request_id,
                ip,
                node_id,
                RESOURCE_CLIENT,
                CogLinkError(ErrorCode.E_INTERNAL, "更新客户端失败"),
            )
            raise exc

        disconnected = False
        if enabled is False:
            disconnected = await self._registry.disconnect(
                node_id, reason="client_disabled"
            )
        payload = await self.get_client(node_id)
        payload["ws_disconnected"] = disconnected
        # 保留旧值供审计/调用方比对，至少让“改了什么”可回溯。
        payload["previous"] = {
            "name": old_node_name if old_node_name is not None else old_principal_name,
            "enabled": bool(
                old_node_enabled if old_node_enabled is not None else old_principal_enabled
            ),
        }
        return payload

    async def delete_client(
        self,
        node_id: str,
        *,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
    ) -> dict[str, object]:
        """删除 client 身份与知识库节点：撤销 token、断 WS、从列表移除。

        `kb_submission` / `kb_sync_event` 是历史记录，不删；删 `principal` 与
        `kb_node`（`kb_node_applied` 级联清掉）。`config-client` 由 center.yaml
        管理，拒绝删除并提示改配置。
        """
        principal = await self._forward.fetch_one(
            "SELECT principal_id, entity_id FROM principal"
            " WHERE role = 'client' AND entity_id = ?",
            (node_id,),
        )
        node = await self._knowledge.fetch_one(
            "SELECT node_id FROM kb_node WHERE node_id = ?", (node_id,)
        )
        if principal is None and node is None:
            raise CogLinkError(
                ErrorCode.E_NOT_FOUND, "客户端不存在", details={"node_id": node_id}
            )

        async def audit(_: None) -> None:
            await self._audit.record(
                action=ACTION_CLIENT_DELETE,
                actor=actor,
                request_id=request_id,
                ip=ip,
                result="ok",
                resource_id=node_id,
                resource_type=RESOURCE_CLIENT,
                detail={
                    "reason": "client_delete",
                    "had_principal": principal is not None,
                    "had_node": node is not None,
                },
            )

        if principal is not None:
            if str(principal["principal_id"]) == "config-client":
                raise CogLinkError(
                    ErrorCode.E_CONFLICT,
                    "config-client 由 center.yaml 的 tokens.client 管理，不能删除",
                    hint="从 center.yaml 删除 tokens.client 后重启，或改用登记码创建的 client",
                    details={"node_id": node_id, "principal_id": "config-client"},
                )

            def drop_principal(conn: sqlite3.Connection) -> None:
                conn.execute(
                    "DELETE FROM principal WHERE role = 'client' AND entity_id = ?",
                    (node_id,),
                )

            await self._forward.transaction(drop_principal, before_commit=audit)
        else:

            def drop_orphan_node(conn: sqlite3.Connection) -> None:
                conn.execute("DELETE FROM kb_node WHERE node_id = ?", (node_id,))

            await self._knowledge.transaction(drop_orphan_node, before_commit=audit)

        if node is not None and principal is not None:
            try:
                # 真正的删除：kb_node_applied 由外键级联清理；提交/同步事件历史保留。
                await self._knowledge.execute(
                    "DELETE FROM kb_node WHERE node_id = ?", (node_id,)
                )
            except Exception:  # noqa: BLE001 - 身份已删；节点删除失败只影响旧页面展示
                logger.warning("删除客户端后删除 kb_node 失败", node_id=node_id)

        disconnected = await self._registry.disconnect(node_id, reason="client_deleted")
        return {
            "node_id": node_id,
            "deleted": True,
            "ws_disconnected": disconnected,
        }

    # -------------------------------------------------------------- 内部

    async def _latest_version(self) -> str | None:
        record = await self._release.latest()
        return None if record is None else record.version

    async def _resolve_version(self, version: str | None) -> str:
        if version is not None:
            return version
        latest = await self._latest_version()
        if latest is None:
            raise CogLinkError(
                ErrorCode.E_KB_VERSION_NOT_FOUND,
                "尚无已发布的知识库版本",
                details={"version": None},
            )
        return latest

    async def _audit_error(
        self,
        action: str,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
        resource_id: str | None,
        resource_type: str,
        error: CogLinkError,
    ) -> None:
        await self._audit.record(
            action=action,
            actor=actor,
            request_id=request_id,
            ip=ip,
            result="error",
            resource_id=resource_id,
            resource_type=resource_type,
            detail={"reason": "business_error"},
            error_code=str(error.code),
        )


def _path_missing(path: str, version: str | None) -> CogLinkError:
    return CogLinkError(
        ErrorCode.E_KB_PATH_MISSING,
        "该版本或草稿里没有这个路径",
        hint="先确认路径与 version；路径必须与清单里的写法完全一致",
        details={"path": path, "version": version},
    )


# ------------------------------------------------------------------ HTTP 路由


def _required_revision(body: Mapping[str, object], query_value: int | None) -> int:
    if "expected_revision" in body:
        return _required_int(body, "expected_revision")
    value = _optional_int_query(query_value, field="expected_revision")
    if value is None:
        raise CogLinkError(
            ErrorCode.E_INVALID_PARAMS,
            "必须提供 expected_revision",
            details={"field": "expected_revision"},
        )
    return value


async def _optional_json(request: Request) -> dict[str, object]:
    raw = await request.body()
    if not raw:
        return {}
    return await read_json_object(request)


def build_admin_kb_router(
    gate: AdminGate,
    service: AdminKbService,
    store: IdempotencyStore,
) -> APIRouter:
    """挂 19 条路由；写操作的成功/失败审计在 service，403 审计在 gate。"""
    router = APIRouter()

    # -------------------------------------------------------------- 只读

    @router.get(ADMIN_KB_RELEASES_PATH)
    async def list_releases(
        request: Request, limit: int | None = None, cursor: str | None = None
    ) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            await gate.require(request, ALL_ADMIN_ROLES, action="admin.kb.releases.list")
            payload = await service.list_releases(limit=limit, cursor=cursor)
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(ADMIN_KB_RELEASE_DETAIL_PATH)
    async def get_release(version: str, request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            await gate.require(
                request, ALL_ADMIN_ROLES, action="admin.kb.release.view", resource_id=version
            )
            payload = await service.get_release(version)
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(ADMIN_KB_RELEASE_DIFF_PATH)
    async def diff_version(
        version: str,
        request: Request,
        from_: str = Query(..., alias="from"),
    ) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            await gate.require(
                request, ALL_ADMIN_ROLES, action="admin.kb.release.diff", resource_id=version
            )
            payload = await service.diff(version, from_)
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(ADMIN_KB_DOCUMENTS_PATH)
    async def list_documents(
        request: Request,
        version: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            await gate.require(request, ALL_ADMIN_ROLES, action="admin.kb.documents.list")
            payload = await service.list_documents(version=version, limit=limit, cursor=cursor)
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(ADMIN_KB_DOCUMENT_DETAIL_PATH)
    async def get_document(path: str, request: Request, version: str | None = None) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            await gate.require(
                request, ALL_ADMIN_ROLES, action="admin.kb.document.view", resource_id=path
            )
            payload = await service.get_document(path=path, version=version)
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(ADMIN_KB_SEARCH_PATH)
    async def search(
        request: Request,
        q: str = Query(..., min_length=1, max_length=200),
        scope: str = "release",
        version: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            roles = OPERATOR_ROLES if scope == "draft" else ALL_ADMIN_ROLES
            await gate.require(request, roles, action="admin.kb.search")
            payload = await service.search(
                query=q, scope=scope, version=version, limit=limit, cursor=cursor
            )
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(ADMIN_KB_DRAFT_PATH)
    async def get_draft(
        request: Request, limit: int | None = None, cursor: str | None = None
    ) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            # 注 9：viewer 不可读草稿；operator/admin 可读。
            await gate.require(request, OPERATOR_ROLES, action="admin.kb.draft.view")
            payload = await service.get_draft(limit=limit, cursor=cursor)
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(ADMIN_KB_DRAFT_FILE_PATH)
    async def get_draft_file(path: str, request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            await gate.require(
                request, OPERATOR_ROLES, action="admin.kb.draft.view", resource_id=path
            )
            payload = await service.get_draft_file(path)
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(ADMIN_KB_SUBMISSIONS_PATH)
    async def list_submissions(
        request: Request,
        status: str | None = "pending",
        staged: bool | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            await gate.require(request, ALL_ADMIN_ROLES, action="admin.kb.submissions.list")
            payload = await service.list_submissions(
                status=None if status == "all" else status,
                staged=staged,
                limit=limit,
                cursor=cursor,
            )
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(ADMIN_KB_SUBMISSION_DETAIL_PATH)
    async def get_submission(id: str, request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            await gate.require(
                request, ALL_ADMIN_ROLES, action="admin.kb.submission.view", resource_id=id
            )
            payload = await service.get_submission(id)
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(ADMIN_KB_NODES_PATH)
    async def list_nodes(request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            await gate.require(request, ALL_ADMIN_ROLES, action="admin.kb.nodes.list")
            payload = await service.list_nodes()
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(ADMIN_KB_NODE_DETAIL_PATH)
    async def get_node(node_id: str, request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            await gate.require(
                request, ALL_ADMIN_ROLES, action="admin.kb.node.view", resource_id=node_id
            )
            payload = await service.get_node(node_id)
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    # -------------------------------------------------------------- 写

    @router.put(ADMIN_KB_DRAFT_FILE_PATH)
    async def put_draft_file(path: str, request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            actor = await gate.require(
                request, ADMIN_ROLES, action=ACTION_KB_DRAFT_PUT, resource_id=path
            )
            validate_relative_path(path)
            body = await read_json_object(request)
            parsed = DraftFilePutRequest.model_validate(body)
            payload = await service.put_draft_file(
                path,
                content=_content_from_request(parsed),
                expected_revision=parsed.expected_revision,
                actor=actor,
                request_id=request_id,
                ip=client_ip(request),
            )
            return json_response(payload, status_code=200, request_id=request_id)
        except ValidationError as exc:
            return error_response(params_error(exc), request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.delete(ADMIN_KB_DRAFT_FILE_PATH)
    async def delete_draft_file(
        path: str,
        request: Request,
        expected_revision: int | None = None,
    ) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            actor = await gate.require(
                request, ADMIN_ROLES, action=ACTION_KB_DRAFT_DELETE, resource_id=path
            )
            validate_relative_path(path)
            body = await _optional_json(request)
            raw_revision = body.get("expected_revision", expected_revision)
            parsed = DraftFileDeleteRequest.model_validate({"expected_revision": raw_revision})
            payload = await service.delete_draft_file(
                path,
                expected_revision=parsed.expected_revision,
                actor=actor,
                request_id=request_id,
                ip=client_ip(request),
            )
            return json_response(payload, status_code=200, request_id=request_id)
        except ValidationError as exc:
            return error_response(params_error(exc), request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.post(ADMIN_KB_RELEASES_PATH)
    async def publish(request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            actor = await gate.require(request, ADMIN_ROLES, action=ACTION_KB_RELEASE)
            body = await _optional_json(request)
            replay = await replay_response(
                request, store, scope=SCOPE_KB_RELEASE, body=body, request_id=request_id
            )
            if replay is not None:
                return replay
            summary = _optional_text(body, "summary") or ""
            expected_revision = body.get("expected_revision")
            if expected_revision is not None:
                expected_revision = _required_int(body, "expected_revision")
            payload = await service.publish(
                summary=summary,
                actor=actor,
                request_id=request_id,
                ip=client_ip(request),
                expected_revision=expected_revision,
            )
            await remember_response(
                request,
                store,
                scope=SCOPE_KB_RELEASE,
                body=body,
                status_code=201,
                payload=payload,
            )
            return json_response(payload, status_code=201, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.post(ADMIN_KB_SUBMISSION_REVIEW_PATH)
    async def review(id: str, request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            actor = await gate.require(
                request, OPERATOR_ROLES, action=ACTION_KB_REVIEW, resource_id=id
            )
            body = await read_json_object(request)
            parsed = SubmissionReviewRequest.model_validate(body)
            payload = await service.review(
                id,
                status=parsed.status,
                comment=parsed.comment,
                stage=parsed.stage,
                actor=actor,
                request_id=request_id,
                ip=client_ip(request),
            )
            return json_response(payload, status_code=200, request_id=request_id)
        except ValidationError as exc:
            return error_response(params_error(exc), request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.post(ADMIN_KB_SUBMISSION_APPLY_PATH)
    async def apply_to_draft(id: str, request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            actor = await gate.require(
                request, OPERATOR_ROLES, action=ACTION_KB_APPLY, resource_id=id
            )
            body = await _optional_json(request)
            expected: int | None = None
            if "expected_revision" in body:
                expected = _required_int(body, "expected_revision")
            payload = await service.apply_to_draft(
                id,
                expected_revision=expected,
                actor=actor,
                request_id=request_id,
                ip=client_ip(request),
            )
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.post(ADMIN_KB_NODES_PATH)
    async def create_node(request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            actor = await gate.require(request, ADMIN_ROLES, action=ACTION_KB_NODE_CREATE)
            body = await read_json_object(request)
            payload = await service.create_node(
                name=_required_text(body, "name"),
                actor=actor,
                request_id=request_id,
                ip=client_ip(request),
            )
            return json_response(payload, status_code=201, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.delete(ADMIN_KB_NODE_DETAIL_PATH)
    async def delete_node(node_id: str, request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            actor = await gate.require(
                request, ADMIN_ROLES, action=ACTION_KB_NODE_DISABLE, resource_id=node_id
            )
            payload = await service.delete_node(
                node_id, actor=actor, request_id=request_id, ip=client_ip(request)
            )
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    # ---------------------------------------------------------- R22 客户端管理

    @router.get(ADMIN_CLIENTS_PATH)
    async def list_clients(
        request: Request, limit: int | None = None, cursor: str | None = None
    ) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            await gate.require(request, ALL_ADMIN_ROLES, action="admin.clients.list")
            payload = await service.list_clients(limit=limit, cursor=cursor)
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(ADMIN_CLIENT_DETAIL_PATH)
    async def get_client(node_id: str, request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            await gate.require(
                request, ALL_ADMIN_ROLES, action="admin.client.view", resource_id=node_id
            )
            payload = await service.get_client(node_id)
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.post(ADMIN_CLIENTS_PATH)
    async def create_client(request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            actor = await gate.require(request, ADMIN_ROLES, action=ACTION_CLIENT_CREATE)
            body = await read_json_object(request)
            parsed = ClientCreateRequest.model_validate(body)
            payload = await service.create_client(
                name=parsed.name,
                ttl_hours=parsed.ttl_hours,
                actor=actor,
                request_id=request_id,
                ip=client_ip(request),
            )
            return json_response(payload, status_code=201, request_id=request_id)
        except ValidationError as exc:
            return error_response(params_error(exc), request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.put(ADMIN_CLIENT_DETAIL_PATH)
    async def update_client(node_id: str, request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            actor = await gate.require(
                request, ADMIN_ROLES, action=ACTION_CLIENT_UPDATE, resource_id=node_id
            )
            body = await read_json_object(request)
            parsed = ClientUpdateRequest.model_validate(body)
            payload = await service.update_client(
                node_id,
                name=parsed.name,
                enabled=parsed.enabled,
                actor=actor,
                request_id=request_id,
                ip=client_ip(request),
            )
            return json_response(payload, status_code=200, request_id=request_id)
        except ValidationError as exc:
            return error_response(params_error(exc), request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.delete(ADMIN_CLIENT_DETAIL_PATH)
    async def delete_client(node_id: str, request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            actor = await gate.require(
                request, ADMIN_ROLES, action=ACTION_CLIENT_DELETE, resource_id=node_id
            )
            payload = await service.delete_client(
                node_id, actor=actor, request_id=request_id, ip=client_ip(request)
            )
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    return router
