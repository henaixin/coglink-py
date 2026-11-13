"""P3-11：`kb_*` 7 个工具的 MCP 层契约（`03` §3.2、`11` §7.3）。

覆盖每个工具的正常路径、缺参路径与资源不存在路径；返回形状只按
`03` §3.2 / `11` §7.3 抄录的字段断言，不在这里发明新字段。

`kb_extract` 的 PDF/DOCX/PPTX 解析是 P3-11 新增依赖的唯一理由，因此另有一组
格式用例，确保三个库真的被接线，而不是只在 `pyproject.toml` 里存在。
"""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from coglink.client.kb_tools import KbTools
from coglink.client.mcp_server import LjbTools, build_server
from coglink.protocol.errors import ErrorCode

SEARCH_KEYS = ["path", "title", "tags", "score", "origin"]
BACKLINK_KEYS = ["from_path", "line", "origin"]


@pytest.fixture
async def kb(tmp_path: Path) -> KbTools:
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs" / "a.md").write_text(
        "---\ntitle: 板卡说明\ntags: [network]\n---\n\n这块板卡支持网络。\n",
        encoding="utf-8",
    )
    (workspace / "docs" / "link.md").write_text(
        "---\ntitle: 链接页\n---\n\n参见 [[a]] 与 [[docs/a|板卡]]。\n",
        encoding="utf-8",
    )
    tools = KbTools(workspace=workspace, state_dir=tmp_path / "state")
    await tools.kb_reindex()
    return tools


@pytest.fixture
async def server(kb: KbTools, sync_tools: object) -> object:
    return build_server(LjbTools(), kb, sync_tools)  # type: ignore[arg-type]


# --------------------------------------------------------------------- 工具面


async def test_registers_exactly_seventeen_tools(server: object) -> None:
    """P3-12 起工具面 = 5 个 `ljb_*` + 7 个 `kb_*` + 5 个 `sync_*`。"""
    listed = await server.list_tools()  # type: ignore[attr-defined]
    names = {tool.name for tool in listed}

    expected = {
        "ljb_call",
        "ljb_connect",
        "ljb_disconnect",
        "ljb_session",
        "ljb_devices",
        "kb_search",
        "kb_outline",
        "kb_read",
        "kb_backlinks",
        "kb_status",
        "kb_extract",
        "kb_reindex",
        "sync_status",
        "sync_submit",
        "sync_download",
        "sync_list_submissions",
        "sync_get_submission",
    }
    assert names == expected
    assert len(names) == 17
    assert not {"sync_publish", "sync_set_submission_status", "sync_mark_applied"} & names


# --------------------------------------------------------------------- kb_search


async def test_kb_search_normal(server: object) -> None:
    result = await server.call_tool("kb_search", {"query": "板卡"})  # type: ignore[attr-defined]

    assert result.is_error is False
    body = json.loads(result.content[0].text)  # type: ignore[union-attr]
    assert body["keys"] == SEARCH_KEYS
    assert body["rows"][0][0] == "docs/a.md"
    assert result.structured_content is not None
    assert result.structured_content["total"] >= 1
    assert result.structured_content["truncated"] is False
    assert "miss" not in result.structured_content


async def test_kb_search_reports_total_and_truncated(server: object) -> None:
    result = await server.call_tool("kb_search", {"query": "网络", "limit": 1})  # type: ignore[attr-defined]

    assert result.structured_content is not None
    assert result.structured_content["total"] == 1
    assert result.structured_content["truncated"] is False


async def test_kb_search_zero_hit_is_not_an_error(server: object) -> None:
    """零命中是正常结果；`miss.next` 固定只给 `sync_status`（KB-012）。"""
    result = await server.call_tool("kb_search", {"query": "不存在的词"})  # type: ignore[attr-defined]

    assert result.is_error is False
    miss = result.structured_content["miss"]  # type: ignore[index]
    assert miss["scope"] == "local"
    assert miss["next"] == ["sync_status"]
    assert miss["reason"] in {"no_local_match", "empty_index", "index_missing"}


