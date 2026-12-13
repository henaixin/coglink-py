"""中心端唯一草稿的 CRUD 与 revision（P3-03；`11` §4.3、§3.3）。

草稿只有一行（`draft_id=1`），`revision` 每次修改 +1。所有修改必须带
`expected_revision`，不匹配返回 `E_KB_REVISION_CONFLICT`，并且**不改任何行**。
发布后的清空由 `ReleaseService` 负责；本模块只管编辑期。

`base_version` 在草稿行首次创建时固定为当前最新发布版本。发布事务把它推进到新版本；
之后基于旧基线的提交在 apply-to-draft 时会被判基线冲突（SUB-004~007 之外的基线用例）。
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import cast

from coglink.center.knowledge.paths import validate_relative_path
from coglink.center.knowledge.release import ReleaseService
from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.time import utc_now_rfc3339
from coglink.protocol.errors import ErrorCode

__all__ = ["Draft", "DraftChange", "DraftFile", "DraftService"]

_DRAFT_ACTIONS = frozenset({"add", "modify", "delete"})


@dataclass(frozen=True, slots=True)
class DraftFile:
    path: str
    action: str
    blob_md5: str | None
    size: int | None
    updated_at: str

    def to_wire(self) -> dict[str, object]:
        return {
            "path": self.path,
            "action": self.action,
            "md5": self.blob_md5,
            "size": self.size,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True, slots=True)
class Draft:
    base_version: str | None
    revision: int
    updated_by: str | None
    updated_at: str | None
    files: tuple[DraftFile, ...]

    def to_wire(self) -> dict[str, object]:
        return {
            "base_version": self.base_version,
            "revision": self.revision,
            "updated_by": self.updated_by,
            "updated_at": self.updated_at,
            "files": [item.to_wire() for item in self.files],
        }


@dataclass(frozen=True, slots=True)
class DraftChange:
    """apply-to-draft 使用的最小变化单元；正文已在 `kb_blob` 里。"""

    path: str
    action: str
    md5: str | None
    size: int | None


class DraftService:
    """草稿读写；所有写都经 knowledge 库的单写者队列。"""

    def __init__(self, writer: SingleWriter, release: ReleaseService) -> None:
        self._writer = writer
        self._release = release

    async def get_draft(self) -> Draft:
        def read(conn: sqlite3.Connection) -> Draft:
            return self._read_draft(conn)

        return cast(Draft, await self._writer.transaction(read))

    async def put_file(
        self,
        *,
        path: str,
        content: bytes,
        expected_revision: int,
        updated_by: str,
        before_commit: Callable[[Draft], Awaitable[None]] | None = None,
    ) -> Draft:
        """新增或覆盖一个草稿文件；动作按当前基线推导为 add/modify。

        `before_commit` 在业务事务提交前执行（管理面用它写审计）；抛错则整体回滚。
        """
        validate_relative_path(path)
        blob = await self._release.store_blob(content)

        def work(conn: sqlite3.Connection) -> Draft:
            base_version, revision = self._check_revision(conn, expected_revision)
            self._ensure_row(conn, base_version, updated_by)
            action = "modify" if self._in_base(conn, base_version, path) else "add"
            now = utc_now_rfc3339()
            conn.execute(
                "INSERT INTO kb_draft_file(path, action, blob_md5, size, updated_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(path) DO UPDATE SET"
                " action = excluded.action, blob_md5 = excluded.blob_md5,"
                " size = excluded.size, updated_at = excluded.updated_at",
                (path, action, blob.md5, blob.size, now),
            )
            self._bump(conn, revision, expected_revision, updated_by, now)
            return self._read_draft(conn)

        async def persist(draft: Draft) -> None:
            if before_commit is not None:
                await before_commit(draft)
            await asyncio.to_thread(self._release.save_original, path, content)

        return cast(Draft, await self._writer.transaction(work, before_commit=persist))

    async def delete_file(
        self,
        *,
        path: str,
        expected_revision: int,
        updated_by: str,
        before_commit: Callable[[Draft], Awaitable[None]] | None = None,
    ) -> Draft:
        """从草稿删除：基线里没有的 add 直接撤销，基线里有的标 delete。"""
        validate_relative_path(path)

        def work(conn: sqlite3.Connection) -> Draft:
            base_version, revision = self._check_revision(conn, expected_revision)
            in_base = self._in_base(conn, base_version, path)
            existing = conn.execute(
                "SELECT action FROM kb_draft_file WHERE path = ?", (path,)
            ).fetchone()
            if not in_base and existing is None:
                raise CogLinkError(
                    ErrorCode.E_KB_PATH_MISSING,
                    "草稿与该基线里都没有这个路径",
                    hint="先确认路径；删除一个不存在的文件不会产生有效提交",
                    details={"path": path, "base_version": base_version},
                )

            self._ensure_row(conn, base_version, updated_by)
            now = utc_now_rfc3339()
            if not in_base and existing is not None and cast(str, existing["action"]) == "add":
                conn.execute("DELETE FROM kb_draft_file WHERE path = ?", (path,))
            else:
                conn.execute(
                    "INSERT INTO kb_draft_file(path, action, blob_md5, size, updated_at)"
                    " VALUES (?, 'delete', NULL, NULL, ?)"
                    " ON CONFLICT(path) DO UPDATE SET"
                    " action = 'delete', blob_md5 = NULL, size = NULL,"
                    " updated_at = excluded.updated_at",
                    (path, now),
                )
            self._bump(conn, revision, expected_revision, updated_by, now)
            return self._read_draft(conn)

        return cast(Draft, await self._writer.transaction(work, before_commit=before_commit))

    async def apply_changes(
        self,
        changes: Sequence[DraftChange],
        *,
        expected_revision: int | None,
        expected_base_version: str | None,
        updated_by: str,
        before_commit: Callable[[Draft], Awaitable[None]] | None = None,
        after_apply: Callable[[sqlite3.Connection, int], None] | None = None,
    ) -> Draft:
        """把一组变化原子地写入草稿；`expected_base_version` 用于 apply-to-draft 的基线检查。

        `after_apply` 在草稿行与 revision 更新之后、事务提交之前执行，供审核流程把
        `kb_submission.staged_revision` 与草稿 revision 绑定；抛错则整笔回滚。
        """

        def work(conn: sqlite3.Connection) -> Draft:
            base_version, revision = self._read_meta(conn)
            if expected_revision is not None and expected_revision != revision:
                raise self._revision_conflict(expected_revision, revision)
            if expected_base_version != base_version:
                raise CogLinkError(
                    ErrorCode.E_KB_BASE_VERSION_CONFLICT,
                    "提交基线已落后于当前草稿基线",
                    hint="等待下一次发布后重新提交，或由管理员处理基线冲突",
                    details={
                        "submission_base": expected_base_version,
                        "draft_base": base_version,
                    },
                )
            self._ensure_row(conn, base_version, updated_by)
            now = utc_now_rfc3339()
            for item in changes:
                validate_relative_path(item.path)
                if item.action not in _DRAFT_ACTIONS:
                    raise CogLinkError(
                        ErrorCode.E_INVALID_PARAMS,
                        f"不支持的草稿动作：{item.action}",
                        details={"path": item.path, "action": item.action},
                    )
                if item.action == "delete":
                    if self._in_base(conn, base_version, item.path):
                        conn.execute(
                            "INSERT INTO kb_draft_file(path, action, blob_md5, size, updated_at)"
                            " VALUES (?, 'delete', NULL, NULL, ?)"
                            " ON CONFLICT(path) DO UPDATE SET"
                            " action = 'delete', blob_md5 = NULL, size = NULL,"
                            " updated_at = excluded.updated_at",
                            (item.path, now),
                        )
                    else:
                        conn.execute("DELETE FROM kb_draft_file WHERE path = ?", (item.path,))
                    continue
                if item.md5 is None or item.size is None:
                    raise CogLinkError(
                        ErrorCode.E_INTERNAL,
                        "草稿变化缺少正文引用",
                        details={"path": item.path},
                    )
                action = "modify" if self._in_base(conn, base_version, item.path) else "add"
                conn.execute(
                    "INSERT INTO kb_draft_file(path, action, blob_md5, size, updated_at)"
                    " VALUES (?, ?, ?, ?, ?)"
                    " ON CONFLICT(path) DO UPDATE SET"
                    " action = excluded.action, blob_md5 = excluded.blob_md5,"
                    " size = excluded.size, updated_at = excluded.updated_at",
                    (item.path, action, item.md5, item.size, now),
                )

            conn.execute(
                "UPDATE kb_draft SET revision = ?, updated_by = ?, updated_at = ?"
                " WHERE draft_id = 1",
                (revision + 1, updated_by, now),
            )
            if after_apply is not None:
                after_apply(conn, revision + 1)
            return self._read_draft(conn)

        return cast(Draft, await self._writer.transaction(work, before_commit=before_commit))

    # -------------------------------------------------------------- 内部实现

    def _read_draft(self, conn: sqlite3.Connection) -> Draft:
        base_version, revision = self._read_meta(conn)
        row = conn.execute(
            "SELECT updated_by, updated_at FROM kb_draft WHERE draft_id = 1"
        ).fetchone()
        rows = conn.execute(
            "SELECT path, action, blob_md5, size, updated_at FROM kb_draft_file"
        ).fetchall()
        files = tuple(
            sorted(
                (
                    DraftFile(
                        path=cast(str, item["path"]),
                        action=cast(str, item["action"]),
                        blob_md5=cast(str | None, item["blob_md5"]),
                        size=cast(int | None, item["size"]),
                        updated_at=cast(str, item["updated_at"]),
                    )
                    for item in rows
                ),
                key=lambda value: value.path.encode("utf-8"),
            )
        )
        return Draft(
            base_version=base_version,
            revision=revision,
            updated_by=None if row is None else cast(str, row["updated_by"]),
            updated_at=None if row is None else cast(str, row["updated_at"]),
            files=files,
        )

    def _read_meta(self, conn: sqlite3.Connection) -> tuple[str | None, int]:
        row = conn.execute(
            "SELECT base_version, revision FROM kb_draft WHERE draft_id = 1"
        ).fetchone()
        if row is None:
            current = conn.execute(
                "SELECT version FROM kb_release ORDER BY major DESC, minor DESC LIMIT 1"
            ).fetchone()
            return (None if current is None else cast(str, current["version"]), 1)
        return cast(str | None, row["base_version"]), cast(int, row["revision"])

    def _check_revision(self, conn: sqlite3.Connection, expected: int) -> tuple[str | None, int]:
        base_version, actual = self._read_meta(conn)
        if expected != actual:
            raise self._revision_conflict(expected, actual)
        return base_version, actual

    def _ensure_row(
        self, conn: sqlite3.Connection, base_version: str | None, updated_by: str
    ) -> None:
        conn.execute(
            "INSERT INTO kb_draft(draft_id, base_version, revision, updated_by, updated_at)"
            " VALUES (1, ?, 1, ?, ?)"
            " ON CONFLICT(draft_id) DO NOTHING",
            (base_version, updated_by, utc_now_rfc3339()),
        )

    @staticmethod
    def _bump(
        conn: sqlite3.Connection,
        revision: int,
        expected_revision: int,
        updated_by: str,
        now: str,
    ) -> None:
        if revision != expected_revision:  # pragma: no cover - 由 _check_revision 保证
            raise DraftService._revision_conflict(expected_revision, revision)
        conn.execute(
            "UPDATE kb_draft SET revision = ?, updated_by = ?, updated_at = ? WHERE draft_id = 1",
            (revision + 1, updated_by, now),
        )

    @staticmethod
    def _in_base(conn: sqlite3.Connection, base_version: str | None, path: str) -> bool:
        if base_version is None:
            return False
        row = conn.execute(
            "SELECT 1 FROM kb_release_file AS f"
            " JOIN kb_release AS r ON r.release_id = f.release_id"
            " WHERE r.version = ? AND f.path = ?",
            (base_version, path),
        ).fetchone()
        return row is not None

    @staticmethod
    def _revision_conflict(expected: int, actual: int) -> CogLinkError:
        return CogLinkError(
            ErrorCode.E_KB_REVISION_CONFLICT,
            "草稿已被其他修改更新，revision 不匹配",
            hint="重新读取草稿后基于最新 revision 重试",
            details={"expected_revision": expected, "actual_revision": actual},
        )
