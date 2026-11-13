"""P3-08：SQLite FTS5 索引与中文双字词检索（KB-017）。

`unicode61` 本身不会把连续汉字切成可检索的词，因此入库前做**双字预分词**：
`板卡` / `网络` 必须命中，不能依赖最短长度 ≥3 的 trigram。索引只从本地正文重建。
"""

from __future__ import annotations

import hashlib
import socket
import sqlite3
from pathlib import Path

import pytest

from coglink.common.db import Database, default_migrations_dir
from coglink.common.errors import CogLinkError
from coglink.kb.index import IndexDocument, KnowledgeIndex
from coglink.protocol.errors import ErrorCode


def _database(tmp_path: Path) -> Database:
    return Database(
        path=tmp_path / "state" / "index.db",
        migrations_dir=default_migrations_dir("client_knowledge"),
    )


def _doc(
    origin: str,
    path: str,
    text: str,
    *,
    mtime: str = "2026-11-13T00:00:00.000Z",
) -> IndexDocument:
    return IndexDocument(origin=origin, path=path, content=text.encode("utf-8"), mtime=mtime)


@pytest.fixture
def index(tmp_path: Path) -> KnowledgeIndex:
    database = _database(tmp_path)
    store = KnowledgeIndex(database)
    store.migrate()
    return store


def test_migration_creates_local_knowledge_tables(tmp_path: Path) -> None:
    database = _database(tmp_path)
    assert database.migrate() == 1
    conn = database.connect()
    try:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            if not str(row[0]).startswith("sqlite_")
        }
        assert {"kb_meta", "kb_mirror", "kb_doc", "kb_fts", "kb_sync_state"} <= tables
        assert conn.execute("SELECT COUNT(*) FROM kb_doc").fetchone()[0] == 0
        # `local_task` 在 R2 的 tasks.db，不在这张库。
        assert "local_task" not in tables
    finally:
        conn.close()


def test_chinese_bigram_hits_do_not_depend_on_trigram(index: KnowledgeIndex) -> None:
    index.rebuild(
        [
            _doc("center", "知识库/网络/板卡.md", "这块板卡支持网络功能，板卡型号是 X1。"),
            _doc("center", "知识库/网络/交换机.md", "交换机只负责网络转发。"),
        ]
    )

    board = index.search("板卡")
    network = index.search("网络")

    assert [hit.path for hit in board.hits] == ["知识库/网络/板卡.md"]
    assert board.total == 1
    assert {hit.path for hit in network.hits} == {
        "知识库/网络/板卡.md",
        "知识库/网络/交换机.md",
    }
    assert all(hit.origin == "center" for hit in board.hits)


def test_two_character_words_do_not_fail_on_short_length(index: KnowledgeIndex) -> None:
    index.rebuild([_doc("local", "a.md", "网络与板卡都要检查。")])

    assert index.search("板卡").total == 1
    assert index.search("网络").total == 1
    # 不存在的双字组合必须是零命中，而不是因为 MATCH 语法报错。
    assert index.search("板砖").total == 0


def test_english_words_and_multiword_and(index: KnowledgeIndex) -> None:
    index.rebuild(
        [
            _doc("center", "a.md", "network board failure"),
            _doc("center", "b.md", "network only"),
        ]
    )

    assert [hit.path for hit in index.search("network").hits] == ["a.md", "b.md"]
    assert [hit.path for hit in index.search("network board").hits] == ["a.md"]
    assert index.search("board missing").total == 0


def test_title_and_tags_are_searchable(index: KnowledgeIndex) -> None:
    index.rebuild([_doc("center", "notes/a.md", "---\ntitle: 网络板卡\ntags: [硬件]\n---\n正文\n")])

    assert index.search("网络板卡").total == 1
    assert index.search("硬件").total == 1


def test_same_path_local_wins_and_is_marked_conflict(index: KnowledgeIndex) -> None:
    index.rebuild(
        [
            _doc("center", "notes/a.md", "中心记录的板卡"),
            _doc("local", "notes/a.md", "本地记录的板卡"),
            _doc("center", "notes/b.md", "另一张板卡"),
        ]
    )

    result = index.search("板卡")

    assert result.total == 3
    assert [hit.path for hit in result.hits] == ["notes/a.md", "notes/a.md", "notes/b.md"]
    assert [hit.origin for hit in result.hits] == ["local", "center", "center"]
    assert result.hits[0].conflict is True
    assert result.hits[1].conflict is True
    assert result.hits[2].conflict is False
    assert result.hits[0].tags == ()