async def test_kb_search_zero_hit_carries_miss_in_text(server: object) -> None:
    """正式 MCP 入口：零命中的 `text` 也必须带 `miss`（F-B）。

    真机验收只读 `content[0].text`，此前 `miss` 只放在 `structuredContent`，Agent
    看到的仍是裸 `{keys,rows}`，引导等于不存在。这里按真实宿主能看到的 text 断言。
    """
    result = await server.call_tool("kb_search", {"query": "不存在的词"})  # type: ignore[attr-defined]

    assert result.is_error is False
    body = json.loads(result.content[0].text)  # type: ignore[union-attr]
    assert "sync_status" in body["miss"]["next"]
    assert body["miss"]["scope"] == "local"


async def test_kb_search_hit_carries_no_miss_in_text(server: object) -> None:
    """正式 MCP 入口：命中时不带 `miss`，避免把正常结果误标成未命中。"""
    result = await server.call_tool("kb_search", {"query": "板卡"})  # type: ignore[attr-defined]

    assert result.is_error is False
    body = json.loads(result.content[0].text)  # type: ignore[union-attr]
    assert body["rows"], "前置条件：这个查询必须命中"
    assert "miss" not in body
    assert "miss" not in (result.structured_content or {})


async def test_kb_search_missing_query(server: object) -> None:
    with pytest.raises(ToolError):
        await server.call_tool("kb_search", {})  # type: ignore[attr-defined]


