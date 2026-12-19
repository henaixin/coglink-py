"""P3-11：本地 `kb_*` 7 个工具（`03` §3.1~§3.3、`11` §7.3）。

**零网络**是本文件的硬约束：除 `kb_extract` 的 `http(s)` URL 源外，任何方法都
不得构造 socket、解析远端域名或发起 HTTP 请求。`kb_status` 只读本地
`index.db` / `*.json` / `sync-audit.log`；`kb_reindex` 合并本地工作区和受管镜像
中的发布索引。旧镜像从本地原文补齐索引。

两个区域（工作区 / 受管镜像）同时存在同一路径时，读取与检索都以工作区优先；
`kb_search` 的冲突事实写进 `warnings`，不扩 `keys`（`03` §7.3 的固定五列）。

本模块只产出结构化 payload；MCP 的 text / structuredContent 投影在
`client/mcp_server.py` 完成，避免把展示层逻辑混进检索层。
"""

from __future__ import annotations

import html.parser
import json
import posixpath
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from coglink.common.config import ClientConfig
from coglink.common.db import Database, default_migrations_dir
from coglink.common.errors import CogLinkError
from coglink.common.ids import new_request_id
from coglink.common.time import to_rfc3339
from coglink.kb.frontmatter import wiki_links
from coglink.kb.index import INDEX_SCHEMA, IndexDocument, IndexedDocument, KnowledgeIndex
from coglink.kb.mirror import MirrorStore
from coglink.kb.paths import (
    ensure_within_root,
    is_markdown,
    is_supported_attachment,
    validate_kb_path,
)
from coglink.kb.snapshot import diff_snapshot, load_baseline, take_snapshot
from coglink.kb.workspace import ScanResult, scan_workspace
from coglink.protocol.errors import ErrorCode, ErrorSource

__all__ = [
    "KbTools",
    "MAX_EXTRACT_BYTES",
    "MAX_EXTRACT_OUTPUT_BYTES",
    "MAX_URL_BYTES",
]

MAX_QUERY_LENGTH: Final = 500
MIN_LIMIT: Final = 1
MAX_LIMIT: Final = 50
MAX_NAME_LENGTH: Final = 200
MAX_READ_LINES: Final = 10_000
MAX_EXTRACT_BYTES: Final = 20 * 1024 * 1024
MAX_URL_BYTES: Final = 10 * 1024 * 1024
MAX_EXTRACT_OUTPUT_BYTES: Final = 64 * 1024
URL_TIMEOUT_SECONDS: Final = 10.0

