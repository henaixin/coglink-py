"""提交、审核与 apply-to-draft（P3-03；`11` §4.2、§6.3）。

提交一旦创建就是 `pending`；审核只允许 `pending → accepted|rejected`，两个终态不可再迁移
（非法迁移 `E_KB_SUBMISSION_STATE`）。回执只给元数据，正文永远留在 `kb_blob`，不回显、
也不以 base64 回显（SUB-002）。

去重口径（`specs/R3-P3.md` §2 注 7）：

- 文件级 `dedupe_key = md5(path + "\\0" + content_md5)`；
- 比较范围是同节点、状态不为 `rejected` 的历史提交；
- 命中只标记 `{path, existing_submission_id}`，不合并、不改路径（SUB-001）。

`kb_submission` 只有一个 `dedupe_key` 列。单文件提交直接存该文件的 key；多文件提交存
所有文件 key 按字典序拼接后的 MD5——去重比较始终按文件级 key 计算，不依赖这列的聚合口径。
"""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import cast

from coglink.center.knowledge.draft import Draft, DraftChange, DraftService
from coglink.center.knowledge.paths import validate_relative_path
from coglink.center.knowledge.release import ReleaseService
from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.ids import new_submission_id
from coglink.common.time import utc_now_rfc3339
from coglink.protocol.errors import ErrorCode

__all__ = [
    "MAX_REVIEW_COMMENT_LENGTH",
    "Submission",
    "SubmissionChange",
    "SubmissionFile",
    "SubmissionPage",
    "SubmissionReceipt",
    "SubmissionService",
]

#: 审核意见上限。`03`/`11` 没给数值，取一个能容纳完整评审说明、又不会撑爆一行的长度。
#: 超长是校验失败（SUB-006），不是截断保存。
MAX_REVIEW_COMMENT_LENGTH = 2000

_SUBMISSION_ACTIONS = frozenset({"add", "modify", "delete"})
_TERMINAL_STATUSES = frozenset({"accepted", "rejected"})


@dataclass(frozen=True, slots=True)
class SubmissionChange:
    """创建提交时的一项变化；add/modify 必须带 `content`。"""

    path: str
    action: str
    content: bytes | None = None
    md5: str | None = None
    dedupe_key: str | None = None


@dataclass(frozen=True, slots=True)
class SubmissionFile:
    path: str
    action: str
    md5: str | None
    size: int | None
    dedupe_key: str

    def to_wire(self) -> dict[str, object]:
        return {
            "path": self.path,
            "action": self.action,
            "bytes": 0 if self.size is None else self.size,
            "md5": self.md5,
            "dedupe_key": self.dedupe_key,
        }


@dataclass(frozen=True, slots=True)
class Submission:
    submission_id: str
    node_id: str
    base_version: str | None
    status: str
    summary: str
    created_at: str
    reviewed_at: str | None
    reviewed_by: str | None
    review_comment: str | None
    files: tuple[SubmissionFile, ...]
    #: R22：审核通过后并入草稿（待发布）的时间与草稿 revision；发布后写 published_version。
    staged_at: str | None = None
    staged_revision: int | None = None
    published_version: str | None = None

    def to_wire(self) -> dict[str, object]:
        return {
            "submission_id": self.submission_id,
            "node_id": self.node_id,
            "base_version": self.base_version,
            "status": self.status,
            "summary": self.summary,
            "file_count": len(self.files),
            "files": [item.to_wire() for item in self.files],
            "created_at": self.created_at,
            "reviewed_at": self.reviewed_at,
            "reviewed_by": self.reviewed_by,
            "review_comment": self.review_comment,
            "staged_at": self.staged_at,
            "staged_revision": self.staged_revision,
            "published_version": self.published_version,
        }


@dataclass(frozen=True, slots=True)
class SubmissionReceipt:
    submission: Submission
    duplicates: tuple[dict[str, str], ...]

    def to_wire(self) -> dict[str, object]:
        """`11` §6.3 的回执：只有元数据，没有正文/base64。"""
        submission = self.submission
        return {
            "submission_id": submission.submission_id,
            "node_id": submission.node_id,
            "base_version": submission.base_version,
            "status": submission.status,
            "summary": submission.summary,
            "file_count": len(submission.files),
            "files": [item.to_wire() for item in submission.files],
            "duplicates": [dict(item) for item in self.duplicates],
        }


