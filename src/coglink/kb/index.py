"""本地知识库 SQLite FTS5 索引（P3-08；`11` §3.4）。

`kb_doc` 保存文档元数据，`kb_fts` 保存 `unicode61` 分词后的 token。重建是**全量**的：
先清空两张表，再从调用方给的本地正文逐篇写入——不联网、不读远端、不接受版本参数。
同路径的 `local` 与 `center` 同时存在时，检索返回两条，local 在前并标 `conflict=true`。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import chain
from typing import Final

from coglink.common.db import Database
from coglink.common.errors import CogLinkError
from coglink.common.time import utc_now_rfc3339
from coglink.kb.frontmatter import parse_metadata, stem_of, wiki_links
from coglink.kb.paths import is_markdown, validate_kb_path
from coglink.kb.tokenizer import build_match_query, tokenize_for_index
from coglink.kb.workspace import document_id
from coglink.protocol.errors import ErrorCode

__all__ = [
    "INDEX_SCHEMA",
    "IndexDocument",
    "IndexStatus",
    "IndexTerms",
    "IndexedDocument",
    "KnowledgeIndex",
    "RebuildResult",
    "RebuildWarning",
    "SearchHit",
    "SearchResult",
    "prepare_index_terms",
]

_ORIGINS: Final = frozenset({"local", "center"})
_FTS_DDL: Final = (
    "CREATE VIRTUAL TABLE kb_fts USING fts5("
    "doc_id UNINDEXED, path, title, body_tokens, tokenize = 'unicode61')"
)
#: `kb_reindex` 的 `index_schema` 回执值；与建表语句里的分词器保持一致。
INDEX_SCHEMA: Final = "fts5-unicode61-bigram"


@dataclass(frozen=True, slots=True)
class IndexDocument:
    """重建索引的输入；`content` 是本地正文（工作区文件或镜像文件字节）。"""

    origin: str
    path: str
    content: bytes
    mtime: str


@dataclass(frozen=True, slots=True)
class IndexTerms:
    """可直接导入 FTS 的发布索引条目。"""

    title: str
    tags: tuple[str, ...]
    tokens: str
    warnings: tuple[str, ...]
    links: int

    def to_wire(self) -> dict[str, object]:
        return {
            "title": self.title,
            "tags": list(self.tags),
            "tokens": self.tokens,
            "warnings": list(self.warnings),
            "links": self.links,
        }

    @classmethod
    def from_wire(cls, value: object) -> IndexTerms | None:
        if not isinstance(value, dict):
            return None
        title, tokens, links = value.get("title"), value.get("tokens"), value.get("links")
        tags, warnings = value.get("tags"), value.get("warnings")
        if (
            not isinstance(title, str)
            or not isinstance(tokens, str)
            or type(links) is not int
            or links < 0
            or not isinstance(tags, list)
            or not all(isinstance(tag, str) for tag in tags)
            or not isinstance(warnings, list)
            or not all(isinstance(warning, str) for warning in warnings)
        ):
            return None
        return cls(title, tuple(tags), tokens, tuple(warnings), links)


@dataclass(frozen=True, slots=True)
class IndexedDocument:
    origin: str
    path: str
    md5: str
    size: int
    mtime: str
    terms: IndexTerms


def prepare_index_terms(path: str, content: bytes) -> IndexTerms:
    title = stem_of(path)
    tags: tuple[str, ...] = ()
    body = ""
    warnings: tuple[str, ...] = ()
    links = 0
    if is_markdown(path):
        text = content.decode("utf-8", errors="replace")
        meta = parse_metadata(text, fallback_title=title)
        title, tags, body, warnings = meta.title, meta.tags, meta.body, meta.warnings
        links = len(wiki_links(text))
    tokens = tokenize_for_index(" ".join((path, title, " ".join(tags), body)))
    return IndexTerms(title, tags, " ".join(tokens), warnings, links)


@dataclass(frozen=True, slots=True)
class RebuildWarning:
    path: str
    code: str


@dataclass(frozen=True, slots=True)
class RebuildResult:
    documents: int
    local_documents: int
    center_documents: int
    warnings: tuple[RebuildWarning, ...]


@dataclass(frozen=True, slots=True)
class IndexStatus:
    ready: bool
    schema_version: int
    documents: int
    local_documents: int
    center_documents: int
    last_rebuild_at: str | None
    tokenizer: str | None


@dataclass(frozen=True, slots=True)
class SearchHit:
    path: str
    title: str
    tags: tuple[str, ...]
    score: float
    origin: str
    conflict: bool
    doc_id: str
    md5: str
    size: int
    mtime: str


@dataclass(frozen=True, slots=True)
class SearchResult:
    hits: tuple[SearchHit, ...]
    total: int
    truncated: bool


class KnowledgeIndex:
    """一个 `index.db` 之上的建索引/检索门面；每次操作短连接，写用显式事务。"""

    def __init__(self, database: Database) -> None:
        self._database = database

    @property
    def database(self) -> Database:
        return self._database

    def migrate(self) -> int:
        return self._database.migrate()

    def is_ready(self) -> bool:
        if not self._database.path.is_file():
            return False
        conn = self._database.connect()
        try:
            names = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
                )
            }
        finally:
            conn.close()
        return {"kb_doc", "kb_fts"} <= names

    def status(self) -> IndexStatus:
        if not self.is_ready():
            return IndexStatus(
                ready=False,
                schema_version=0,
                documents=0,
                local_documents=0,
                center_documents=0,
                last_rebuild_at=None,
                tokenizer=None,
            )

        conn = self._database.connect()
        try:
            version = _schema_version(conn)
            documents = _count(conn, "SELECT COUNT(*) FROM kb_doc")
            local = _count(conn, "SELECT COUNT(*) FROM kb_doc WHERE origin = 'local'")
            center = _count(conn, "SELECT COUNT(*) FROM kb_doc WHERE origin = 'center'")
            last = _meta_value(conn, "last_rebuild_at")
            tokenizer = _meta_value(conn, "tokenizer")
        finally:
            conn.close()
        return IndexStatus(
            ready=True,
            schema_version=version,
            documents=documents,
            local_documents=local,
            center_documents=center,
            last_rebuild_at=last,
            tokenizer=tokenizer,
        )

    def rebuild(self, documents: Iterable[IndexDocument]) -> RebuildResult:
        """全量重建索引；只消费传入的本地正文，任何失败整体回滚。"""
        return self._replace(self._prepare(item) for item in documents)

    def install(
        self, documents: Iterable[IndexDocument], indexed: Iterable[IndexedDocument]
    ) -> RebuildResult:
        """导入 Center 已生成的索引条目，并合并工作区索引。"""
        return self._replace(chain((self._prepare(item) for item in documents), indexed))

    def _replace(self, documents: Iterable[IndexedDocument]) -> RebuildResult:
        self._database.migrate()
        prepared = list(documents)
        conn = self._database.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._reset_tables(conn)
                for item in prepared:
                    _insert(conn, item)
                _write_meta(conn, "last_rebuild_at", utc_now_rfc3339())
                _write_meta(conn, "tokenizer", INDEX_SCHEMA)
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()

        local = sum(1 for item in prepared if item.origin == "local")
        warnings = tuple(
            RebuildWarning(path=item.path, code=code)
            for item in prepared
            for code in item.terms.warnings
        )
        return RebuildResult(
            documents=len(prepared),
            local_documents=local,
            center_documents=len(prepared) - local,
            warnings=warnings,
        )

    def search(self, query: str, *, limit: int = 10) -> SearchResult:
        """全文检索；同路径 local/center 两条都返回，local 在前并标 conflict。"""
        if not self.is_ready():
            raise _index_missing()
        match = build_match_query(query)
        if match is None or limit < 1:
            return SearchResult(hits=(), total=0, truncated=False)

        conn = self._database.connect()
        try:
            rows = conn.execute(
                "SELECT f.doc_id, f.path, f.title, bm25(kb_fts) AS rank,"
                "       d.origin, d.tags_json, d.md5, d.size, d.mtime"
                "  FROM kb_fts AS f JOIN kb_doc AS d ON d.doc_id = f.doc_id"
                " WHERE kb_fts MATCH ?"
                " ORDER BY rank",
                (match,),
            ).fetchall()
        except sqlite3.DatabaseError as exc:
            raise _index_corrupt("query_failed", detail=str(exc)) from exc
        finally:
            conn.close()

        hits = tuple(_hit(row) for row in rows)
        ordered = _order_hits(hits)
        return SearchResult(
            hits=ordered[:limit],
            total=len(ordered),
            truncated=len(ordered) > limit,
        )

    def _prepare(self, document: IndexDocument) -> IndexedDocument:
        if document.origin not in _ORIGINS:
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS,
                "索引来源必须是 local 或 center",
                details={"origin": document.origin},
            )
        validate_kb_path(document.path)
        return IndexedDocument(
            origin=document.origin,
            path=document.path,
            md5=hashlib.md5(document.content).hexdigest(),
            size=len(document.content),
            mtime=document.mtime,
            terms=prepare_index_terms(document.path, document.content),
        )

    def _reset_tables(self, conn: sqlite3.Connection) -> None:
        # FTS5 的 shadow table 也可能损坏；重建时先删后建，保证从空表开始。
        conn.execute("DROP TABLE IF EXISTS kb_fts")
        conn.execute(_FTS_DDL)
        conn.execute("DELETE FROM kb_doc")


def _insert(conn: sqlite3.Connection, item: IndexedDocument) -> None:
    doc_id = document_id(item.origin, item.path)
    conn.execute(
        "INSERT INTO kb_doc(doc_id, origin, path, title, tags_json, md5, size, mtime)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            doc_id,
            item.origin,
            item.path,
            item.terms.title,
            json.dumps(list(item.terms.tags), ensure_ascii=False),
            item.md5,
            item.size,
            item.mtime,
        ),
    )
    conn.execute(
        "INSERT INTO kb_fts(doc_id, path, title, body_tokens) VALUES (?, ?, ?, ?)",
        (doc_id, item.path, item.terms.title, item.terms.tokens),
    )


def _hit(row: sqlite3.Row) -> SearchHit:
    tags_raw = json.loads(str(row["tags_json"]))
    tags = tuple(str(item) for item in tags_raw) if isinstance(tags_raw, list) else ()
    return SearchHit(
        path=str(row["path"]),
        title=str(row["title"]),
        tags=tags,
        score=round(-float(row["rank"]), 6),
        origin=str(row["origin"]),
        conflict=False,
        doc_id=str(row["doc_id"]),
        md5=str(row["md5"]),
        size=int(row["size"]),
        mtime=str(row["mtime"]),
    )


def _order_hits(hits: tuple[SearchHit, ...]) -> tuple[SearchHit, ...]:
    """按路径分组：组间按最佳得分排序，组内 local 优先；冲突组两条都标记。"""
    groups: dict[str, list[SearchHit]] = {}
    for hit in hits:
        groups.setdefault(hit.path, []).append(hit)

    marked: list[tuple[float, str, list[SearchHit]]] = []
    for path, group in groups.items():
        conflict = len({hit.origin for hit in group}) > 1
        adjusted = [
            SearchHit(
                path=hit.path,
                title=hit.title,
                tags=hit.tags,
                score=hit.score,
                origin=hit.origin,
                conflict=conflict,
                doc_id=hit.doc_id,
                md5=hit.md5,
                size=hit.size,
                mtime=hit.mtime,
            )
            for hit in group
        ]
        adjusted.sort(key=lambda hit: (0 if hit.origin == "local" else 1, -hit.score))
        best = max(hit.score for hit in adjusted)
        marked.append((best, path, adjusted))

    marked.sort(key=lambda item: (-item[0], item[1].encode("utf-8")))
    return tuple(hit for _best, _path, group in marked for hit in group)


def _count(conn: sqlite3.Connection, sql: str) -> int:
    row = conn.execute(sql).fetchone()
    return 0 if row is None else int(row[0])


def _schema_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
    return 0 if row is None else int(row[0])


def _meta_value(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM kb_meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row[0])


def _write_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO kb_meta(key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def _index_missing() -> CogLinkError:
    return CogLinkError(
        ErrorCode.E_KB_INDEX_CORRUPT,
        "本地知识库索引不存在",
        hint="调用 kb_reindex 从本地正文重建索引（不会联网）",
        details={"reason": "index_missing"},
    )


def _index_corrupt(reason: str, *, detail: str = "") -> CogLinkError:
    details: dict[str, object] = {"reason": reason}
    if detail:
        details["detail"] = detail[:200]
    return CogLinkError(
        ErrorCode.E_KB_INDEX_CORRUPT,
        "本地知识库索引损坏",
        hint="调用 kb_reindex 从本地正文重建索引（不会联网）",
        details=details,
    )