@pytest.mark.parametrize("limit", [0, 51, -1])
async def test_kb_search_rejects_bad_limit(server: object, limit: int) -> None:
    result = await server.call_tool("kb_search", {"query": "板卡", "limit": limit})  # type: ignore[attr-defined]

    assert result.is_error is True
    body = json.loads(result.content[0].text)  # type: ignore[union-attr]
    assert body["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value


# -------------------------------------------------------------------- kb_outline


async def test_kb_outline_normal(server: object) -> None:
    result = await server.call_tool("kb_outline", {})  # type: ignore[attr-defined]

    assert result.is_error is False
    assert "docs/a.md" in result.content[0].text  # type: ignore[union-attr]
    assert result.structured_content is not None
    assert result.structured_content["dirs"]
    assert result.structured_content["local_version"] is None
    assert "center_version" not in result.structured_content


async def test_kb_outline_empty_workspace(tmp_path: Path) -> None:
    tools = KbTools(workspace=tmp_path / "workspace", state_dir=tmp_path / "state")
    (tmp_path / "workspace").mkdir()

    result = await tools.kb_outline()

    assert result["dirs"] == []
    assert result["miss"]["next"] == ["sync_status"]


# ----------------------------------------------------------------------- kb_read


async def test_kb_read_keeps_frontmatter(server: object) -> None:
    result = await server.call_tool("kb_read", {"path": "docs/a.md"})  # type: ignore[attr-defined]

    assert result.is_error is False
    text = result.content[0].text  # type: ignore[union-attr]
    assert text.startswith("---\ntitle: 板卡说明")
    assert "这块板卡支持网络。" in text
    assert result.structured_content == {
        "returned_lines": 6,
        "total_lines": 6,
        "truncated": False,
    }


async def test_kb_read_paginates_without_markers(kb: KbTools, server: object) -> None:
    workspace = Path(kb.workspace)
    lines = "\n".join(f"line-{index}" for index in range(500))
    (workspace / "docs" / "long.md").write_text(lines, encoding="utf-8")

    first = await server.call_tool(  # type: ignore[attr-defined]
        "kb_read", {"path": "docs/long.md", "max_lines": 200}
    )
    assert first.structured_content == {
        "returned_lines": 200,
        "total_lines": 500,
        "truncated": True,
    }
    assert "分页" not in first.content[0].text  # type: ignore[union-attr]
    assert "offset" not in first.content[0].text  # type: ignore[union-attr]

    rest = await server.call_tool(  # type: ignore[attr-defined]
        "kb_read", {"path": "docs/long.md", "offset": 200, "max_lines": 0}
    )
    assert rest.structured_content == {
        "returned_lines": 300,
        "total_lines": 500,
        "truncated": False,
    }


async def test_kb_read_missing_path_argument(server: object) -> None:
    with pytest.raises(ToolError):
        await server.call_tool("kb_read", {})  # type: ignore[attr-defined]


async def test_kb_read_missing_file_is_not_empty_text(server: object) -> None:
    result = await server.call_tool("kb_read", {"path": "docs/nope.md"})  # type: ignore[attr-defined]

    assert result.is_error is True
    body = json.loads(result.content[0].text)  # type: ignore[union-attr]
    error = body["error"]
    assert error["code"] == ErrorCode.E_NOT_FOUND.value
    assert error["details"]["resource"] == "document"
    assert error["details"]["path"] == "docs/nope.md"
    assert error["details"]["next"] == ["sync_status"]


async def test_kb_read_rejects_path_escape(server: object) -> None:
    result = await server.call_tool("kb_read", {"path": "../secret.md"})  # type: ignore[attr-defined]

    assert result.is_error is True
    body = json.loads(result.content[0].text)  # type: ignore[union-attr]
    assert body["error"]["code"] == ErrorCode.E_INVALID_PATH.value


# ------------------------------------------------------------------- kb_backlinks


async def test_kb_backlinks_in_normal(server: object) -> None:
    result = await server.call_tool("kb_backlinks", {"name": "a"})  # type: ignore[attr-defined]

    assert result.is_error is False
    body = json.loads(result.content[0].text)  # type: ignore[union-attr]
    assert body["keys"] == BACKLINK_KEYS
    assert body["rows"] == [["docs/link.md", 5, "local"]]


async def test_kb_backlinks_out_lists_targets(server: object) -> None:
    result = await server.call_tool(  # type: ignore[attr-defined]
        "kb_backlinks", {"name": "docs/link.md", "direction": "out"}
    )

    body = json.loads(result.content[0].text)  # type: ignore[union-attr]
    assert [row[0] for row in body["rows"]] == ["a", "docs/a"]


async def test_kb_backlinks_zero_result_has_miss(server: object) -> None:
    result = await server.call_tool(  # type: ignore[attr-defined]
        "kb_backlinks", {"name": "不存在"}
    )

    miss = result.structured_content["miss"]  # type: ignore[index]
    assert miss["next"] == ["sync_status"]


async def test_kb_backlinks_missing_name(server: object) -> None:
    with pytest.raises(ToolError):
        await server.call_tool("kb_backlinks", {})  # type: ignore[attr-defined]


async def test_kb_backlinks_rejects_bad_direction(server: object) -> None:
    result = await server.call_tool(  # type: ignore[attr-defined]
        "kb_backlinks", {"name": "a", "direction": "sideways"}
    )

    assert result.is_error is True
    body = json.loads(result.content[0].text)  # type: ignore[union-attr]
    assert body["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value


# ---------------------------------------------------------------------- kb_status


async def test_kb_status_reports_local_only(server: object) -> None:
    result = await server.call_tool("kb_status", {})  # type: ignore[attr-defined]

    assert result.is_error is False
    body = result.structured_content
    assert body is not None
    assert body["local_version"] is None
    assert body["uncommitted"]["count"] == 2
    assert body["workspace"]["markdown"] == 2
    assert body["index"]["ready"] is True
    assert body["images"]["broken"] == 0
    serialised = json.dumps(body, ensure_ascii=False)
    assert "center_latest" not in serialised
    assert "center_version" not in serialised


# --------------------------------------------------------------------- kb_extract


async def test_kb_extract_markdown(kb: KbTools, server: object) -> None:
    source = str(Path(kb.workspace) / "docs" / "a.md")
    result = await server.call_tool("kb_extract", {"source": source})  # type: ignore[attr-defined]

    assert result.is_error is False
    assert "这块板卡支持网络" in result.content[0].text  # type: ignore[union-attr]
    assert result.structured_content["source_type"] == "md"  # type: ignore[index]
    assert result.structured_content["truncated"] is False  # type: ignore[index]


async def test_kb_extract_missing_source(server: object) -> None:
    with pytest.raises(ToolError):
        await server.call_tool("kb_extract", {})  # type: ignore[attr-defined]


async def test_kb_extract_unsupported_format(server: object, tmp_path: Path) -> None:
    path = tmp_path / "book.xlsx"
    path.write_bytes(b"x")

    result = await server.call_tool("kb_extract", {"source": str(path)})  # type: ignore[attr-defined]

    assert result.is_error is True
    body = json.loads(result.content[0].text)  # type: ignore[union-attr]
    assert body["error"]["code"] == ErrorCode.E_EXTRACT_UNSUPPORTED.value


# --------------------------------------------------------------------- kb_reindex


async def test_kb_reindex_normal(server: object) -> None:
    result = await server.call_tool("kb_reindex", {})  # type: ignore[attr-defined]

    assert result.is_error is False
    body = result.structured_content
    assert body is not None
    assert body["status"] == "ok"
    assert body["markdown_files"] == 2
    assert body["links"] == 2
    assert body["index_schema"] == "fts5-unicode61-bigram"
    assert body["version"] is None


# ----------------------------------------------------------- kb_extract 格式覆盖


def _write_docx(path: Path) -> None:
    from docx import Document

    document = Document()
    document.add_paragraph("Word 文档里的网络说明")
    document.save(path)


def _write_pptx(path: Path) -> None:
    from pptx import Presentation

    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    box = slide.shapes.add_textbox(0, 0, 100, 100)
    box.text_frame.text = "PPT 里的板卡说明"
    presentation.save(path)


def _write_pdf(path: Path) -> None:
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    with path.open("wb") as handle:
        writer.write(handle)


def _write_encrypted_pdf(path: Path) -> None:
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.encrypt("secret")
    with path.open("wb") as handle:
        writer.write(handle)


async def test_kb_extract_html(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    page = tmp_path / "page.html"
    page.write_text("<html><body><h1>标题</h1><p>正文</p></body></html>", encoding="utf-8")
    tools = KbTools(workspace=workspace, state_dir=tmp_path / "state")

    result = await tools.kb_extract(str(page))

    assert result["source_type"] == "html"
    assert "# 标题" in result["text"]
    assert "正文" in result["text"]


async def test_kb_extract_docx(tmp_path: Path) -> None:
    path = tmp_path / "note.docx"
    _write_docx(path)
    tools = KbTools(workspace=tmp_path / "workspace", state_dir=tmp_path / "state")

    result = await tools.kb_extract(str(path))

    assert result["source_type"] == "docx"
    assert "Word 文档里的网络说明" in result["text"]


async def test_kb_extract_pptx(tmp_path: Path) -> None:
    path = tmp_path / "deck.pptx"
    _write_pptx(path)
    tools = KbTools(workspace=tmp_path / "workspace", state_dir=tmp_path / "state")

    result = await tools.kb_extract(str(path))

    assert result["source_type"] == "pptx"
    assert "PPT 里的板卡说明" in result["text"]


async def test_kb_extract_pdf(tmp_path: Path) -> None:
    path = tmp_path / "doc.pdf"
    _write_pdf(path)
    tools = KbTools(workspace=tmp_path / "workspace", state_dir=tmp_path / "state")

    result = await tools.kb_extract(str(path))

    assert result["source_type"] == "pdf"
    assert result["truncated"] is False


async def test_kb_extract_encrypted_pdf_fails_with_reason(tmp_path: Path) -> None:
    path = tmp_path / "secret.pdf"
    _write_encrypted_pdf(path)
    tools = KbTools(workspace=tmp_path / "workspace", state_dir=tmp_path / "state")

    result = await tools.kb_extract(str(path))

    assert result["error"]["code"] == ErrorCode.E_EXTRACT_FAILED.value
    assert result["error"]["details"]["reason"] == "encrypted"


def test_pdf_library_can_read_a_generated_pdf(tmp_path: Path) -> None:
    """依赖自检：`pypdf` 真的能读回刚写出的 PDF（防止 lock 更新但未装包）。"""
    from pypdf import PdfReader

    path = tmp_path / "roundtrip.pdf"
    _write_pdf(path)
    assert len(PdfReader(io.BytesIO(path.read_bytes())).pages) == 1