@dataclass(frozen=True, slots=True)
class SubmissionPage:
    submissions: tuple[Submission, ...]
    next_cursor: str | None
    #: 全局 pending 提交数（不限于本节点）。`sync_list_submissions` 的
    #: `pending_total` 直接取这个值；页面不因此能读到别人的正文。
    pending_total: int = 0

    def to_wire(self) -> dict[str, object]:
        return {
            "submissions": [item.to_wire() for item in self.submissions],
            "next_cursor": self.next_cursor,
            "pending_total": self.pending_total,
        }


@dataclass(frozen=True, slots=True)
class _PreparedFile:
    path: str
    action: str
    md5: str | None
    size: int | None
    dedupe_key: str


class SubmissionService:
    """提交与审核；写操作全部经 knowledge 单写者，终态只写一次。"""

    def __init__(
        self,
        writer: SingleWriter,
        release: ReleaseService,
        draft: DraftService,
        *,
        max_file_bytes: int = 5 * 1024 * 1024,
        max_files: int = 200,
    ) -> None:
        self._writer = writer
        self._release = release
        self._draft = draft
        self._max_file_bytes = max_file_bytes
        self._max_files = max_files

    # ------------------------------------------------------------------ 创建

    async def create(
        self,
        *,
        node_id: str,
        base_version: str | None,
        summary: str,
        changes: Sequence[SubmissionChange],
    ) -> SubmissionReceipt:
        if not node_id:
            raise CogLinkError(ErrorCode.E_INVALID_PARAMS, "node_id 不能为空")
        if not changes:
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS,
                "提交至少需要一个文件变化",
                details={"reason": "empty_changes"},
            )
        if len(changes) > self._max_files:
            raise CogLinkError(
                ErrorCode.E_PAYLOAD_TOO_LARGE,
                "提交文件数超过上限",
                details={"max_files": self._max_files, "actual": len(changes)},
            )

        seen: set[str] = set()
        for change in changes:
            validate_relative_path(change.path)
            if change.path in seen:
                raise CogLinkError(
                    ErrorCode.E_INVALID_PARAMS,
                    "同一提交里出现重复路径",
                    details={"path": change.path},
                )
            seen.add(change.path)

        resolved_base = await self._resolve_base(base_version)
        base_paths = await self._base_paths(resolved_base)

        prepared: list[_PreparedFile] = []
        for change in changes:
            prepared.append(
                self._prepare(change, base_paths=base_paths, base_version=resolved_base)
            )

        # 正文先落 blob；失败事务回滚时 blob 成为无人引用的孤立内容，可按内容哈希复用。
        for change, item in zip(changes, prepared, strict=True):
            if item.action == "delete":
                continue
            assert change.content is not None
            await self._release.store_blob(change.content)

        submission_id = new_submission_id()
        now = utc_now_rfc3339()

        def work(conn: sqlite3.Connection) -> SubmissionReceipt:
            duplicates = self._find_duplicates(conn, node_id, prepared)
            aggregate = self._aggregate_key(prepared)
            conn.execute(
                "INSERT INTO kb_submission(submission_id, node_id, base_version, status,"
                " summary, dedupe_key, created_at) VALUES (?, ?, ?, 'pending', ?, ?, ?)",
                (submission_id, node_id, resolved_base, summary, aggregate, now),
            )
            conn.executemany(
                "INSERT INTO kb_submission_file(submission_id, path, action, blob_md5, size)"
                " VALUES (?, ?, ?, ?, ?)",
                [(submission_id, item.path, item.action, item.md5, item.size) for item in prepared],
            )
            return SubmissionReceipt(
                submission=self._load(conn, submission_id),
                duplicates=duplicates,
            )

        def save_originals() -> None:
            for change in changes:
                if change.content is not None:
                    self._release.save_original(change.path, change.content)

        async def persist(_: SubmissionReceipt) -> None:
            await asyncio.to_thread(save_originals)

        return cast(
            SubmissionReceipt, await self._writer.transaction(work, before_commit=persist)
        )

    # ------------------------------------------------------------------ 审核

    async def review(
        self,
        submission_id: str,
        *,
        status: str,
        comment: str | None,
        reviewed_by: str,
        before_commit: Callable[[Submission], Awaitable[None]] | None = None,
    ) -> Submission:
        if status not in _TERMINAL_STATUSES:
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS,
                "审核结果只能是 accepted 或 rejected",
                details={"field": "status", "value": status},
            )
        if comment is not None and len(comment) > MAX_REVIEW_COMMENT_LENGTH:
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS,
                "审核意见超过长度上限",
                details={
                    "field": "review_comment",
                    "max_length": MAX_REVIEW_COMMENT_LENGTH,
                },
            )

        def work(conn: sqlite3.Connection) -> Submission:
            row = conn.execute(
                "SELECT status FROM kb_submission WHERE submission_id = ?", (submission_id,)
            ).fetchone()
            if row is None:
                raise CogLinkError(
                    ErrorCode.E_NOT_FOUND,
                    "提交不存在",
                    details={"submission_id": submission_id},
                )
            current = cast(str, row["status"])
            if current in _TERMINAL_STATUSES:
                raise self._state_error(submission_id, current)
            conn.execute(
                "UPDATE kb_submission SET status = ?, reviewed_at = ?, reviewed_by = ?,"
                " review_comment = ? WHERE submission_id = ? AND status = 'pending'",
                (status, utc_now_rfc3339(), reviewed_by, comment, submission_id),
            )
            return self._load(conn, submission_id)

        return cast(Submission, await self._writer.transaction(work, before_commit=before_commit))

    # ------------------------------------------------------------------ 查询

    async def get(self, submission_id: str, *, scope_node_id: str | None = None) -> Submission:
        def read(conn: sqlite3.Connection) -> Submission:
            exists = conn.execute(
                "SELECT 1 FROM kb_submission WHERE submission_id = ?", (submission_id,)
            ).fetchone()
            if exists is None:
                # 带 scope 的读取（client 只能看本节点）对「不存在」与「别人的」给同一个 403，
                # 否则 404/403 的差异本身就泄露了 id 是否存在（SUB-003）。
                if scope_node_id is not None:
                    raise self._forbidden()
                raise CogLinkError(
                    ErrorCode.E_NOT_FOUND,
                    "提交不存在",
                    details={"submission_id": submission_id},
                )
            return self._load(conn, submission_id, scope_node_id=scope_node_id)

        return cast(Submission, await self._writer.transaction(read))

    async def list_submissions(
        self,
        *,
        node_id: str,
        status: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> SubmissionPage:
        if limit < 1 or limit > 200:
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS,
                "limit 必须在 1..200 之间",
                details={"field": "limit", "value": limit},
            )
        if status is not None and status not in {"pending", "accepted", "rejected"}:
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS,
                "status 不合法",
                details={"field": "status", "value": status},
            )

        def read(conn: sqlite3.Connection) -> SubmissionPage:
            params: list[object] = [node_id]
            where = "node_id = ?"
            if status is not None:
                where += " AND status = ?"
                params.append(status)
            if cursor is not None:
                anchor = conn.execute(
                    "SELECT created_at, node_id FROM kb_submission WHERE submission_id = ?",
                    (cursor,),
                ).fetchone()
                if anchor is None or cast(str, anchor["node_id"]) != node_id:
                    raise CogLinkError(
                        ErrorCode.E_INVALID_PARAMS,
                        "cursor 无效",
                        details={"field": "cursor"},
                    )
                where += " AND (created_at < ? OR (created_at = ? AND submission_id < ?))"
                params.extend([anchor["created_at"], anchor["created_at"], cursor])
            rows = conn.execute(
                "SELECT submission_id FROM kb_submission"
                f" WHERE {where} ORDER BY created_at DESC, submission_id DESC LIMIT ?",
                (*params, limit + 1),
            ).fetchall()
            ids = [cast(str, row["submission_id"]) for row in rows]
            page = ids[:limit]
            # 游标指向**本页最后一条**：下一页的查询是「早于游标」。
            # 指向 `ids[limit]` 会把下一条本身也排除掉，正好丢一页边界。
            next_cursor = page[-1] if len(ids) > limit else None
            pending_row = conn.execute(
                "SELECT COUNT(*) FROM kb_submission WHERE status = 'pending'"
            ).fetchone()
            pending_total = 0 if pending_row is None else int(pending_row[0])
            return SubmissionPage(
                submissions=tuple(self._load(conn, item) for item in page),
                next_cursor=next_cursor,
                pending_total=pending_total,
            )

        return cast(SubmissionPage, await self._writer.transaction(read))

    # ------------------------------------------------------------ apply-to-draft

    async def apply_to_draft(
        self,
        submission_id: str,
        *,
        expected_revision: int | None = None,
        updated_by: str,
        before_commit: Callable[[Draft], Awaitable[None]] | None = None,
    ) -> Draft:
        submission = await self.get(submission_id)
        if submission.status != "accepted":
            raise self._state_error(submission_id, submission.status)
        if submission.published_version is not None:
            raise CogLinkError(
                ErrorCode.E_KB_SUBMISSION_STATE,
                "提交已随版本发布，不能再次加入待发布",
                hint="选择一份尚未发布的新提交；已发布内容不会也不应被重新回灌",
                details={
                    "submission_id": submission_id,
                    "published_version": submission.published_version,
                },
            )
        if submission.staged_at is not None:
            # 幂等：已经加入当前草稿的提交不再重复写文件/递增 revision。
            return await self._draft.get_draft()

        changes = [
            DraftChange(
                path=item.path,
                action=item.action,
                md5=item.md5,
                size=item.size,
            )
            for item in submission.files
        ]
        staged_at = utc_now_rfc3339()

        def after_apply(conn: sqlite3.Connection, new_revision: int) -> None:
            updated = conn.execute(
                "UPDATE kb_submission SET staged_at = ?, staged_revision = ?"
                " WHERE submission_id = ? AND status = 'accepted'"
                " AND staged_at IS NULL AND published_version IS NULL",
                (staged_at, new_revision, submission_id),
            ).rowcount
            if updated != 1:
                # 并发第二次 apply / 刚好被发布：整笔草稿事务回滚，不重复 bump revision。
                raise CogLinkError(
                    ErrorCode.E_KB_SUBMISSION_STATE,
                    "提交状态在加入待发布时发生变化，请刷新后重试",
                    details={"submission_id": submission_id},
                )

        return await self._draft.apply_changes(
            changes,
            expected_revision=expected_revision,
            expected_base_version=submission.base_version,
            updated_by=updated_by,
            before_commit=before_commit,
            after_apply=after_apply,
        )

    # -------------------------------------------------------------- 内部实现

    async def _resolve_base(self, base_version: str | None) -> str | None:
        latest = await self._release.latest()
        latest_version = None if latest is None else latest.version
        if base_version is None:
            return latest_version
        await self._release.get_manifest(base_version)
        # 版本已存在即说明不超过 current（latest 就是最大版本）；不另做字符串比较。
        return base_version

    async def _base_paths(self, base_version: str | None) -> frozenset[str]:
        if base_version is None:
            return frozenset()
        manifest = await self._release.get_manifest(base_version)
        return frozenset(item.path for item in manifest.files)

    def _prepare(
        self,
        change: SubmissionChange,
        *,
        base_paths: frozenset[str],
        base_version: str | None,
    ) -> _PreparedFile:
        if change.action not in _SUBMISSION_ACTIONS:
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS,
                f"不支持的动作：{change.action}",
                details={"field": "action", "path": change.path},
            )
        if change.action == "delete":
            if change.content is not None:
                raise CogLinkError(
                    ErrorCode.E_INVALID_PARAMS,
                    "delete 不能携带正文",
                    details={"field": "content", "path": change.path},
                )
            if change.path not in base_paths:
                raise CogLinkError(
                    ErrorCode.E_KB_PATH_MISSING,
                    "删除的路径不在 base_version 清单中",
                    hint="确认 base_version 与路径；删除不存在的文件不会产生有效提交",
                    details={
                        "path": change.path,
                        "base_version": base_version,
                    },
                )
            return _PreparedFile(
                path=change.path,
                action="delete",
                md5=None,
                size=None,
                dedupe_key=self._dedupe_key(change.path, None),
            )

        if change.content is None:
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS,
                "add/modify 必须携带正文",
                details={"field": "content", "path": change.path},
            )
        size = len(change.content)
        if size > self._max_file_bytes:
            raise CogLinkError(
                ErrorCode.E_PAYLOAD_TOO_LARGE,
                "单个文件超过大小上限",
                details={"path": change.path, "size": size, "max_bytes": self._max_file_bytes},
            )
        actual_md5 = hashlib.md5(change.content).hexdigest()
        if change.md5 is not None and change.md5 != actual_md5:
            raise CogLinkError(
                ErrorCode.E_KB_HASH_MISMATCH,
                "提交声明的 MD5 与正文不一致",
                hint="重新计算正文哈希后重试；不要信任调用方自报的哈希",
                details={"path": change.path, "expected": change.md5, "actual": actual_md5},
            )
        dedupe = self._dedupe_key(change.path, actual_md5)
        if change.dedupe_key is not None and change.dedupe_key != dedupe:
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS,
                "提交声明的 dedupe_key 与内容不一致",
                details={"field": "dedupe_key", "path": change.path},
            )
        return _PreparedFile(
            path=change.path,
            action=change.action,
            md5=actual_md5,
            size=size,
            dedupe_key=dedupe,
        )

    def _find_duplicates(
        self,
        conn: sqlite3.Connection,
        node_id: str,
        prepared: Sequence[_PreparedFile],
    ) -> tuple[dict[str, str], ...]:
        existing: dict[str, str] = {}
        rows = conn.execute(
            "SELECT submission_id FROM kb_submission"
            " WHERE node_id = ? AND status != 'rejected'"
            " ORDER BY rowid",
            (node_id,),
        ).fetchall()
        for row in rows:
            submission_id = cast(str, row["submission_id"])
            files = conn.execute(
                "SELECT path, blob_md5 FROM kb_submission_file WHERE submission_id = ?",
                (submission_id,),
            ).fetchall()
            for item in files:
                key = self._dedupe_key(cast(str, item["path"]), cast(str | None, item["blob_md5"]))
                existing.setdefault(key, submission_id)

        duplicates: list[dict[str, str]] = []
        for item in prepared:
            match = existing.get(item.dedupe_key)
            if match is not None:
                duplicates.append({"path": item.path, "existing_submission_id": match})
        return tuple(duplicates)

    def _load(
        self,
        conn: sqlite3.Connection,
        submission_id: str,
        *,
        scope_node_id: str | None = None,
    ) -> Submission:
        row = conn.execute(
            "SELECT submission_id, node_id, base_version, status, summary, created_at,"
            " reviewed_at, reviewed_by, review_comment, staged_at, staged_revision,"
            " published_version FROM kb_submission"
            " WHERE submission_id = ?",
            (submission_id,),
        ).fetchone()
        if row is None:  # pragma: no cover - 调用前已检查
            raise CogLinkError(
                ErrorCode.E_NOT_FOUND,
                "提交不存在",
                details={"submission_id": submission_id},
            )
        node_id = cast(str, row["node_id"])
        if scope_node_id is not None and node_id != scope_node_id:
            raise self._forbidden()
        files = conn.execute(
            "SELECT path, action, blob_md5, size FROM kb_submission_file"
            " WHERE submission_id = ? ORDER BY path",
            (submission_id,),
        ).fetchall()
        return Submission(
            submission_id=cast(str, row["submission_id"]),
            node_id=node_id,
            base_version=cast(str | None, row["base_version"]),
            status=cast(str, row["status"]),
            summary=cast(str, row["summary"]),
            created_at=cast(str, row["created_at"]),
            reviewed_at=cast(str | None, row["reviewed_at"]),
            reviewed_by=cast(str | None, row["reviewed_by"]),
            review_comment=cast(str | None, row["review_comment"]),
            staged_at=cast(str | None, row["staged_at"]),
            staged_revision=cast(int | None, row["staged_revision"]),
            published_version=cast(str | None, row["published_version"]),
            files=tuple(
                SubmissionFile(
                    path=cast(str, item["path"]),
                    action=cast(str, item["action"]),
                    md5=cast(str | None, item["blob_md5"]),
                    size=cast(int | None, item["size"]),
                    dedupe_key=self._dedupe_key(
                        cast(str, item["path"]), cast(str | None, item["blob_md5"])
                    ),
                )
                for item in files
            ),
        )

    @staticmethod
    def _dedupe_key(path: str, content_md5: str | None) -> str:
        payload = f"{path}\x00{content_md5 or ''}".encode()
        return hashlib.md5(payload).hexdigest()

    @classmethod
    def _aggregate_key(cls, files: Sequence[_PreparedFile]) -> str:
        if len(files) == 1:
            return files[0].dedupe_key
        joined = "\n".join(sorted(item.dedupe_key for item in files))
        return hashlib.md5(joined.encode()).hexdigest()

    @staticmethod
    def _state_error(submission_id: str, status: str) -> CogLinkError:
        return CogLinkError(
            ErrorCode.E_KB_SUBMISSION_STATE,
            f"提交已是终态 {status}，不能再次审核或纳入草稿",
            hint="终态不可迁移；需要修改请创建新提交",
            details={"submission_id": submission_id, "status": status},
        )

    @staticmethod
    def _forbidden() -> CogLinkError:
        return CogLinkError(
            ErrorCode.E_AUTH_FORBIDDEN,
            "无权查看该提交",
            hint="client 只能读取本节点创建的提交",
        )
