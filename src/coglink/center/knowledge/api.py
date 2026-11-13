"""`/api/v1/kb/*` 同步 API（P3-04；`04` §五、`11` §6.1~6.3）。

本批只实现 7 条：
current / manifest / bundle(full) / POST submissions / GET submissions /
GET submissions/{id} / POST nodes/{node_id}/applied。
`GET nodes/{node_id}/status` 是 P3-06 的读取面，路由常量在但本批不注册。

鉴权只用 `client_token`，与 `/ws/v1/client` 注册同一个值。bundle 固定 full 模式：
不写 delta 占位实现，delta 生成与 full 降级留给 P3-05（`specs/R3-P3.md` §1）。
"""

from __future__ import annotations

import base64
import binascii
import io
import json
import zipfile
from collections.abc import Mapping

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import JSONResponse

from coglink.center.http import (
    error_response,
    json_response,
    read_json_object,
    request_id_of,
)
from coglink.center.knowledge.auth import ClientTokenAuthenticator
from coglink.center.knowledge.draft import DraftService
from coglink.center.knowledge.release import (
    FileChange,
    ReleaseManifest,
    ReleaseRecord,
    ReleaseService,
)
from coglink.center.knowledge.submission import (
    SubmissionChange,
    SubmissionService,
)
from coglink.center.knowledge.sync import NodeSyncService
from coglink.common.config import CenterKnowledge
from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.time import utc_now
from coglink.kb.version import parse_version
from coglink.protocol.errors import ErrorCode
from coglink.protocol.routes import (
    KB_BUNDLE_PATH,
    KB_CURRENT_PATH,
    KB_MANIFEST_PATH,
    KB_NODE_APPLIED_PATH,
    KB_SUBMISSION_DETAIL_PATH,
    KB_SUBMISSIONS_PATH,
)

__all__ = ["build_kb_router"]

_JSON_SEPARATORS = (",", ":")
_MIN_CLIENT_MAJOR = 1


