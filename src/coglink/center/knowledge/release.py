"""知识库发布事务与完整清单（P3-01；`04` §3.2/§3.4、`11` §3.3/§5）。

一次发布在**一个** `BEGIN IMMEDIATE` 里完成：分配版本、写 `kb_release` 与完整
`kb_release_file` 清单、清空本次发布涉及的草稿行。任何一步失败整体回滚，不产生版本、
不留下半个 release（KB-001/004）。

已发布版本不可变：每次发布保存的是**完整清单**，不是 changes；删除通过比较两份完整
清单得出。草稿基线在事务内与当前最新版本比对，不一致返回
`E_KB_BASE_VERSION_CONFLICT`（KB-005 / PUB-001）。

首发规则（`specs/R3-P3.md` §2 注 3）：空库必须至少含一个 bootstrap 文档；空草稿在
非首发时返回 `E_INVALID_PARAMS`（PUB-002）。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import sqlite3
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Final, cast

from coglink.center.knowledge.manifest import ManifestFile, manifest_md5
from coglink.center.knowledge.paths import validate_relative_path
from coglink.common.atomic_write import atomic_write_bytes
from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.ids import new_release_id
from coglink.common.time import utc_now_rfc3339
from coglink.kb.paths import ensure_within_root
from coglink.kb.version import next_version, parse_version
from coglink.kb.workspace import document_id
from coglink.protocol.errors import ErrorCode

__all__ = [
    "BlobRef",
    "FileChange",
    "ReleaseManifest",
    "ReleaseRecord",
    "ReleaseService",
]

_DRAFT_ACTIONS: Final = frozenset({"add", "modify", "delete"})


# --------------------------------------------------------------------- 值对象


@dataclass(frozen=True, slots=True)
class BlobRef:
    """`kb_blob` 里的一行：正文按内容哈希去重。"""

    md5: str
    size: int


@dataclass(frozen=True, slots=True)
class ReleaseRecord:
    """发布成功后返回的不可变记录（对应 `11` §6.4 的响应字段）。"""

    release_id: str
    version: str
    base_version: str | None
    manifest_md5: str
    file_count: int
    size: int
    created_at: str
    created_by: str
    summary: str


@dataclass(frozen=True, slots=True)
class ReleaseManifest:
    """某个已发布版本的完整清单。"""

    version: str
    manifest_md5: str
    files: tuple[ManifestFile, ...]


@dataclass(frozen=True, slots=True)
class FileChange:
    """两份完整清单之间的一个变化（`11` §6.2 的 changes 元素）。

    `delete` 不带 md5/size——目标清单里没有这个文件，带上旧哈希只会让调用方
    误以为切换后还要校验它。
    """

    path: str
    action: str
    md5: str | None
    size: int | None


@dataclass(frozen=True, slots=True)
class _DraftFile:
    path: str
    action: str
    blob_md5: str | None
    size: int | None


@dataclass(frozen=True, slots=True)
class _DraftSnapshot:
    base_version: str | None
    revision: int
    files: tuple[_DraftFile, ...]


@dataclass(frozen=True, slots=True)
class _CurrentRelease:
    release_id: str
    version: str


# ----------------------------------------------------------------------- 服务


class ReleaseService:
    """在 knowledge 库上执行发布事务；所有写都经 `SingleWriter`。"""

    def __init__(self, writer: SingleWriter) -> None:
        self._writer = writer
        self._data_dir = writer.database_path.parent.resolve()

    def _original_path(self, path: str) -> Path:
        filename = validate_relative_path(path).rsplit("/", 1)[-1]
        root = ensure_within_root(self._data_dir, "kb/originals")
        return ensure_within_root(root, f"{document_id('center', path)}/{filename}")

    @asynccontextmanager
    async def originals(self, files: Sequence[tuple[str, bytes]]) -> AsyncIterator[None]:
        """在 SQLite 写者的队列内暂存、安装原文，审计或提交失败时恢复。"""
        context = self._replace_originals(files)

        async def restore(
            exc_type: type[BaseException] | None,
            exc: BaseException | None,
            traceback: TracebackType | None,
        ) -> None:
            await asyncio.to_thread(context.__exit__, exc_type, exc, traceback)

        async with AsyncExitStack() as stack:
            await asyncio.to_thread(context.__enter__)
            stack.push_async_exit(restore)
            yield

    @contextmanager
    def _replace_originals(self, files: Sequence[tuple[str, bytes]]) -> Iterator[None]:
        if not files:
            yield
            return

        # 每个原文的暂存文件与目标同目录，支持同文件系统上的原子替换。
        staged: list[tuple[str, Path, Path, Path | None]] = []
        installed: list[tuple[Path, Path | None]] = []
        temporary_dirs: list[Path] = []
        created_dirs: list[Path] = []
        preserve_backups = False
        try:
            for path, content in files:
                target = self._original_path(path)
                if not target.parent.is_dir():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    created_dirs.append(target.parent)
                temporary = Path(tempfile.mkdtemp(prefix=".upload-", dir=target.parent))
                temporary_dirs.append(temporary)
                new = temporary / "original"
                atomic_write_bytes(new, content, mode=0o600)
                backup = temporary / "previous"
                try:
                    os.link(target, backup, follow_symlinks=False)
                except FileNotFoundError:
                    staged.append((path, target, new, None))
                else:
                    staged.append((path, target, new, backup))
            for staged_path, target, new, previous in staged:
                path = staged_path
                os.replace(new, target)
                installed.append((target, previous))
        except OSError as exc:
            preserve_backups = True
            self._restore_originals(installed)
            preserve_backups = False
            raise CogLinkError(
                ErrorCode.E_INTERNAL,
                "保存知识库原文失败",
                details={"path": path, "reason": "original_write_failed"},
            ) from exc
        else:
            try:
                yield
            except BaseException:
                preserve_backups = True
                self._restore_originals(installed)
                preserve_backups = False
                raise
        finally:
            if not preserve_backups:
                for temporary in temporary_dirs:
                    shutil.rmtree(temporary, ignore_errors=True)
                for directory in created_dirs:
                    with suppress(OSError):
                        directory.rmdir()

    @staticmethod
    def _restore_originals(installed: Sequence[tuple[Path, Path | None]]) -> None:
        for target, backup in reversed(installed):
            if backup is None:
                target.unlink(missing_ok=True)
            else:
                os.replace(backup, target)

    # ------------------------------------------------------------------ 写

    async def store_blob(self, content: bytes) -> BlobRef:
        """按 MD5 去重写入正文；同一内容重复写不覆盖已有行。"""
        digest = hashlib.md5(content).hexdigest()
        now = utc_now_rfc3339()

        def write(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT OR IGNORE INTO kb_blob(md5, content, size, created_at) VALUES (?, ?, ?, ?)",
                (digest, content, len(content), now),
            )

        await self._writer.transaction(write)
        return BlobRef(md5=digest, size=len(content))

    async def publish(
        self,
        *,
        summary: str,
        created_by: str,
        before_commit: Callable[[ReleaseRecord], Awaitable[None]] | None = None,
    ) -> ReleaseRecord:
        """把当前草稿发布成一个新版本；失败时库内状态不变。

        `before_commit` 在发布事务提交前执行（管理面用它写审计）；抛错则整体回滚，
        不会留下半个版本，也不会清空草稿。
        """
        snapshot = await self._read_draft()

        def work(conn: sqlite3.Connection) -> ReleaseRecord:
            return self._publish_in_transaction(conn, snapshot, summary, created_by)

        return cast(
            ReleaseRecord, await self._writer.transaction(work, before_commit=before_commit)
        )

    # ------------------------------------------------------------------ 读

    async def get_manifest(self, version: str) -> ReleaseManifest:
        """读取完整 manifest，并校验落库哈希与清单一致。"""

        def read(conn: sqlite3.Connection) -> ReleaseManifest:
            row = self._release_row(conn, version)
            release_id = cast(str, row["release_id"])
            files = self._load_release_files(conn, release_id)
            stored = cast(str, row["manifest_md5"])
            computed = manifest_md5(files)
            if computed != stored:
                raise CogLinkError(
                    ErrorCode.E_INTERNAL,
                    "已发布版本的 manifest 与文件清单不一致",
                    details={"version": version, "stored": stored, "computed": computed},
                )
            return ReleaseManifest(version=version, manifest_md5=stored, files=files)

        return cast(ReleaseManifest, await self._writer.transaction(read))

    async def latest(self) -> ReleaseRecord | None:
        """读当前最新版本；空库返回 `None`（`GET releases/current` 的 404 分支）。"""

        def read(conn: sqlite3.Connection) -> ReleaseRecord | None:
            row = conn.execute(
                "SELECT release_id, version, base_version, manifest_md5, created_at,"
                " created_by, summary FROM kb_release ORDER BY major DESC, minor DESC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            release_id = cast(str, row["release_id"])
            files = self._load_release_files(conn, release_id)
            return ReleaseRecord(
                release_id=release_id,
                version=cast(str, row["version"]),
                base_version=cast(str | None, row["base_version"]),
                manifest_md5=cast(str, row["manifest_md5"]),
                file_count=len(files),
                size=sum(item.size for item in files),
                created_at=cast(str, row["created_at"]),
                created_by=cast(str, row["created_by"]),
                summary=cast(str, row["summary"]),
            )

        return cast(ReleaseRecord | None, await self._writer.transaction(read))

    async def diff(self, from_version: str | None, to_version: str) -> tuple[FileChange, ...]:
        """比较两份完整清单；`None` 返回空变化，未知版本由调用方决定是否降级。"""
        if from_version is None:
            return ()
        source = {item.path: item for item in (await self.get_manifest(from_version)).files}
        target = {item.path: item for item in (await self.get_manifest(to_version)).files}
        changes: list[FileChange] = []
        for path in sorted(set(source) | set(target), key=lambda value: value.encode("utf-8")):
            before = source.get(path)
            after = target.get(path)
            if before is None and after is not None:
                changes.append(FileChange(path=path, action="add", md5=after.md5, size=after.size))
            elif before is not None and after is None:
                changes.append(FileChange(path=path, action="delete", md5=None, size=None))
            elif before is not None and after is not None and before.md5 != after.md5:
                changes.append(
                    FileChange(path=path, action="modify", md5=after.md5, size=after.size)
                )
        return tuple(changes)

    async def released_original(self, path: str, md5: str) -> bytes:
        """用清单哈希确认磁盘原文，兼容旧版本、备份恢复和后续上传。"""
        try:
            original = self._original_path(path).read_bytes()
        except (OSError, CogLinkError):
            pass
        else:
            if hashlib.md5(original).hexdigest() == md5:
                return original
        return await self.blob_content(md5)

    async def blob_content(self, md5: str) -> bytes:
        """按内容哈希取正文；发布清单里的引用必须存在，缺失即内部不一致。"""

        row = await self._writer.fetch_one("SELECT content FROM kb_blob WHERE md5 = ?", (md5,))
        if row is None:
            raise CogLinkError(
                ErrorCode.E_INTERNAL,
                "发布清单引用了不存在的正文",
                details={"md5": md5},
            )
        return cast(bytes, row["content"])

    @staticmethod
    def _release_row(conn: sqlite3.Connection, version: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT release_id, version, base_version, manifest_md5, created_at,"
            " created_by, summary FROM kb_release WHERE version = ?",
            (version,),
        ).fetchone()
        if row is None:
            raise CogLinkError(
                ErrorCode.E_KB_VERSION_NOT_FOUND,
                f"知识库版本不存在：{version}",
                details={"version": version},
            )
        return cast(sqlite3.Row, row)

    # -------------------------------------------------------------- 内部实现

    async def _read_draft(self) -> _DraftSnapshot:
        """一次查询取走草稿元数据与全部文件行，避免两条语句之间被写入插队。"""
        rows = await self._writer.fetch_all(
            "SELECT (SELECT base_version FROM kb_draft WHERE draft_id = 1) AS base_version,"
            " (SELECT revision FROM kb_draft WHERE draft_id = 1) AS revision,"
            " f.path AS path, f.action AS action, f.blob_md5 AS blob_md5, f.size AS size"
            " FROM (SELECT 1 AS one) AS dummy"
            " LEFT JOIN kb_draft_file AS f ON 1 = 1"
            " ORDER BY f.path"
        )
        if not rows:  # pragma: no cover - 子查询保证至少一行
            return _DraftSnapshot(base_version=None, revision=1, files=())
        head = rows[0]
        base_version = cast(str | None, head["base_version"])
        revision = cast(int | None, head["revision"]) or 1
        files: list[_DraftFile] = []
        for row in rows:
            path = cast(str | None, row["path"])
            if path is None:  # LEFT JOIN 的空文件行
                continue
            action = cast(str, row["action"])
            if action not in _DRAFT_ACTIONS:
                raise CogLinkError(
                    ErrorCode.E_INTERNAL,
                    f"草稿动作不合法：{action}",
                    details={"path": path, "action": action},
                )
            files.append(
                _DraftFile(
                    path=path,
                    action=action,
                    blob_md5=cast(str | None, row["blob_md5"]),
                    size=cast(int | None, row["size"]),
                )
            )
        return _DraftSnapshot(
            base_version=base_version,
            revision=revision,
            files=tuple(files),
        )

    def _publish_in_transaction(
        self,
        conn: sqlite3.Connection,
        snapshot: _DraftSnapshot,
        summary: str,
        created_by: str,
    ) -> ReleaseRecord:
        current = self._current_release(conn)
        latest_version = None if current is None else current.version

        if snapshot.base_version != latest_version:
            raise CogLinkError(
                ErrorCode.E_KB_BASE_VERSION_CONFLICT,
                f"草稿基线 {snapshot.base_version or '无'} 已落后于当前版本"
                f" {latest_version or '无'}",
                hint="刷新草稿并重新解决冲突后再发布",
                details={
                    "base_version": snapshot.base_version,
                    "latest_version": latest_version,
                },
            )

        if not snapshot.files:
            reason = "bootstrap_required" if current is None else "empty_draft"
            message = (
                "空库首发至少需要一个 bootstrap 文档" if current is None else "草稿为空，无法发布"
            )
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS,
                message,
                details={"reason": reason},
            )

        files = self._apply_draft(conn, current, snapshot.files)
        if not files and current is None:
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS,
                "空库首发至少需要一个 bootstrap 文档",
                details={"reason": "bootstrap_required"},
            )

        ordered = tuple(sorted(files.values(), key=lambda item: item.path.encode("utf-8")))
        digest = manifest_md5(ordered)
        version = next_version(latest_version)
        release_id = new_release_id()
        created_at = utc_now_rfc3339()
        total_size = sum(item.size for item in ordered)
        major, minor = parse_version(version)

        conn.execute(
            "INSERT INTO kb_release(release_id, major, minor, version, base_version,"
            " summary, manifest_md5, created_by, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                release_id,
                major,
                minor,
                version,
                latest_version,
                summary,
                digest,
                created_by,
                created_at,
            ),
        )
        conn.executemany(
            "INSERT INTO kb_release_file(release_id, path, blob_md5, size) VALUES (?, ?, ?, ?)",
            [(release_id, item.path, item.md5, item.size) for item in ordered],
        )
        # R22：本次发布包含“已暂存且草稿 revision <= 发布快照”的提交；
        # 审核通过但还没加入待发布的（staged_at IS NULL）不标记，仍可后续加入下一版。
        conn.execute(
            "UPDATE kb_submission SET published_version = ?"
            " WHERE staged_at IS NOT NULL AND published_version IS NULL"
            " AND staged_revision IS NOT NULL AND staged_revision <= ?",
            (version, snapshot.revision),
        )
        self._clear_published_draft(conn, snapshot.files, version, created_by, created_at)

        return ReleaseRecord(
            release_id=release_id,
            version=version,
            base_version=latest_version,
            manifest_md5=digest,
            file_count=len(ordered),
            size=total_size,
            created_at=created_at,
            created_by=created_by,
            summary=summary,
        )

    def _apply_draft(
        self,
        conn: sqlite3.Connection,
        current: _CurrentRelease | None,
        draft_files: Sequence[_DraftFile],
    ) -> dict[str, ManifestFile]:
        """以当前版本完整清单为基线，应用草稿的 add/modify/delete。"""
        files: dict[str, ManifestFile] = {}
        if current is not None:
            for item in self._load_release_files(conn, current.release_id):
                files[item.path] = item

        for draft in draft_files:
            if draft.action == "delete":
                files.pop(draft.path, None)
                continue
            if draft.blob_md5 is None or draft.size is None:
                raise CogLinkError(
                    ErrorCode.E_INTERNAL,
                    "草稿文件缺少正文引用",
                    details={"path": draft.path},
                )
            row = conn.execute(
                "SELECT size FROM kb_blob WHERE md5 = ?", (draft.blob_md5,)
            ).fetchone()
            if row is None:
                raise CogLinkError(
                    ErrorCode.E_INVALID_PARAMS,
                    "草稿引用了不存在的正文",
                    details={"reason": "blob_missing", "path": draft.path},
                )
            blob_size = cast(int, row["size"])
            if blob_size != draft.size:
                raise CogLinkError(
                    ErrorCode.E_INVALID_PARAMS,
                    "草稿文件大小与正文不一致",
                    details={"reason": "blob_size_mismatch", "path": draft.path},
                )
            files[draft.path] = ManifestFile(path=draft.path, md5=draft.blob_md5, size=draft.size)
        return files

    def _clear_published_draft(
        self,
        conn: sqlite3.Connection,
        published: Sequence[_DraftFile],
        version: str,
        created_by: str,
        updated_at: str,
    ) -> None:
        """只删除本次快照里的草稿行；快照之后的新改动保留。"""
        for item in published:
            conn.execute(
                "DELETE FROM kb_draft_file WHERE path = ? AND action = ?"
                " AND blob_md5 IS ? AND size IS ?",
                (item.path, item.action, item.blob_md5, item.size),
            )

        conn.execute(
            "INSERT INTO kb_draft(draft_id, base_version, revision, updated_by, updated_at)"
            " VALUES (1, ?, 1, ?, ?)"
            " ON CONFLICT(draft_id) DO NOTHING",
            (version, created_by, updated_at),
        )
        remaining = conn.execute("SELECT COUNT(*) FROM kb_draft_file").fetchone()
        assert remaining is not None
        if cast(int, remaining[0]) == 0:
            conn.execute(
                "UPDATE kb_draft SET base_version = ?, revision = 1,"
                " updated_by = ?, updated_at = ? WHERE draft_id = 1",
                (version, created_by, updated_at),
            )
        else:
            conn.execute(
                "UPDATE kb_draft SET base_version = ?, updated_by = ?, updated_at = ?"
                " WHERE draft_id = 1",
                (version, created_by, updated_at),
            )

    @staticmethod
    def _current_release(conn: sqlite3.Connection) -> _CurrentRelease | None:
        row = conn.execute(
            "SELECT release_id, version FROM kb_release ORDER BY major DESC, minor DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return _CurrentRelease(
            release_id=cast(str, row["release_id"]),
            version=cast(str, row["version"]),
        )

    @staticmethod
    def _load_release_files(conn: sqlite3.Connection, release_id: str) -> tuple[ManifestFile, ...]:
        rows = conn.execute(
            "SELECT path, blob_md5, size FROM kb_release_file WHERE release_id = ? ORDER BY path",
            (release_id,),
        ).fetchall()
        return tuple(
            ManifestFile(
                path=cast(str, row["path"]),
                md5=cast(str, row["blob_md5"]),
                size=cast(int, row["size"]),
            )
            for row in rows
        )