def test_limit_reports_total_and_truncated(index: KnowledgeIndex) -> None:
    index.rebuild([_doc("center", f"notes/{name}.md", "板卡") for name in "abcdef"])

    result = index.search("板卡", limit=2)

    assert result.total == 6
    assert len(result.hits) == 2
    assert result.truncated is True


def test_rebuild_drops_stale_documents(index: KnowledgeIndex) -> None:
    index.rebuild([_doc("center", "old.md", "旧板卡")])
    assert index.search("旧板卡").total == 1

    index.rebuild([_doc("center", "new.md", "新板卡")])

    assert index.search("旧板卡").total == 0
    assert index.search("新板卡").total == 1
    assert index.status().documents == 1


def test_reindex_repairs_missing_fts_table(index: KnowledgeIndex) -> None:
    index.rebuild([_doc("center", "a.md", "板卡")])
    conn = index.database.connect()
    try:
        conn.execute("DROP TABLE kb_fts")
    finally:
        conn.close()

    assert index.status().ready is False
    index.rebuild([_doc("center", "a.md", "板卡")])
    assert index.search("板卡").total == 1


def test_search_on_missing_index_raises_index_corrupt(tmp_path: Path) -> None:
    store = KnowledgeIndex(_database(tmp_path))

    assert store.status().ready is False
    with pytest.raises(CogLinkError) as raised:
        store.search("板卡")
    assert raised.value.code is ErrorCode.E_KB_INDEX_CORRUPT
    assert raised.value.details is not None
    assert raised.value.details["reason"] == "index_missing"


def test_rebuild_does_not_touch_the_network(
    index: KnowledgeIndex, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(*args: object, **kwargs: object) -> None:
        raise AssertionError("kb 索引重建不得联网")

    monkeypatch.setattr(socket, "socket", explode)
    monkeypatch.setattr(socket, "create_connection", explode)

    index.rebuild([_doc("center", "a.md", "网络板卡")])

    assert index.search("板卡").total == 1


def test_attachments_are_indexed_by_path_and_title(index: KnowledgeIndex) -> None:
    png = b"\x89PNG\r\n\x1a\n"
    index.rebuild([IndexDocument(origin="center", path="assets/图片.png", content=png, mtime="t")])

    hit = index.search("图片").hits[0]
    assert hit.path == "assets/图片.png"
    assert hit.title == "图片"
    assert hit.md5 == hashlib.md5(png).hexdigest()
    assert hit.size == len(png)


def test_status_reports_counts_and_last_rebuild(index: KnowledgeIndex) -> None:
    index.rebuild(
        [
            _doc("center", "a.md", "a"),
            _doc("local", "b.md", "b"),
        ]
    )

    status = index.status()

    assert status.ready is True
    assert status.documents == 2
    assert status.local_documents == 1
    assert status.center_documents == 1
    assert status.last_rebuild_at is not None


def test_invalid_document_path_is_rejected(index: KnowledgeIndex) -> None:
    with pytest.raises(CogLinkError) as raised:
        index.rebuild([_doc("center", "../escape.md", "x")])
    assert raised.value.code is ErrorCode.E_INVALID_PATH


def test_invalid_origin_is_rejected(index: KnowledgeIndex) -> None:
    with pytest.raises(CogLinkError) as raised:
        index.rebuild([_doc("other", "a.md", "x")])
    assert raised.value.code is ErrorCode.E_INVALID_PARAMS


def test_empty_query_and_zero_limit_return_empty(index: KnowledgeIndex) -> None:
    index.rebuild([_doc("center", "a.md", "板卡")])

    assert index.search("").total == 0
    assert index.search("   ").total == 0
    assert index.search("板卡", limit=0).total == 0


def test_rebuild_rolls_back_on_duplicate_document(index: KnowledgeIndex) -> None:
    index.rebuild([_doc("center", "a.md", "旧板卡")])

    with pytest.raises(sqlite3.IntegrityError):
        index.rebuild([_doc("center", "a.md", "新板卡"), _doc("center", "a.md", "重复")])

    # 失败的重建整体回滚，旧索引仍然可用。
    assert index.search("旧板卡").total == 1
    assert index.status().documents == 1


def test_query_failure_is_wrapped_as_index_corrupt(
    index: KnowledgeIndex, monkeypatch: pytest.MonkeyPatch
) -> None:
    index.rebuild([_doc("center", "a.md", "板卡")])
    conn = index.database.connect()
    try:
        conn.execute("DROP TABLE kb_fts")
    finally:
        conn.close()
    monkeypatch.setattr(index, "is_ready", lambda: True)

    with pytest.raises(CogLinkError) as raised:
        index.search("板卡")

    assert raised.value.code is ErrorCode.E_KB_INDEX_CORRUPT
    assert raised.value.details is not None
    assert raised.value.details["reason"] == "query_failed"
