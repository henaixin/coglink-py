"""P3-12 / P3-13：`sync_*` 5 个工具与下载门禁。

与 `kb_*` 的两条边界：

- **`sync_*` 是唯一允许经 HTTP 访问 center 的工具组**。`kb_*` 一个字节都不经过这里
  （`specs/R3-P3.md` §2 注 6）；本模块也不复用 `client/runtime.py` 的 WS 连接。
- **`kb_*` 不自动同步**。`sync_status` 只给决策字段，`sync_download` 必须由调用方显式
  触发；`pending_report` 的补报只发生在 `sync_download` 入口，不挂在 `sync_status` 上。

门禁顺序按 `03` §3.4.1：先算未提交增量，再判 center 可达，再判目标版本与是否已最新。
`blocked_reason` 的展示优先级则是 **center_unreachable > uncommitted_changes >
already_latest**（`specs/R3-P3.md` §2 注 4）——连不上 center 时无法判定「已最新」。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import difflib
import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, cast

import httpx

from coglink.center.knowledge.bundle import bundle_download_limit
from coglink.client.kb_tools import KbTools
from coglink.client.tool_results import tool_error
from coglink.common.certs import https_verify_for
from coglink.common.config import ClientConfig
from coglink.common.errors import CogLinkError
from coglink.common.time import to_rfc3339
from coglink.kb.mirror import MirrorStore
from coglink.kb.paths import ensure_within_root, validate_kb_path
from coglink.kb.snapshot import (
    SnapshotDelta,
    SubmitBaseline,
    WorkspaceSnapshot,
    diff_snapshot,
    load_baseline,
    save_baseline,
    take_snapshot,
    update_baseline,
)
from coglink.kb.sync_state import read_sync_state, write_sync_state
from coglink.kb.version import version_key
from coglink.protocol.errors import ErrorCode
from coglink.protocol.routes import (
    CLIENT_NODE_HEADER,
    KB_BUNDLE_PATH,
    KB_CURRENT_PATH,
    KB_NODE_APPLIED_PATH,
    KB_NODE_STATUS_PATH,
    KB_SEARCH_INDEX_HEADER,
    KB_SUBMISSION_DETAIL_PATH,
    KB_SUBMISSIONS_PATH,
)

__all__ = ["SyncTools"]

DEFAULT_LIST_LIMIT: Final = 50
MAX_LIST_LIMIT: Final = 200
MAX_DISCARD_REASON: Final = 200
MAX_PATHS_SAMPLE: Final = 20
MAX_LISTED_PATHS: Final = 50
DEFAULT_MAX_BYTES: Final = 65_536
MAX_MAX_BYTES: Final = 10 * 1024 * 1024
_AUDIT_FILENAME: Final = "sync-audit.log"
_MANIFEST_META: Final = ".coglink-manifest.json"
_API_VERSION_PREFIX: Final = "/api/v1"
_DOWNLOAD_CHUNK_SIZE: Final = 1024 * 1024


class _CenterUnreachable(Exception):
    """网络层失败：`sync_status` 要把它降级成决策字段，其余工具原样报可重试错误。"""


class _CenterFailure(Exception):
    def __init__(self, payload: dict[str, object]) -> None:
        super().__init__(str(payload))
        self.payload = payload


@dataclass(frozen=True, slots=True)
class _Uncommitted:
    snapshot: WorkspaceSnapshot
    baseline: SubmitBaseline
    delta: SnapshotDelta

    @property
    def added(self) -> list[str]:
        return [item.path for item in self.delta.added]

    @property
    def modified(self) -> list[str]:
        return [item.path for item in self.delta.modified]

    @property
    def deleted(self) -> list[str]:
        return list(self.delta.deleted)

    def paths(self) -> list[str]:
        return [*self.added, *self.modified, *self.deleted]

    def payload(self) -> dict[str, object]:
        paths = self.paths()
        return {
            "count": self.delta.count,
            "added": len(self.added),
            "modified": len(self.modified),
            "deleted": len(self.deleted),
            "paths_sample": paths[:MAX_PATHS_SAMPLE],
            "baseline_at": self.baseline.baseline_at,
            "truncated": self.snapshot.truncated or len(paths) > MAX_PATHS_SAMPLE,
        }


@dataclass(frozen=True, slots=True)
class _PreparedChanges:
    wire: list[dict[str, object]]
    submitted: dict[str, str]
    deleted: list[str]


class SyncTools:
    """5 个 `sync_*` 的实现；构造不联网，第一次调用才建 HTTP 客户端。"""

    def __init__(
        self,
        *,
        node_id: str,
        workspace: str | Path,
        state_dir: str | Path,
        api_url: str,
        client_token: str | None = None,
        ignore_file: str = ".coglinkignore",
        max_file_mb: int = 5,
        max_bundle_mb: int = 200,
        version_timeout_s: float = 5.0,
        download_timeout_s: float = 60.0,
        tls_verify: bool = True,
        ca_pem: str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.node_id = node_id
        self.workspace = Path(workspace).expanduser()
        self.state_dir = Path(state_dir).expanduser()
        self.api_url = api_url.rstrip("/")
        self._api_base = _api_base_url(api_url)
        self.client_token = client_token
        self.ignore_file = ignore_file
        self.max_file_mb = max_file_mb
        self.version_timeout_s = version_timeout_s
        self.download_timeout_s = download_timeout_s
        self.tls_verify = tls_verify
        self.ca_pem = ca_pem
        self._bundle_download_limit = bundle_download_limit(max_bundle_mb * 1024 * 1024)
        self._mirror = MirrorStore(state_dir, max_bundle_mb=max_bundle_mb, max_file_mb=max_file_mb)
        self._http = http_client
        self._owns_http = http_client is None
        self._lock = asyncio.Lock()

    @classmethod
    def from_config(cls, config: ClientConfig) -> SyncTools:
        """只取 `11` §2.1 已有的配置键，不新增配置项。"""
        knowledge = config.knowledge
        token = (
            None
            if config.credentials.token is None
            else config.credentials.token.get_secret_value()
        )
        return cls(
            node_id=knowledge.node_id,
            workspace=knowledge.workspace,
            state_dir=knowledge.state_dir,
            api_url=config.center.api_url,
            client_token=token,
            ignore_file=knowledge.ignore_file,
            max_file_mb=knowledge.max_file_mb,
            max_bundle_mb=knowledge.max_bundle_mb,
            version_timeout_s=knowledge.version_check_timeout_ms / 1000,
            download_timeout_s=knowledge.download_timeout_ms / 1000,
            tls_verify=config.center.tls_verify,
            ca_pem=config.center.ca_pem,
        )

    async def aclose(self) -> None:
        if self._http is not None and self._owns_http:
            await self._http.aclose()
            self._http = None

    def _ensure_directories(self) -> dict[str, object] | None:
        """工作区与状态目录缺失时补齐；空目录不是错误状态。

        安装器会建目录，但 Agent 的进程 CWD 不固定、用户也可能手工挪走目录。
        这条路径不该把「目录还没建」升级成 `E_INVALID_PATH`。
        """
        try:
            self.workspace.mkdir(parents=True, exist_ok=True)
            self.state_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return tool_error(
                ErrorCode.E_INVALID_PATH,
                "无法创建工作区或状态目录",
                hint=str(exc),
            )
        return None

    # ------------------------------------------------------------------ status

    async def sync_status(self, node_id: str | None = None) -> dict[str, object]:
        """决策工具：一次给全 local/applied/center 版本与下载门禁。"""
        problem = self._ensure_directories()
        if problem is not None:
            return problem
        target = self._node_id(node_id)
        uncommitted = self._uncommitted()
        warnings: list[str] = []
        if uncommitted.snapshot.truncated:
            warnings.append("工作区超过扫描上限，uncommitted 只统计了前一部分")

        try:
            current = await self._current_or_empty()
            status = await self._node_status(target)
        except _CenterUnreachable:
            return {
                "node_id": target,
                "local_version": self._mirror.active_version(),
                "applied_version": None,
                "center_latest": None,
                "update_available": None,
                "uncommitted": uncommitted.payload(),
                "can_download": False,
                "blocked_reason": "center_unreachable",
                "last_sync": self._last_sync(),
                "pending_report": self._pending_report(),
                "warnings": [
                    *warnings,
                    "E_KB_SYNC_UNAVAILABLE: center 不可达，本地检索不受影响",
                ],
            }
        except _CenterFailure as exc:
            return exc.payload

        local_version = self._mirror.active_version()
        center_latest = _optional_str(current.get("version"))
        applied_version = _optional_str(status.get("applied_version"))
        update_available = _update_available(local_version, center_latest)
        blocked = _blocked_reason(
            reachable=True,
            uncommitted_count=uncommitted.delta.count,
            local_version=local_version,
            update_available=update_available,
        )
        if center_latest is None:
            warnings.append("E_KB_VERSION_NOT_FOUND: center 尚无已发布版本")
        return {
            "node_id": target,
            "local_version": local_version,
            "applied_version": applied_version,
            "center_latest": center_latest,
            "update_available": update_available,
            "uncommitted": uncommitted.payload(),
            "can_download": blocked is None,
            "blocked_reason": blocked,
            "last_sync": self._last_sync(),
            "pending_report": self._pending_report(),
            "warnings": warnings,
        }

    # ------------------------------------------------------------------ submit

    async def sync_submit(
        self,
        changes: list[dict[str, object]],
        node_id: str | None = None,
        base_version: str | None = None,
        summary: str | None = None,
    ) -> dict[str, object]:
        """创建提交；回执只含元数据，成功后更新本地提交基线。"""
        problem = self._ensure_directories()
        if problem is not None:
            return problem
        target = self._node_id(node_id)
        prepared = self._prepare_changes(changes)
        if isinstance(prepared, dict):
            return prepared
        if summary is not None and not isinstance(summary, str):
            return tool_error(ErrorCode.E_INVALID_PARAMS, "summary 必须是字符串")
        if base_version is not None and not isinstance(base_version, str):
            return tool_error(ErrorCode.E_INVALID_PARAMS, "base_version 必须是字符串")

        resolved_base = base_version if base_version is not None else self._mirror.active_version()
        body: dict[str, object] = {
            "node_id": target,
            "summary": summary or "",
            "changes": prepared.wire,
        }
        if resolved_base is not None:
            body["base_version"] = resolved_base

        async with self._lock:
            try:
                receipt = await self._json_request("POST", KB_SUBMISSIONS_PATH, json=body)
            except _CenterUnreachable:
                return _unavailable("sync_submit 无法连接 center")
            except _CenterFailure as exc:
                return exc.payload

            baseline = load_baseline(self.state_dir)
            save_baseline(
                self.state_dir,
                update_baseline(
                    baseline,
                    submitted=prepared.submitted,
                    deleted=prepared.deleted,
                ),
            )
            return receipt

    # ---------------------------------------------------------------- download

    async def sync_download(
        self,
        node_id: str | None = None,
        version: str | None = None,
        mode: str = "auto",
        discard_uncommitted: bool = False,
        discard_reason: str | None = None,
    ) -> dict[str, object]:
        """显式下载；门禁不通过时不落任何字节。"""
        target = self._node_id(node_id)
        if mode not in {"auto", "delta", "full"}:
            return tool_error(ErrorCode.E_INVALID_PARAMS, f"未知 mode：{mode}")
        if not isinstance(discard_uncommitted, bool):
            return tool_error(ErrorCode.E_INVALID_PARAMS, "discard_uncommitted 必须是布尔值")
        if discard_uncommitted:
            if (
                not isinstance(discard_reason, str)
                or not 1 <= len(discard_reason) <= MAX_DISCARD_REASON
            ):
                return tool_error(
                    ErrorCode.E_INVALID_PARAMS,
                    "discard_uncommitted=true 时必须给出 1..200 字的 discard_reason",
                    hint="放弃是用户的决定；Agent 不得自行填写或省略理由",
                )
        elif discard_reason is not None:
            return tool_error(
                ErrorCode.E_INVALID_PARAMS,
                "discard_reason 只能与 discard_uncommitted=true 同时出现",
            )
        if version is not None and (not isinstance(version, str) or not version):
            return tool_error(ErrorCode.E_INVALID_PARAMS, "version 必须是非空字符串")

        problem = self._ensure_directories()
        if problem is not None:
            return problem

        async with self._lock:
            return await self._download(
                target=target,
                version=version,
                mode=mode,
                discard_uncommitted=discard_uncommitted,
                discard_reason=discard_reason,
            )

    async def _download(
        self,
        *,
        target: str,
        version: str | None,
        mode: str,
        discard_uncommitted: bool,
        discard_reason: str | None,
    ) -> dict[str, object]:
        local_version = self._mirror.active_version()
        uncommitted = self._uncommitted()

        # 首次同步必须空工作区（§2 注 5）：基线是空集，任何文件都会被算成新增。
        if local_version is None and uncommitted.delta.count > 0:
            return _uncommitted_error(
                uncommitted,
                hint="首次同步前工作区必须为空；请先移走或提交这些文件",
            )
        if uncommitted.delta.count > 0 and not discard_uncommitted:
            return _uncommitted_error(uncommitted)

        await self._retry_pending_report(target)

        try:
            current = await self._current_or_empty()
        except _CenterUnreachable:
            return _unavailable("sync_download 无法连接 center")
        except _CenterFailure as exc:
            return exc.payload

        target_version = version or _optional_str(current.get("version"))
        if target_version is None:
            return tool_error(
                ErrorCode.E_KB_VERSION_NOT_FOUND,
                "center 尚无已发布版本",
                details={"version": None, "available": []},
            )

        if local_version == target_version:
            active = self._mirror.active()
            return {
                "version": target_version,
                "from_version": target_version,
                "mode": "delta",
                "changed_files": 0,
                "manifest_md5": None if active is None else active.manifest_md5,
                "applied": False,
                "discarded": None,
                "already_latest": True,
            }

        from_version = None if mode == "full" else local_version
        params = {"from": from_version} if from_version is not None else None
        headers = {CLIENT_NODE_HEADER: self.node_id, KB_SEARCH_INDEX_HEADER: "1"}
        if self.client_token:
            headers["Authorization"] = f"Bearer {self.client_token}"
        bundle_url = f"{self._api_base}{KB_BUNDLE_PATH.format(version=target_version)}"

        temporary: str | None = None
        try:
            async with self._client().stream(
                "GET",
                bundle_url,
                params=params,
                timeout=self.download_timeout_s,
                headers=headers,
            ) as response:
                if response.status_code >= 400:
                    await response.aread()
                    return _response_error(response)

                digest = hashlib.md5()
                fd, temporary = tempfile.mkstemp(prefix="coglink-bundle-", suffix=".zip")
                temp_path = Path(temporary)
                received = 0
                with os.fdopen(fd, "wb") as handle:
                    async for chunk in response.aiter_bytes(_DOWNLOAD_CHUNK_SIZE):
                        received += len(chunk)
                        if received > self._bundle_download_limit:
                            return tool_error(
                                ErrorCode.E_PAYLOAD_TOO_LARGE,
                                "知识库下载包超过大小上限",
                                details={
                                    "reason": "bundle_size",
                                    "max_bytes": self._bundle_download_limit,
                                },
                            )
                        handle.write(chunk)
                        digest.update(chunk)
                    handle.flush()
                    os.fsync(handle.fileno())

                declared_md5 = response.headers.get("X-Bundle-MD5")
                bundle_md5 = declared_md5 if declared_md5 is not None else digest.hexdigest()

                try:
                    applied = self._mirror.apply_bundle_file(
                        temp_path,
                        expected_from=from_version,
                        expected_to=target_version,
                        expected_bundle_md5=bundle_md5,
                    )
                except CogLinkError as exc:
                    return _coglink_error(exc)
        except httpx.RequestError:
            return _unavailable("下载知识库包时 center 不可达")
        finally:
            if temporary is not None:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temporary)

        reported = await self._report_applied(target, target_version)
        write_sync_state(
            self.state_dir,
            mirror_version=target_version,
            manifest_md5=applied.manifest_md5,
            pending_report=not reported,
        )
        await self._rebuild_index()

        discarded: dict[str, object] | None = None
        if discard_uncommitted and uncommitted.delta.count > 0:
            discarded = self._discard(uncommitted, discard_reason or "")

        return {
            "version": applied.version,
            "from_version": applied.from_version,
            "mode": applied.mode,
            "changed_files": applied.changed_files,
            "manifest_md5": applied.manifest_md5,
            "applied": True,
            "discarded": discarded,
            "already_latest": False,
        }

    # -------------------------------------------------------- 只读提交查询（2）

    async def sync_list_submissions(
        self,
        status: str = "pending",
        limit: int = DEFAULT_LIST_LIMIT,
        cursor: str | None = None,
        *,
        scope: str | None = None,
    ) -> dict[str, object]:
        """只列本节点提交；`scope` 不是契约参数，传了明确拒绝。"""
        if scope is not None:
            return tool_error(
                ErrorCode.E_INVALID_PARAMS,
                "sync_list_submissions 不接受 scope 参数；作用域固定为 self",
            )
        if status not in {"pending", "accepted", "rejected", "all"}:
            return tool_error(
                ErrorCode.E_INVALID_PARAMS, "status 必须是 pending/accepted/rejected/all"
            )
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= MAX_LIST_LIMIT
        ):
            return tool_error(
                ErrorCode.E_INVALID_PARAMS, f"limit 必须为 1..{MAX_LIST_LIMIT} 的整数"
            )
        if cursor is not None and not isinstance(cursor, str):
            return tool_error(ErrorCode.E_INVALID_PARAMS, "cursor 必须是字符串")

        params: dict[str, object] = {"limit": limit}
        if status != "all":
            params["status"] = status
        if cursor is not None:
            params["cursor"] = cursor
        try:
            body = await self._json_request("GET", KB_SUBMISSIONS_PATH, params=params)
        except _CenterUnreachable:
            return _unavailable("sync_list_submissions 无法连接 center")
        except _CenterFailure as exc:
            return exc.payload

        items = body.get("submissions")
        return {
            "items": items if isinstance(items, list) else [],
            "next_cursor": body.get("next_cursor"),
            "pending_total": body.get("pending_total", 0),
        }

    async def sync_get_submission(
        self,
        submission_id: str,
        paths: list[str] | None = None,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> dict[str, object]:
        """取本节点提交详情与本地 diff；他人提交与「不存在」给同一个 403。"""
        if not isinstance(submission_id, str) or not submission_id:
            return tool_error(ErrorCode.E_INVALID_PARAMS, "submission_id 必须是非空字符串")
        if (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or not 1 <= max_bytes <= MAX_MAX_BYTES
        ):
            return tool_error(
                ErrorCode.E_INVALID_PARAMS, f"max_bytes 必须为 1..{MAX_MAX_BYTES} 的整数"
            )
        if paths is not None:
            if not isinstance(paths, list) or any(not isinstance(item, str) for item in paths):
                return tool_error(ErrorCode.E_INVALID_PARAMS, "paths 必须是字符串数组")
            for item in paths:
                try:
                    validate_kb_path(item)
                except CogLinkError as exc:
                    return _coglink_error(exc)

        try:
            detail = await self._json_request(
                "GET", KB_SUBMISSION_DETAIL_PATH.format(id=submission_id)
            )
        except _CenterUnreachable:
            return _unavailable("sync_get_submission 无法连接 center")
        except _CenterFailure as exc:
            return exc.payload

        raw_files = detail.get("files")
        files = raw_files if isinstance(raw_files, list) else []
        selected = _select_files(files, paths)
        diff, truncated = self._build_diff(selected, max_bytes=max_bytes)
        return {**detail, "diff": diff, "truncated": truncated}

    # ----------------------------------------------------------------- 内部

    def _node_id(self, node_id: str | None) -> str:
        return self.node_id if node_id is None else node_id

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                base_url=self._api_base,
                timeout=self.version_timeout_s,
                # 与 WS 共用同一组 TLS 配置：关闭校验或加载 `center.ca_pem` 内联 CA。
                verify=https_verify_for(self.tls_verify, self.ca_pem),
            )
            self._owns_http = True
        return self._http

    async def _request(
        self,
        method: str,
        path: str,
        *,
        timeout: float | None = None,
        **kwargs: object,
    ) -> httpx.Response:
        headers = kwargs.pop("headers", None)
        merged: dict[str, object] = dict(headers) if isinstance(headers, dict) else {}
        # token 证明“有凭据”，node_id 证明“是哪台终端”；两者必须一起带。
        merged.setdefault(CLIENT_NODE_HEADER, self.node_id)
        if self.client_token:
            merged.setdefault("Authorization", f"Bearer {self.client_token}")
        kwargs["headers"] = merged
        # 传绝对 URL：冻结路由常量已含 `/api/v1`，不能再让注入的 client 用 base_url
        # 的路径前缀拼一次，否则会得到 `/api/v1/api/v1/...`。
        target = f"{self._api_base}{path}"
        try:
            return await self._client().request(
                method,
                target,
                timeout=timeout if timeout is not None else self.version_timeout_s,
                **kwargs,  # type: ignore[arg-type]
            )
        except httpx.RequestError as exc:
            raise _CenterUnreachable(str(exc)) from exc

    async def _json_request(
        self,
        method: str,
        path: str,
        *,
        timeout: float | None = None,
        **kwargs: object,
    ) -> dict[str, object]:
        response = await self._request(method, path, timeout=timeout, **kwargs)
        return _parse_response(response)

    async def _current_or_empty(self) -> dict[str, object]:
        response = await self._request("GET", KB_CURRENT_PATH)
        if response.status_code == 404:
            return {}
        return _parse_response(response)

    async def _node_status(self, node_id: str) -> dict[str, object]:
        return await self._json_request("GET", KB_NODE_STATUS_PATH.format(node_id=node_id))

    async def _report_applied(self, node_id: str, version: str) -> bool:
        try:
            await self._json_request(
                "POST",
                KB_NODE_APPLIED_PATH.format(node_id=node_id),
                json={"version": version},
            )
        except (_CenterUnreachable, _CenterFailure):
            return False
        return True

    async def _retry_pending_report(self, node_id: str) -> None:
        """补报只在这里发生（`specs/R3-P3.md` §2 注 6），不挂在 `sync_status` 上。"""
        state = read_sync_state(self.state_dir)
        if state is None or not state.pending_report or state.mirror_version is None:
            return
        if await self._report_applied(node_id, state.mirror_version):
            write_sync_state(
                self.state_dir,
                mirror_version=state.mirror_version,
                manifest_md5=state.manifest_md5,
                negative_checked_at=state.negative_checked_at,
                pending_report=False,
            )

    def _uncommitted(self) -> _Uncommitted:
        baseline = load_baseline(self.state_dir)
        try:
            snapshot = take_snapshot(
                self.workspace,
                ignore_file=self.ignore_file,
                max_file_mb=self.max_file_mb,
            )
        except CogLinkError:
            snapshot = WorkspaceSnapshot(entries=(), taken_at="", truncated=False)
        return _Uncommitted(
            snapshot=snapshot,
            baseline=baseline,
            delta=diff_snapshot(snapshot, baseline),
        )

    def _discard(self, uncommitted: _Uncommitted, reason: str) -> dict[str, object]:
        entries = {
            item.path: item.md5 for item in [*uncommitted.delta.added, *uncommitted.delta.modified]
        }
        files: list[dict[str, object]] = [
            {"path": item.path, "md5": item.md5, "change": "added"}
            for item in uncommitted.delta.added
        ]
        files.extend(
            {"path": item.path, "md5": item.md5, "change": "modified"}
            for item in uncommitted.delta.modified
        )
        files.extend(
            {
                "path": path,
                "md5": uncommitted.baseline.files.get(path),
                "change": "deleted",
            }
            for path in uncommitted.delta.deleted
        )
        save_baseline(
            self.state_dir,
            update_baseline(
                uncommitted.baseline,
                submitted=entries,
                deleted=uncommitted.delta.deleted,
            ),
        )
        self._append_audit(reason=reason, files=files)
        paths = uncommitted.paths()
        return {"count": uncommitted.delta.count, "paths_sample": paths[:MAX_PATHS_SAMPLE]}

    def _append_audit(self, *, reason: str, files: list[dict[str, object]]) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        entry = {
            "at": to_rfc3339(datetime.now(UTC)),
            "action": "discard_uncommitted",
            "reason": reason,
            "files": files,
        }
        line = json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n"
        path = self.state_dir / _AUDIT_FILENAME
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())

    async def _rebuild_index(self) -> None:
        tools = KbTools(
            workspace=self.workspace,
            state_dir=self.state_dir,
            ignore_file=self.ignore_file,
            max_file_mb=self.max_file_mb,
        )
        result = tools.refresh_index()
        if "error" in result:
            # 镜像已切换成功才走到这里；索引重建失败不回滚镜像，下一次 kb_reindex 会重建。
            return

    def _last_sync(self) -> dict[str, object] | None:
        active = self._mirror.active()
        state = read_sync_state(self.state_dir)
        if active is None and state is None:
            return None
        if active is not None:
            return {
                "version": active.version,
                "at": _mirror_applied_at(active.root),
                "mode": None,
            }
        assert state is not None
        return {"version": state.mirror_version, "at": None, "mode": None}

    def _pending_report(self) -> dict[str, object] | None:
        state = read_sync_state(self.state_dir)
        if state is None or not state.pending_report:
            return None
        return {"pending": True}

    def _prepare_changes(self, changes: object) -> _PreparedChanges | dict[str, object]:
        if not isinstance(changes, list) or not changes:
            return tool_error(ErrorCode.E_INVALID_PARAMS, "changes 必须是非空数组")
        wire: list[dict[str, object]] = []
        submitted: dict[str, str] = {}
        deleted: list[str] = []
        seen: set[str] = set()
        for index, entry in enumerate(changes):
            if not isinstance(entry, dict):
                return tool_error(
                    ErrorCode.E_INVALID_PARAMS,
                    "changes 的元素必须是对象",
                    details={"field": f"changes.{index}"},
                )
            item = {str(key): value for key, value in entry.items()}
            path = item.get("path")
            action = item.get("action")
            if not isinstance(path, str) or not path:
                return tool_error(
                    ErrorCode.E_INVALID_PARAMS,
                    "path 必须是非空字符串",
                    details={"field": f"changes.{index}.path"},
                )
            if path in seen:
                return tool_error(
                    ErrorCode.E_INVALID_PARAMS,
                    "同一提交里出现重复路径",
                    details={"path": path},
                )
            seen.add(path)
            try:
                validate_kb_path(path)
            except CogLinkError as exc:
                return _coglink_error(exc)
            if action not in {"add", "modify", "delete"}:
                return tool_error(
                    ErrorCode.E_INVALID_PARAMS,
                    f"不支持的动作：{action}",
                    details={"field": f"changes.{index}.action", "path": path},
                )

            has_plain = "content" in item
            has_base64 = "content_base64" in item
            if action == "delete":
                if has_plain or has_base64:
                    return tool_error(
                        ErrorCode.E_INVALID_PARAMS,
                        "delete 不能携带正文",
                        details={"field": f"changes.{index}.content", "path": path},
                    )
                wire.append({"path": path, "action": "delete"})
                deleted.append(path)
                continue
            if has_plain and has_base64:
                return tool_error(
                    ErrorCode.E_INVALID_PARAMS,
                    "content 与 content_base64 只能给一个",
                    details={"field": f"changes.{index}.content", "path": path},
                )
            if not has_plain and not has_base64:
                return tool_error(
                    ErrorCode.E_INVALID_PARAMS,
                    "add/modify 必须携带正文",
                    details={"field": f"changes.{index}.content", "path": path},
                )
            content: bytes
            if has_plain:
                value = item["content"]
                if not isinstance(value, str):
                    return tool_error(
                        ErrorCode.E_INVALID_PARAMS,
                        "content 必须是字符串",
                        details={"field": f"changes.{index}.content", "path": path},
                    )
                content = value.encode("utf-8")
                wire_item: dict[str, object] = {"path": path, "action": action, "content": value}
            else:
                value = item["content_base64"]
                if not isinstance(value, str):
                    return tool_error(
                        ErrorCode.E_INVALID_PARAMS,
                        "content_base64 必须是字符串",
                        details={"field": f"changes.{index}.content_base64", "path": path},
                    )
                try:
                    content = base64.b64decode(value, validate=True)
                except (binascii.Error, ValueError):
                    return tool_error(
                        ErrorCode.E_INVALID_PARAMS,
                        "content_base64 不是合法的 base64",
                        details={"field": f"changes.{index}.content_base64", "path": path},
                    )
                wire_item = {"path": path, "action": action, "content_base64": value}
            actual_md5 = hashlib.md5(content).hexdigest()
            supplied_md5 = item.get("md5")
            if supplied_md5 is not None and not isinstance(supplied_md5, str):
                return tool_error(
                    ErrorCode.E_INVALID_PARAMS,
                    "md5 必须是字符串",
                    details={"field": f"changes.{index}.md5", "path": path},
                )
            if supplied_md5 is not None:
                wire_item["md5"] = supplied_md5
            else:
                wire_item["md5"] = actual_md5
            dedupe_key = item.get("dedupe_key")
            if dedupe_key is not None:
                if not isinstance(dedupe_key, str):
                    return tool_error(
                        ErrorCode.E_INVALID_PARAMS,
                        "dedupe_key 必须是字符串",
                        details={"field": f"changes.{index}.dedupe_key", "path": path},
                    )
                wire_item["dedupe_key"] = dedupe_key
            wire.append(wire_item)
            submitted[path] = actual_md5
        return _PreparedChanges(wire=wire, submitted=submitted, deleted=deleted)

    def _build_diff(
        self, files: list[object], *, max_bytes: int
    ) -> tuple[list[dict[str, object]], bool]:
        diff: list[dict[str, object]] = []
        used = 0
        truncated = False
        for raw in files:
            if not isinstance(raw, dict):
                continue
            path = raw.get("path")
            action = raw.get("action")
            if not isinstance(path, str) or not isinstance(action, str):
                continue
            text = self._diff_text(path, action)
            encoded = text.encode("utf-8")
            remaining = max_bytes - used
            item_truncated = False
            if len(encoded) > remaining:
                text = encoded[: max(0, remaining)].decode("utf-8", errors="ignore")
                item_truncated = True
                truncated = True
            used += len(text.encode("utf-8"))
            diff.append(
                {
                    "path": path,
                    "action": action,
                    "bytes": raw.get("bytes", 0),
                    "md5": raw.get("md5"),
                    "text": text,
                    "truncated": item_truncated,
                }
            )
            if item_truncated:
                break
        return diff, truncated

    def _diff_text(self, path: str, action: str) -> str:
        old = b"" if action == "add" else (self._mirror.read_active_file(path) or b"")
        new = b"" if action == "delete" else (self._read_workspace(path) or b"")
        before = old.decode("utf-8", errors="replace").splitlines(keepends=True)
        after = new.decode("utf-8", errors="replace").splitlines(keepends=True)
        return "".join(
            difflib.unified_diff(
                before,
                after,
                fromfile=f"a/{path}",
                tofile=f"b/{path}",
                lineterm="\n",
            )
        )

    def _read_workspace(self, path: str) -> bytes | None:
        try:
            candidate = ensure_within_root(self.workspace.resolve(), path)
        except CogLinkError:
            return None
        if not candidate.is_file():
            return None
        try:
            return candidate.read_bytes()
        except OSError:
            return None


# ----------------------------------------------------------------- 纯函数


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _update_available(local_version: str | None, center_latest: str | None) -> bool | None:
    if center_latest is None:
        return False
    if local_version is None:
        return True
    try:
        return version_key(center_latest) > version_key(local_version)
    except ValueError:
        return True


def _blocked_reason(
    *,
    reachable: bool,
    uncommitted_count: int,
    local_version: str | None,
    update_available: bool | None,
) -> str | None:
    """优先级固定：center_unreachable > uncommitted_changes > already_latest。"""
    if not reachable:
        return "center_unreachable"
    if uncommitted_count > 0:
        return "uncommitted_changes"
    if local_version is not None and update_available is False:
        return "already_latest"
    return None


def _api_base_url(api_url: str) -> str:
    """剥掉配置 `api_url` 上的 `/api/v1`：冻结路由常量已经带这个前缀。

    `11` §2.1 的示例写的是 `https://host/api/v1`，而 `protocol.routes` 的路径也是
    `/api/v1/kb/...`。两者直接拼会变成 `/api/v1/api/v1/...`，center 返回 404。
    只剥末尾的版本前缀，保留 origin 与可能存在的反代路径前缀。
    """
    base = api_url.rstrip("/")
    if base.endswith(_API_VERSION_PREFIX):
        return base[: -len(_API_VERSION_PREFIX)]
    return base


def _parse_response(response: httpx.Response) -> dict[str, object]:
    body: object
    try:
        body = response.json()
    except ValueError:
        body = None
    if response.status_code >= 400:
        if isinstance(body, dict):
            error = body.get("error")
            if isinstance(error, dict):
                raise _CenterFailure({"error": error})
        # 404 是「不存在」，不是「暂时不可用」：不能给一个可重试的 E_UNAVAILABLE。
        code = ErrorCode.E_NOT_FOUND if response.status_code == 404 else ErrorCode.E_UNAVAILABLE
        raise _CenterFailure(
            tool_error(
                code,
                f"center 返回了 HTTP {response.status_code}",
                details={"status_code": response.status_code},
            )
        )
    return cast(dict[str, object], body) if isinstance(body, dict) else {}


def _response_error(response: httpx.Response) -> dict[str, object]:
    try:
        return _parse_response(response)
    except _CenterFailure as exc:
        return exc.payload


def _uncommitted_error(uncommitted: _Uncommitted, *, hint: str | None = None) -> dict[str, object]:
    count = uncommitted.delta.count
    paths = uncommitted.paths()
    details = {
        "count": count,
        "added": uncommitted.added[:MAX_LISTED_PATHS],
        "modified": uncommitted.modified[:MAX_LISTED_PATHS],
        "deleted": uncommitted.deleted[:MAX_LISTED_PATHS],
        "paths_sample": paths[:MAX_PATHS_SAMPLE],
        "baseline_at": uncommitted.baseline.baseline_at,
        "truncated": uncommitted.snapshot.truncated
        or len(paths) > MAX_LISTED_PATHS
        or count > MAX_LISTED_PATHS,
    }
    return tool_error(
        ErrorCode.E_KB_UNCOMMITTED,
        "本地有未提交的知识库增量，必须先提交再拉取",
        hint=hint or f"先调用 sync_submit 提交这 {count} 个文件，成功后再调用 sync_download",
        details=details,
    )


def _unavailable(message: str) -> dict[str, object]:
    return tool_error(
        ErrorCode.E_KB_SYNC_UNAVAILABLE,
        message,
        hint="稍后重试；本地镜像与索引仍然可用",
    )


def _coglink_error(exc: CogLinkError) -> dict[str, object]:
    return tool_error(exc.code, exc.message, hint=exc.hint, details=exc.details)


def _select_files(files: list[object], paths: list[str] | None) -> list[object]:
    if paths is None:
        return files
    wanted = set(paths)
    return [
        item
        for item in files
        if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"] in wanted
    ]


def _mirror_applied_at(root: Path) -> str | None:
    path = root / _MANIFEST_META
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    value = raw.get("applied_at")
    return value if isinstance(value, str) else None