_SUPPORTED_SUFFIXES: Final = {
    ".md": "md",
    ".txt": "txt",
    ".html": "html",
    ".htm": "html",
    ".pdf": "pdf",
    ".docx": "docx",
    ".pptx": "pptx",
}
_IMAGE_LINK = re.compile(r"!\[[^\]]*\]\(\s*([^)\s]+)(?:\s+[^)]*)?\)")
_HTML_IMAGE = re.compile(r"""<img\b[^>]*\bsrc\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_BLOCK_TAGS: Final = frozenset(
    {
        "p",
        "div",
        "section",
        "article",
        "header",
        "footer",
        "blockquote",
        "pre",
        "table",
        "tr",
        "ul",
        "ol",
        "figure",
    }
)
_SKIP_TAGS: Final = frozenset({"script", "style", "head", "title", "noscript"})


@dataclass(frozen=True, slots=True)
class _Doc:
    origin: str
    path: str
    text: str


class _ExtractFailure(Exception):
    """内部信号：`details.reason` 已经确定，外层统一转成 `E_EXTRACT_FAILED`。"""

    def __init__(self, reason: str, *, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class KbTools:
    """7 个 `kb_*` 的本地实现；构造不读写任何文件。"""

    def __init__(
        self,
        *,
        workspace: str | Path,
        state_dir: str | Path,
        ignore_file: str = ".coglinkignore",
        max_file_mb: int = 5,
    ) -> None:
        self.workspace = Path(workspace).expanduser()
        self.state_dir = Path(state_dir).expanduser()
        self.ignore_file = ignore_file
        self.max_file_mb = max_file_mb
        self._mirror = MirrorStore(self.state_dir, max_file_mb=max_file_mb)
        self._index = KnowledgeIndex(
            Database(
                path=self.state_dir / "index.db",
                migrations_dir=default_migrations_dir("client_knowledge"),
            )
        )

    @classmethod
    def from_config(cls, config: ClientConfig) -> KbTools:
        """从 `ClientConfig.knowledge` 组装；只取 `11` §2.1 已有的配置键。"""
        knowledge = config.knowledge
        return cls(
            workspace=knowledge.workspace,
            state_dir=knowledge.state_dir,
            ignore_file=knowledge.ignore_file,
            max_file_mb=knowledge.max_file_mb,
        )

    # ------------------------------------------------------------------ search

    async def kb_search(self, query: str, limit: int = 10) -> dict[str, object]:
        if not isinstance(query, str) or not 1 <= len(query) <= MAX_QUERY_LENGTH:
            return _invalid(f"query 长度必须为 1~{MAX_QUERY_LENGTH}")
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not MIN_LIMIT <= limit <= MAX_LIMIT
        ):
            return _invalid(f"limit 必须为 {MIN_LIMIT}~{MAX_LIMIT} 的整数")

        local_version = self._local_version()
        status = self._index.status()
        if not status.ready:
            return _search_payload(
                total=0, truncated=False, local_version=local_version, reason="index_missing"
            )
        try:
            result = self._index.search(query, limit=limit)
        except CogLinkError as exc:
            if _reason_of(exc) == "index_missing":
                return _search_payload(
                    total=0,
                    truncated=False,
                    local_version=local_version,
                    reason="index_missing",
                )
            return _error_payload(exc)

        if result.total == 0:
            reason = "empty_index" if status.documents == 0 else "no_local_match"
            return _search_payload(
                total=0, truncated=False, local_version=local_version, reason=reason
            )

        rows = [[hit.path, hit.title, list(hit.tags), hit.score, hit.origin] for hit in result.hits]
        warnings = _conflict_warnings(result.hits)
        payload: dict[str, object] = {
            "keys": ["path", "title", "tags", "score", "origin"],
            "rows": rows,
            "total": result.total,
            "truncated": result.truncated,
        }
        if warnings:
            payload["warnings"] = warnings
        return payload

    # ----------------------------------------------------------------- outline

    async def kb_outline(self) -> dict[str, object]:
        docs = self._collect_docs(markdown_only=True)
        local_version = self._local_version()
        if not docs:
            reason = "index_missing" if not self._index.status().ready else "empty_index"
            return {
                "text": "",
                "dirs": [],
                "local_version": local_version,
                "miss": _miss(reason, local_version),
            }

        groups: dict[tuple[str, str], list[str]] = {}
        for doc in docs:
            directory = posixpath.dirname(doc.path) or "."
            groups.setdefault((doc.origin, directory), []).append(doc.path)

        dirs: list[dict[str, object]] = []
        lines: list[str] = []
        for (origin, directory), paths in sorted(groups.items()):
            ordered = sorted(paths, key=lambda item: item.encode("utf-8"))
            dirs.append({"path": directory, "files": ordered, "origin": origin})
            lines.append(f"## {directory} ({origin})")
            lines.extend(f"- {path}" for path in ordered)
            lines.append("")
        return {
            "text": "\n".join(lines).rstrip() + "\n",
            "dirs": dirs,
            "local_version": local_version,
        }

    # -------------------------------------------------------------------- read

    async def kb_read(self, path: str, offset: int = 0, max_lines: int = 200) -> dict[str, object]:
        if not isinstance(path, str) or not path:
            return _invalid("path 必须是非空字符串")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            return _invalid("offset 必须是大于等于 0 的整数")
        if (
            isinstance(max_lines, bool)
            or not isinstance(max_lines, int)
            or not 0 <= max_lines <= MAX_READ_LINES
        ):
            return _invalid(f"max_lines 必须为 0~{MAX_READ_LINES} 的整数")

        try:
            validate_kb_path(path)
            raw = self._read_document_bytes(path)
        except CogLinkError as exc:
            if exc.code is ErrorCode.E_NOT_FOUND:
                return _error_payload(
                    exc,
                    details={
                        "resource": "document",
                        "path": path,
                        "local_version": self._local_version(),
                        "next": ["sync_status"],
                    },
                )
            return _error_payload(exc)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return _error_payload(
                CogLinkError(
                    ErrorCode.E_INTERNAL,
                    "文档不是合法 UTF-8",
                    details={"path": path, "reason": "invalid_utf8"},
                )
            )

        lines = text.splitlines(keepends=True)
        total = len(lines)
        end = total if max_lines == 0 else min(total, offset + max_lines)
        selected = lines[offset:end] if offset < total else []
        returned = len(selected)
        return {
            "text": "".join(selected),
            "returned_lines": returned,
            "total_lines": total,
            "truncated": offset + returned < total,
        }

    # --------------------------------------------------------------- backlinks

    async def kb_backlinks(self, name: str, direction: str = "in") -> dict[str, object]:
        if not isinstance(name, str) or not 1 <= len(name) <= MAX_NAME_LENGTH:
            return _invalid(f"name 长度必须为 1~{MAX_NAME_LENGTH}")
        if direction not in {"in", "out", "both"}:
            return _invalid("direction 必须是 in / out / both")

        docs = self._collect_docs(markdown_only=True)
        local_version = self._local_version()
        if not docs:
            reason = "index_missing" if not self._index.status().ready else "empty_index"
            return _backlinks_payload(local_version=local_version, reason=reason)

        rows: list[list[object]] = []
        seen: set[tuple[object, object, object]] = set()
        for doc in docs:
            links = wiki_links(doc.text)
            if direction in {"in", "both"}:
                for line_no, target, alias in links:
                    if _link_matches(name, target, alias, doc):
                        _append_row(rows, seen, doc.path, line_no, doc.origin)
            if direction in {"out", "both"}:
                if not _doc_matches(name, doc):
                    continue
                for line_no, target, _alias in links:
                    _append_row(rows, seen, target, line_no, doc.origin)

        if not rows:
            return _backlinks_payload(local_version=local_version, reason="no_local_match")
        return {
            "keys": ["from_path", "line", "origin"],
            "rows": rows,
        }

    # ------------------------------------------------------------------ status

    async def kb_status(self) -> dict[str, object]:
        scan = self._scan_or_none()
        warnings: list[str] = []
        if scan is None:
            warnings.append("工作区不可读或不存在；请检查 knowledge.workspace")

        index = self._index.status()
        if not index.ready:
            warnings.append("本地索引不存在或不可用；调用 kb_reindex 从本地正文重建（不会联网）")

        uncommitted = self._uncommitted_counts(scan)
        mirror_version = self._local_version()
        mirror_files = self._mirror_file_count()
        images = self._broken_images()

        markdown = 0 if scan is None else sum(1 for item in scan.files if item.kind == "markdown")
        attachments = (
            0 if scan is None else sum(1 for item in scan.files if item.kind == "attachment")
        )
        if scan is not None:
            warnings.extend(f"{item.path}: {item.message}" for item in scan.warnings)

        return {
            "workspace": {
                "path": str(self.workspace),
                "files": 0 if scan is None else scan.total_files,
                "markdown": markdown,
                "attachments": attachments,
                "bytes": 0 if scan is None else scan.total_bytes,
                "truncated": False if scan is None else scan.truncated,
            },
            "mirror": {"version": mirror_version, "files": mirror_files},
            "local_version": mirror_version,
            "uncommitted": uncommitted,
            "index": {
                "ready": index.ready,
                "documents": index.documents,
                "local_documents": index.local_documents,
                "center_documents": index.center_documents,
                "last_rebuild_at": index.last_rebuild_at,
                "tokenizer": index.tokenizer,
            },
            "images": images,
            "last_sync": self._last_sync(),
            "warnings": warnings,
        }

    # ----------------------------------------------------------------- extract

    async def kb_extract(self, source: str) -> dict[str, object]:
        if not isinstance(source, str) or not source.strip():
            return _invalid("source 必须是非空字符串")
        raw = source.strip()
        lower = raw.lower()
        if lower.startswith(("http://", "https://")):
            return await self._extract_url(raw)
        if "://" in raw:
            return _extract_error(
                ErrorCode.E_EXTRACT_UNSUPPORTED,
                "只支持本地路径或 http/https URL",
                details={"source": raw, "reason": "scheme"},
            )

        path = Path(raw).expanduser()
        suffix = path.suffix.lower()
        source_type = _SUPPORTED_SUFFIXES.get(suffix)
        if source_type is None:
            return _extract_error(
                ErrorCode.E_EXTRACT_UNSUPPORTED,
                "不支持的文档格式",
                details={"source": raw, "extension": suffix},
            )
        try:
            if not path.is_file():
                raise _ExtractFailure("not_found", message="文件不存在")
            size = path.stat().st_size
            if size > MAX_EXTRACT_BYTES:
                return _too_large({"source": raw, "size": size, "max_bytes": MAX_EXTRACT_BYTES})
            data = path.read_bytes()
            return self._render_extract(data, source_type)
        except _ExtractFailure as exc:
            return _extract_failure(exc.reason, source=raw)
        except OSError as exc:
            return _extract_failure("read_failed", source=raw, detail=str(exc))

    async def _extract_url(self, url: str) -> dict[str, object]:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in {"http", "https"}:
            return _extract_error(
                ErrorCode.E_EXTRACT_UNSUPPORTED,
                "URL 只允许 http / https",
                details={"source": url, "reason": "scheme"},
            )
        request = urllib.request.Request(url, headers={"User-Agent": "coglink-kb-extract/1.0"})
        try:
            with urllib.request.urlopen(request, timeout=URL_TIMEOUT_SECONDS) as response:
                content_type = (response.headers.get_content_type() or "").lower()
                data = response.read(MAX_URL_BYTES + 1)
        except urllib.error.HTTPError as exc:
            return _extract_failure("http_status", source=url, detail=str(exc.code))
        except TimeoutError:
            return _extract_failure("timeout", source=url)
        except urllib.error.URLError as exc:
            reason = "timeout" if isinstance(exc.reason, TimeoutError) else "fetch_failed"
            return _extract_failure(reason, source=url, detail=str(exc.reason))
        except OSError as exc:
            return _extract_failure("fetch_failed", source=url, detail=str(exc))

        if len(data) > MAX_URL_BYTES:
            return _too_large({"source": url, "size": len(data), "max_bytes": MAX_URL_BYTES})
        try:
            if content_type == "application/pdf":
                return self._render_extract(data, "pdf")
            if content_type in {"text/html", "application/xhtml+xml"}:
                return self._render_extract(data, "html")
        except _ExtractFailure as exc:
            return _extract_failure(exc.reason, source=url)
        return _extract_failure("content_type", source=url, detail=content_type)

    def _render_extract(self, data: bytes, source_type: str) -> dict[str, object]:
        try:
            if source_type in {"md", "txt"}:
                text = data.decode("utf-8")
            elif source_type == "html":
                text = _html_to_markdown(data.decode("utf-8", errors="replace"))
            elif source_type == "pdf":
                text = _pdf_text(data)
            elif source_type == "docx":
                text = _docx_text(data)
            elif source_type == "pptx":
                text = _pptx_text(data)
            else:  # pragma: no cover - 上面的分支已穷尽
                raise _ExtractFailure("unsupported", message="不支持的格式")
        except UnicodeDecodeError:
            raise _ExtractFailure("decode", message="文件不是合法 UTF-8") from None
        except _ExtractFailure:
            raise
        except Exception as exc:  # noqa: BLE001 - 第三方解析器的异常形状不可预期
            raise _ExtractFailure("parse_failed", message=str(exc)) from None

        encoded = text.encode("utf-8")
        total = len(encoded)
        truncated = total > MAX_EXTRACT_OUTPUT_BYTES
        if truncated:
            text = encoded[:MAX_EXTRACT_OUTPUT_BYTES].decode("utf-8", errors="ignore")
        return {
            "text": text,
            "source_type": source_type,
            "bytes": total,
            "truncated": truncated,
        }

    # ---------------------------------------------------------------- reindex

    async def kb_reindex(self) -> dict[str, object]:
        return self.refresh_index()

    def refresh_index(self) -> dict[str, object]:
        # 空目录不是错误状态：安装后工作区/状态目录还没建出来时，reindex 自己补齐。
        try:
            self.workspace.mkdir(parents=True, exist_ok=True)
            self.state_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return _error_payload(
                CogLinkError(
                    ErrorCode.E_INVALID_PATH,
                    "无法创建工作区或状态目录",
                    details={"path": str(self.workspace), "reason": str(exc)},
                )
            )
        scan = self._scan_or_none()
        if scan is None:
            return _error_payload(
                CogLinkError(
                    ErrorCode.E_INVALID_PATH,
                    "工作区目录不存在",
                    details={"path": str(self.workspace), "reason": "workspace_missing"},
                )
            )

        active = self._mirror.active()
        mirror_files = () if active is None else active.files
        terms = {} if active is None else self._mirror.index_terms(active)
        mirror_mtime = (
            to_rfc3339(datetime.fromtimestamp(active.root.stat().st_mtime, tz=UTC))
            if active is not None and terms
            else ""
        )
        indexed = [
            IndexedDocument(
                origin="center",
                path=item.path,
                md5=item.md5,
                size=item.size,
                mtime=mirror_mtime,
                terms=terms[item.path],
            )
            for item in mirror_files
            if item.path in terms
        ]
        indexed_paths = frozenset(terms)
        markdown_files = sum(is_markdown(item.path) for item in indexed)
        links = sum(item.terms.links for item in indexed)

        def _documents() -> Iterator[IndexDocument]:
            nonlocal markdown_files, links
            for item in scan.files:
                try:
                    content = (self.workspace / item.path).read_bytes()
                except OSError:
                    continue
                if is_markdown(item.path):
                    markdown_files += 1
                    links += len(wiki_links(content.decode("utf-8", errors="replace")))
                yield IndexDocument(
                    origin="local",
                    path=item.path,
                    content=content,
                    mtime=item.mtime,
                )

            if len(indexed) == len(mirror_files):
                return
            for mirror_file in self._mirror.iter_active_files(excluding=indexed_paths):
                if is_markdown(mirror_file.path):
                    markdown_files += 1
                    links += len(wiki_links(mirror_file.content.decode("utf-8", errors="replace")))
                yield IndexDocument(
                    origin="center",
                    path=mirror_file.path,
                    content=mirror_file.content,
                    mtime=mirror_file.mtime,
                )

        if indexed:
            self._index.install(_documents(), indexed)
        else:
            self._index.rebuild(_documents())
        return {
            "status": "ok",
            "version": self._local_version(),
            "markdown_files": markdown_files,
            "links": links,
            "index_schema": INDEX_SCHEMA,
        }

    # ----------------------------------------------------------------- 内部

    def _local_version(self) -> str | None:
        return self._mirror.active_version()

    def _mirror_file_count(self) -> int:
        active = self._mirror.active()
        return 0 if active is None else len(active.files)

    def _scan_or_none(self) -> ScanResult | None:
        try:
            return scan_workspace(
                self.workspace,
                ignore_file=self.ignore_file,
                max_file_mb=self.max_file_mb,
            )
        except CogLinkError:
            return None

    def _read_document_bytes(self, path: str) -> bytes:
        workspace = self.workspace.resolve()
        if workspace.is_dir():
            candidate = ensure_within_root(workspace, path)
            if candidate.is_file():
                try:
                    return candidate.read_bytes()
                except OSError as exc:
                    raise CogLinkError(
                        ErrorCode.E_INTERNAL,
                        "读取文档失败",
                        details={"path": path, "reason": str(exc)},
                    ) from exc
        data = self._mirror.read_active_file(path)
        if data is not None:
            return data
        raise CogLinkError(
            ErrorCode.E_NOT_FOUND,
            "文档不存在",
            details={"resource": "document", "path": path},
        )

    def _collect_docs(self, *, markdown_only: bool) -> list[_Doc]:
        collected: dict[str, _Doc] = {}
        scan = self._scan_or_none()
        if scan is not None:
            for item in scan.files:
                if markdown_only and not is_markdown(item.path):
                    continue
                if not markdown_only and not (
                    is_markdown(item.path) or is_supported_attachment(item.path)
                ):
                    continue
                try:
                    text = (self.workspace / item.path).read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                collected[item.path] = _Doc(origin="local", path=item.path, text=text)

        for mirror_file in self._mirror.iter_active_files():
            if markdown_only and not is_markdown(mirror_file.path):
                continue
            if mirror_file.path in collected:
                continue
            try:
                text = mirror_file.content.decode("utf-8")
            except UnicodeDecodeError:
                continue
            collected[mirror_file.path] = _Doc(origin="center", path=mirror_file.path, text=text)
        return sorted(collected.values(), key=lambda item: item.path.encode("utf-8"))

    def _uncommitted_counts(self, scan: ScanResult | None) -> dict[str, object]:
        empty: dict[str, object] = {"count": 0, "added": 0, "modified": 0, "deleted": 0}
        if scan is None:
            return empty
        try:
            snapshot = take_snapshot(
                self.workspace,
                ignore_file=self.ignore_file,
                max_file_mb=self.max_file_mb,
            )
        except CogLinkError:
            return empty
        delta = diff_snapshot(snapshot, load_baseline(self.state_dir))
        return {
            "count": delta.count,
            "added": len(delta.added),
            "modified": len(delta.modified),
            "deleted": len(delta.deleted),
        }

    def _broken_images(self) -> dict[str, int]:
        docs = self._collect_docs(markdown_only=True)
        active = self._mirror.active()
        mirror_root = None if active is None else active.root
        broken = 0
        docs_with_broken: set[str] = set()
        for doc in docs:
            base = posixpath.dirname(doc.path)
            for reference in _image_references(doc.text):
                relative = _relative_image_path(reference)
                if relative is None:
                    continue
                normalized = posixpath.normpath(posixpath.join(base, relative))
                if _resolves(normalized, self.workspace, mirror_root):
                    continue
                broken += 1
                docs_with_broken.add(doc.path)
        return {"broken": broken, "docs_with_broken_images": len(docs_with_broken)}

    def _last_sync(self) -> dict[str, object] | None:
        state = self._read_sync_state()
        audit = self._read_audit_tail()
        if state is None and audit is None:
            return None
        payload: dict[str, object] = {}
        if state is not None:
            payload.update(state)
        if audit is not None:
            payload["audit"] = audit
        return payload

    def _read_sync_state(self) -> dict[str, object] | None:
        path = self.state_dir / "index.db"
        if not path.is_file():
            return None
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except sqlite3.Error:
            return None
        try:
            row = conn.execute(
                "SELECT mirror_version, manifest_md5, negative_checked_at, pending_report"
                " FROM kb_sync_state WHERE id = 1"
            ).fetchone()
        except sqlite3.Error:
            return None
        finally:
            conn.close()
        if row is None:
            return None
        return {
            "mirror_version": row[0],
            "manifest_md5": row[1],
            "negative_checked_at": row[2],
            "pending_report": bool(row[3]),
        }

    def _read_audit_tail(self) -> object | None:
        path = self.state_dir / "sync-audit.log"
        if not path.is_file():
            return None
        try:
            with path.open("rb") as handle:
                handle.seek(0, 2)
                size = handle.tell()
                handle.seek(max(0, size - 8192))
                chunk = handle.read().decode("utf-8", errors="replace")
        except OSError:
            return None
        lines = [line for line in chunk.splitlines() if line.strip()]
        if not lines:
            return None
        last = lines[-1]
        try:
            parsed = json.loads(last)
        except json.JSONDecodeError:
            return {"line": last}
        return parsed if isinstance(parsed, dict) else {"line": last}


# ----------------------------------------------------------------- 纯函数


def _invalid(message: str) -> dict[str, object]:
    from coglink.client.tool_results import tool_error

    return tool_error(ErrorCode.E_INVALID_PARAMS, message)


def _error_payload(
    exc: CogLinkError, *, details: dict[str, object] | None = None
) -> dict[str, object]:
    error = exc.to_object(source=ErrorSource.LOCAL_CLIENT, request_id=new_request_id())
    payload = error.to_wire()
    if details is not None:
        existing = payload.get("details")
        merged: dict[str, object] = dict(existing) if isinstance(existing, dict) else {}
        merged.update(details)
        payload["details"] = merged
    return {"error": payload}


def _reason_of(exc: CogLinkError) -> str | None:
    details = exc.details or {}
    reason = details.get("reason")
    return reason if isinstance(reason, str) else None


def _miss(reason: str, local_version: str | None) -> dict[str, object]:
    return {
        "scope": "local",
        "local_version": local_version,
        "next": ["sync_status"],
        "reason": reason,
    }


def _search_payload(
    *,
    total: int,
    truncated: bool,
    local_version: str | None,
    reason: str,
) -> dict[str, object]:
    return {
        "keys": ["path", "title", "tags", "score", "origin"],
        "rows": [],
        "total": total,
        "truncated": truncated,
        "miss": _miss(reason, local_version),
    }


def _backlinks_payload(*, local_version: str | None, reason: str) -> dict[str, object]:
    return {
        "keys": ["from_path", "line", "origin"],
        "rows": [],
        "miss": _miss(reason, local_version),
    }


def _conflict_warnings(hits: tuple[object, ...]) -> list[str]:
    paths: list[str] = []
    for hit in hits:
        conflict = getattr(hit, "conflict", False)
        path = str(getattr(hit, "path", ""))
        if conflict and path not in paths:
            paths.append(path)
    return [f"{path}: 工作区与受管镜像同时存在，检索结果已优先 local" for path in paths]


def _doc_matches(name: str, doc: _Doc) -> bool:
    return _name_matches(name, doc.path)


def _link_matches(name: str, target: str, alias: str | None, doc: _Doc) -> bool:
    if _name_matches(name, target):
        return True
    if alias is not None and alias == name:
        return True
    # `name` 也可能是带目录的完整路径，`target` 只写了 stem。
    return target in {doc.path, _without_suffix(doc.path), posixpath.basename(doc.path)}


def _name_matches(name: str, value: str) -> bool:
    """大小写敏感；只接受完整路径、去后缀路径或文件名，避免别名误匹配。"""
    return name in {value, _without_suffix(value), posixpath.basename(value)}


def _without_suffix(path: str) -> str:
    return path[: -len(".md")] if path.lower().endswith(".md") else path


def _append_row(
    rows: list[list[object]],
    seen: set[tuple[object, object, object]],
    from_path: str,
    line: int,
    origin: str,
) -> None:
    key = (from_path, line, origin)
    if key in seen:
        return
    seen.add(key)
    rows.append([from_path, line, origin])


def _image_references(text: str) -> list[str]:
    references = [match.group(1) for match in _IMAGE_LINK.finditer(text)]
    references.extend(match.group(1) for match in _HTML_IMAGE.finditer(text))
    return references


def _relative_image_path(reference: str) -> str | None:
    value = reference.strip()
    if not value or value.startswith(("http://", "https://", "//", "data:")):
        return None
    value = urllib.parse.unquote(value.split("#", 1)[0].split("?", 1)[0])
    if value.startswith(("/", "\\")):
        return None
    return value


def _resolves(relative: str, workspace: Path, mirror_root: Path | None) -> bool:
    for root in (workspace, mirror_root):
        if root is None:
            continue
        try:
            candidate = ensure_within_root(root, relative)
        except CogLinkError:
            continue
        if candidate.is_file():
            return True
    return False


def _extract_failure(reason: str, *, source: str, detail: str | None = None) -> dict[str, object]:
    details: dict[str, object] = {"reason": reason, "source": source}
    if detail:
        details["detail"] = detail[:200]
    return _extract_error(ErrorCode.E_EXTRACT_FAILED, "文档解析或抓取失败", details=details)


def _extract_error(
    code: ErrorCode, message: str, *, details: dict[str, object]
) -> dict[str, object]:
    return _error_payload(CogLinkError(code, message, details=details))


def _too_large(details: dict[str, object]) -> dict[str, object]:
    details = {**details, "reason": "file_size"}
    return _error_payload(
        CogLinkError(ErrorCode.E_PAYLOAD_TOO_LARGE, "文件超过 20 MiB 上限", details=details)
    )


class _HtmlToMarkdown(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0
        self._heading = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP_TAGS:
            self._skip += 1
            return
        if tag in _BLOCK_TAGS:
            self._break()
        if tag == "br":
            self._break()
        elif tag == "li":
            self._break()
            self.parts.append("- ")
        elif len(tag) == 2 and tag[0] == "h" and tag[1].isdigit():
            self._break()
            self._heading = int(tag[1])
            self.parts.append("#" * self._heading + " ")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
            return
        if len(tag) == 2 and tag[0] == "h" and tag[1].isdigit():
            self._heading = 0
            self._break()
        elif tag in _BLOCK_TAGS or tag in {"li", "tr"}:
            self._break()

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        text = data.strip()
        if text:
            if self.parts and not self.parts[-1].endswith(("\n", " ")):
                self.parts.append(" ")
            self.parts.append(text)

    def _break(self) -> None:
        if not self.parts or not self.parts[-1].endswith("\n"):
            self.parts.append("\n")

    def markdown(self) -> str:
        text = "".join(self.parts)
        lines = [line.strip() for line in text.splitlines()]
        compact: list[str] = []
        blank = False
        for line in lines:
            if not line:
                if not blank and compact:
                    compact.append("")
                blank = True
                continue
            compact.append(line)
            blank = False
        return "\n".join(compact).strip() + "\n"


def _html_to_markdown(text: str) -> str:
    parser = _HtmlToMarkdown()
    parser.feed(text)
    parser.close()
    return parser.markdown()


def _pdf_text(data: bytes) -> str:
    import io

    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        raise _ExtractFailure("encrypted", message="PDF 已加密")
    parts: list[str] = []
    for page in reader.pages:
        extracted = page.extract_text() or ""
        if extracted.strip():
            parts.append(extracted.strip())
    return "\n\n".join(parts)


def _docx_text(data: bytes) -> str:
    import io

    from docx import Document

    document = Document(io.BytesIO(data))
    parts = [paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()]
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells]
            if any(cells):
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def _pptx_text(data: bytes) -> str:
    import io

    from pptx import Presentation

    presentation = Presentation(io.BytesIO(data))
    parts: list[str] = []
    for slide in presentation.slides:
        for shape in slide.shapes:
            if not getattr(shape, "has_text_frame", False):
                continue
            text = shape.text_frame.text.strip()
            if text:
                parts.append(text)
    return "\n".join(parts)