def build_kb_router(
    writer: SingleWriter,
    forward_writer: SingleWriter,
    knowledge: CenterKnowledge,
) -> APIRouter:
    """装配 7 条同步路由；路径全部取自 `protocol.routes` 的常量。"""
    release = ReleaseService(writer)
    draft = DraftService(writer, release)
    submissions = SubmissionService(
        writer,
        release,
        draft,
        max_file_bytes=knowledge.max_file_mb * 1024 * 1024,
        max_files=knowledge.max_submission_files,
    )
    sync = NodeSyncService(writer)
    authenticator = ClientTokenAuthenticator(forward_writer)
    router = APIRouter()

    @router.get(KB_CURRENT_PATH)
    async def get_current(request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            await authenticator.authenticate(request.headers.get("authorization"))
            latest = await release.latest()
            if latest is None:
                raise CogLinkError(
                    ErrorCode.E_KB_VERSION_NOT_FOUND,
                    "尚无已发布的知识库版本",
                    details={"version": None},
                )
            return json_response(_release_wire(latest), status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(KB_MANIFEST_PATH)
    async def get_manifest(
        version: str,
        request: Request,
        from_version: str | None = Query(None, alias="from"),
    ) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            await authenticator.authenticate(request.headers.get("authorization"))
            manifest = await release.get_manifest(version)
            if from_version is None:
                return json_response(
                    _full_manifest_wire(manifest), status_code=200, request_id=request_id
                )
            try:
                changes = await release.diff(from_version, version)
            except CogLinkError as exc:
                if exc.code is not ErrorCode.E_KB_VERSION_NOT_FOUND:
                    raise
                payload = _full_manifest_wire(manifest)
                payload["from_version"] = from_version
                payload["reason"] = "base_unavailable"
                return json_response(payload, status_code=200, request_id=request_id)
            return json_response(
                {
                    "from_version": from_version,
                    "to_version": version,
                    "mode": "delta",
                    "manifest_md5": manifest.manifest_md5,
                    "changes": [_change_wire(item) for item in changes],
                },
                status_code=200,
                request_id=request_id,
            )
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(KB_BUNDLE_PATH)
    async def get_bundle(
        version: str,
        request: Request,
        from_version: str | None = Query(None, alias="from"),
    ) -> Response:
        request_id = request_id_of(request)
        try:
            identity = await authenticator.authenticate(request.headers.get("authorization"))
            manifest = await release.get_manifest(version)
            started = utc_now()
            payload = await _full_bundle(release, manifest, from_version=from_version)
            duration_ms = max(0, int((utc_now() - started).total_seconds() * 1000))
            await sync.record_download(
                node_id=identity.node_id,
                request_id=request_id,
                from_version=from_version,
                to_version=version,
                bytes_downloaded=len(payload),
                duration_ms=duration_ms,
            )
            return Response(
                content=payload,
                media_type="application/zip",
                headers={"X-Request-ID": request_id},
            )
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.post(KB_SUBMISSIONS_PATH)
    async def create_submission(request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            body = await read_json_object(request)
            node_id = _required_text(body, "node_id")
            identity = await authenticator.authenticate(
                request.headers.get("authorization"), node_id=node_id
            )
            receipt = await submissions.create(
                node_id=identity.node_id,
                base_version=_optional_text(body, "base_version"),
                summary=_optional_text(body, "summary") or "",
                changes=_parse_changes(body.get("changes")),
            )
            return json_response(receipt.to_wire(), status_code=201, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(KB_SUBMISSIONS_PATH)
    async def list_submissions(
        request: Request,
        status: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            identity = await authenticator.authenticate(request.headers.get("authorization"))
            page = await submissions.list_submissions(
                node_id=identity.node_id,
                status=status,
                limit=50 if limit is None else limit,
                cursor=cursor,
            )
            return json_response(page.to_wire(), status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(KB_SUBMISSION_DETAIL_PATH)
    async def get_submission(id: str, request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            identity = await authenticator.authenticate(request.headers.get("authorization"))
            submission = await submissions.get(id, scope_node_id=identity.node_id)
            return json_response(submission.to_wire(), status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.post(KB_NODE_APPLIED_PATH)
    async def report_applied(node_id: str, request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            identity = await authenticator.authenticate(
                request.headers.get("authorization"), node_id=node_id
            )
            body = await read_json_object(request)
            version = _applied_version(body)
            try:
                parse_version(version)
            except ValueError as exc:
                raise CogLinkError(
                    ErrorCode.E_INVALID_PARAMS,
                    "version 必须是 V<major>.<minor>",
                    details={"field": "version"},
                ) from exc
            payload = await sync.report_applied(node_id=identity.node_id, version=version)
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    return router


# ---------------------------------------------------------------- 响应投影


def _release_wire(record: ReleaseRecord) -> dict[str, object]:
    return {
        "version": record.version,
        "manifest_md5": record.manifest_md5,
        "file_count": record.file_count,
        "size": record.size,
        "min_client_major": _MIN_CLIENT_MAJOR,
        "published_at": record.created_at,
    }


def _full_manifest_wire(manifest: ReleaseManifest) -> dict[str, object]:
    return {
        "version": manifest.version,
        "manifest_md5": manifest.manifest_md5,
        "mode": "full",
        "file_count": len(manifest.files),
        "size": sum(item.size for item in manifest.files),
        "files": [
            {"path": item.path, "md5": item.md5, "size": item.size} for item in manifest.files
        ],
    }


def _change_wire(item: FileChange) -> dict[str, object]:
    payload: dict[str, object] = {"path": item.path, "action": item.action}
    if item.md5 is not None:
        payload["md5"] = item.md5
    if item.size is not None:
        payload["size"] = item.size
    return payload


async def _full_bundle(
    release: ReleaseService,
    manifest: ReleaseManifest,
    *,
    from_version: str | None,
) -> bytes:
    """生成 full 包：目标完整 manifest + changes(全 add) + 每个文件正文。"""
    manifest_payload = {
        "version": manifest.version,
        "manifest_md5": manifest.manifest_md5,
        "files": [
            {"path": item.path, "md5": item.md5, "size": item.size} for item in manifest.files
        ],
    }
    changes_payload = {
        "from_version": from_version,
        "to_version": manifest.version,
        "mode": "full",
        "manifest_md5": manifest.manifest_md5,
        "changes": [
            {"path": item.path, "action": "add", "md5": item.md5, "size": item.size}
            for item in manifest.files
        ],
    }

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", _compact_json(manifest_payload))
        archive.writestr("changes.json", _compact_json(changes_payload))
        for item in manifest.files:
            archive.writestr(f"files/{item.path}", await release.blob_content(item.md5))
    return buffer.getvalue()


def _compact_json(payload: Mapping[str, object]) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=_JSON_SEPARATORS, ensure_ascii=False
    ).encode("utf-8")


# ---------------------------------------------------------------- 请求解析


def _required_text(body: dict[str, object], key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value:
        raise CogLinkError(
            ErrorCode.E_INVALID_PARAMS,
            f"字段 {key} 必须是非空字符串",
            details={"field": key},
        )
    return value


def _optional_text(body: dict[str, object], key: str) -> str | None:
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


def _parse_changes(raw: object) -> list[SubmissionChange]:
    if not isinstance(raw, list) or not raw:
        raise CogLinkError(
            ErrorCode.E_INVALID_PARAMS,
            "changes 必须是非空数组",
            details={"field": "changes"},
        )

    changes: list[SubmissionChange] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS,
                "changes 的元素必须是对象",
                details={"field": f"changes.{index}"},
            )
        item = {str(key): value for key, value in entry.items()}
        path = _required_text(item, "path")
        action = _required_text(item, "action")
        content = _decode_content(item, index=index)
        md5 = _optional_text(item, "md5")
        dedupe_key = _optional_text(item, "dedupe_key")
        changes.append(
            SubmissionChange(
                path=path,
                action=action,
                content=content,
                md5=md5,
                dedupe_key=dedupe_key,
            )
        )
    return changes


def _decode_content(item: dict[str, object], *, index: int) -> bytes | None:
    has_plain = "content" in item
    has_base64 = "content_base64" in item
    if has_plain and has_base64:
        raise CogLinkError(
            ErrorCode.E_INVALID_PARAMS,
            "content 与 content_base64 只能给一个",
            details={"field": f"changes.{index}.content"},
        )
    if not has_plain and not has_base64:
        return None
    if has_plain:
        value = item["content"]
        if not isinstance(value, str):
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS,
                "content 必须是字符串",
                details={"field": f"changes.{index}.content"},
            )
        return value.encode("utf-8")
    value = item["content_base64"]
    if not isinstance(value, str):
        raise CogLinkError(
            ErrorCode.E_INVALID_PARAMS,
            "content_base64 必须是字符串",
            details={"field": f"changes.{index}.content_base64"},
        )
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise CogLinkError(
            ErrorCode.E_INVALID_PARAMS,
            "content_base64 不是合法的 base64",
            details={"field": f"changes.{index}.content_base64"},
        ) from exc


def _applied_version(body: dict[str, object]) -> str:
    # `04` §五 只写「上报 applied」，没给 body 字段名；兼容 `version`（sync_download 的
    # 返回字段）与更明确的 `applied_version`，两者都给时以 `version` 为准。
    for key in ("version", "applied_version"):
        value = body.get(key)
        if isinstance(value, str) and value:
            return value
    raise CogLinkError(
        ErrorCode.E_INVALID_PARAMS,
        "必须提供 version",
        details={"field": "version"},
    )
