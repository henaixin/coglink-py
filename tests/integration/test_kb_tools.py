"""P3-11：`kb_*` 的离线行为判定（KB-012/014/016/017/019/020/021）。

`sync_*` 属下一批（P3-12），因此 KB-012 的后半句「`sync_status` 报 `already_latest`」
不在这里判；本文件只判 `kb_search` 的 `miss.next=["sync_status"]`。其余用例全部
按 `specs/R3-P3.md` §2 原文判定，零网络用例不依赖任何网络桩的「善意」。
"""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import socket
import sqlite3
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import pytest

from coglink.client import kb_tools as kb_tools_module
from coglink.client.kb_tools import KbTools
from coglink.common.config import ClientConfig, load_client_config
from coglink.kb.mirror import MirrorStore
from coglink.kb.workspace import scan_workspace
from coglink.protocol.errors import ErrorCode


def _tools(tmp_path: Path, *, workspace: Path | None = None) -> KbTools:
    root = workspace or (tmp_path / "workspace")
    root.mkdir(parents=True, exist_ok=True)
    return KbTools(workspace=root, state_dir=tmp_path / "state")


def _write(root: Path, path: str, text: str) -> None:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


async def _reindex(tools: KbTools) -> None:
    result = await tools.kb_reindex()
    assert "error" not in result, result


# --------------------------------------------------------------------- KB-012


async def test_kb_012_zero_hit_points_only_to_sync_status(tmp_path: Path) -> None:
    """KB-012（本地半句）：零命中返回 `miss.next=["sync_status"]`，不出现同步字段。"""
    tools = _tools(tmp_path)
    _write(Path(tools.workspace), "docs/a.md", "---\ntitle: A\n---\n\n只有这一篇。\n")
    await _reindex(tools)

    result = await tools.kb_search("完全不存在")

    assert result["total"] == 0
    assert result["miss"] == {
        "scope": "local",
        "local_version": None,
        "next": ["sync_status"],
        "reason": "no_local_match",
    }
    assert "sync" not in result, "kb_* 不得返回同步字段"
    assert "center_latest" not in json.dumps(result, ensure_ascii=False)


# --------------------------------------------------------------------- KB-014


async def test_kb_014_five_zero_hits_make_zero_network_calls(tmp_path: Path) -> None:
    """KB-014：连续 5 次零命中，`socket` / `http.client` 一次都不许被触发。"""
    tools = _tools(tmp_path)
    _write(Path(tools.workspace), "docs/a.md", "---\ntitle: A\n---\n\n只有这一篇。\n")
    await _reindex(tools)

    def explode(*args: object, **kwargs: object) -> None:
        raise AssertionError("kb_search 不得联网")

    calls: list[str] = []
    original_socket = socket.socket
    original_connection = socket.create_connection
    original_http = http.client.HTTPConnection

    class _SpySocket(original_socket):  # type: ignore[misc, valid-type]
        def __init__(self, *args: object, **kwargs: object) -> None:
            calls.append("socket.socket")
            super().__init__(*args, **kwargs)

    class _SpyHttp(original_http):  # type: ignore[misc, valid-type]
        def __init__(self, *args: object, **kwargs: object) -> None:
            calls.append("http.client.HTTPConnection")
            super().__init__(*args, **kwargs)

    socket.socket = _SpySocket  # type: ignore[assignment]
    socket.create_connection = explode  # type: ignore[assignment]
    http.client.HTTPConnection = _SpyHttp  # type: ignore[assignment]
    try:
        for _ in range(5):
            result = await tools.kb_search("零命中")
            assert result["miss"]["next"] == ["sync_status"]
    finally:
        socket.socket = original_socket  # type: ignore[assignment]
        socket.create_connection = original_connection  # type: ignore[assignment]
        http.client.HTTPConnection = original_http  # type: ignore[assignment]

    assert calls == [], f"出现了网络调用：{calls}"


# --------------------------------------------------------------------- KB-016


async def test_kb_016_reindex_rebuilds_from_local_text_only(tmp_path: Path) -> None:
    """KB-016：索引损坏后 `kb_reindex` 从正文重建，不重下、不碰镜像。"""
    tools = _tools(tmp_path)
    workspace = Path(tools.workspace)
    _write(workspace, "docs/a.md", "---\ntitle: A\n---\n\n板卡支持网络。\n")
    await _reindex(tools)
    assert (await tools.kb_search("板卡"))["total"] == 1

    index_path = Path(tools.state_dir) / "index.db"
    index_path.unlink()
    before = _tree_digest(Path(tools.state_dir) / "mirror")

    miss = await tools.kb_search("板卡")
    assert miss["miss"]["reason"] == "index_missing"

    rebuilt = await tools.kb_reindex()
    assert rebuilt["status"] == "ok"
    assert rebuilt["markdown_files"] == 1
    assert (await tools.kb_search("板卡"))["total"] == 1
    assert _tree_digest(Path(tools.state_dir) / "mirror") == before
    assert not (Path(tools.state_dir) / "mirror" / "versions").exists()


def _tree_digest(root: Path) -> list[tuple[str, int]]:
    if not root.exists():
        return []
    return sorted(
        (path.relative_to(root).as_posix(), path.stat().st_size)
        for path in root.rglob("*")
        if path.is_file()
    )


# --------------------------------------------------------------------- KB-017


async def test_kb_017_chinese_bigrams_hit_through_the_tool(tmp_path: Path) -> None:
    """KB-017：`板卡` / `网络` 能命中，不依赖 trigram 的最短长度。"""
    tools = _tools(tmp_path)
    workspace = Path(tools.workspace)
    _write(
        workspace,
        "docs/board.md",
        "---\ntitle: 板卡\n---\n\n这块板卡支持网络功能，板卡型号 X1。\n",
    )
    _write(workspace, "docs/switch.md", "---\ntitle: 交换机\n---\n\n交换机只负责网络转发。\n")
    await _reindex(tools)

    board = await tools.kb_search("板卡")
    network = await tools.kb_search("网络")

    assert [row[0] for row in board["rows"]] == ["docs/board.md"]
    assert {row[0] for row in network["rows"]} == {"docs/board.md", "docs/switch.md"}


# --------------------------------------------------------------------- KB-019


async def test_kb_019_broken_images_are_counted_accurately(tmp_path: Path) -> None:
    """KB-019：按引用次数统计两区域都解析不到的相对图片；外链/`data:` 忽略。"""
    tools = _tools(tmp_path)
    workspace = Path(tools.workspace)
    (workspace / "docs" / "images").mkdir(parents=True)
    (workspace / "docs" / "images" / "ok.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    _write(
        workspace,
        "docs/a.md",
        "---\ntitle: A\n---\n\n"
        "![缺一](missing.png)\n"
        "![缺二](images/missing.png)\n"
        "![在](images/ok.png)\n"
        "![外链](https://example.com/x.png)\n"
        "![内联](data:image/png;base64,AAAA)\n",
    )
    _write(workspace, "docs/b.md", "---\ntitle: B\n---\n\n![再缺一次](missing.png)\n")
    await _reindex(tools)

    status = await tools.kb_status()

    assert status["images"]["broken"] == 3
    assert status["images"]["docs_with_broken_images"] == 2


# --------------------------------------------------------------------- KB-020


async def test_kb_020_missing_frontmatter_is_allowed_and_read_is_verbatim(
    tmp_path: Path,
) -> None:
    """KB-020：缺 frontmatter 不拒绝；索引告警；读取端逐字返回原文。"""
    tools = _tools(tmp_path)
    workspace = Path(tools.workspace)
    original = "# 没有元数据的笔记\n\n正文第一行。\n"
    _write(workspace, "docs/no-meta.md", original)

    scan = scan_workspace(workspace)
    codes = {warning.code for warning in scan.warnings if warning.path == "docs/no-meta.md"}
    assert "frontmatter_missing" in codes, "缺少 frontmatter 必须提示元数据风险"
    assert [item.title for item in scan.files] == ["no-meta"]

    await _reindex(tools)
    read = await tools.kb_read("docs/no-meta.md")

    assert read["text"] == original, "读取端必须保留原文，不得注入标题或分页信息"
    assert read["total_lines"] == 3


# --------------------------------------------------------------------- KB-021


async def test_kb_021_local_tools_never_touch_the_network(tmp_path: Path) -> None:
    """KB-021：6 个纯本地工具 + `kb_extract` 本地型在 socket 打桩下全部正常返回。

    打桩的是 `socket.socket` 与 `http.client.HTTPConnection`（构造即抛），
    与 `10` §六 KB-021 的判据一致；任何一次触发都会让本用例直接失败。
    """
    tools = _tools(tmp_path)
    workspace = Path(tools.workspace)
    _write(
        workspace,
        "docs/a.md",
        "---\ntitle: A\n---\n\n板卡支持网络。\n参见 [[b]]。\n",
    )
    _write(workspace, "docs/b.md", "---\ntitle: B\n---\n\n另一篇。\n")
    _write(workspace, "docs/extract-me.txt", "纯文本提取")
    await _reindex(tools)

    def explode_socket(*args: object, **kwargs: object) -> None:
        raise AssertionError("本地 kb_* 工具触发了 socket.socket")

    def explode_http(*args: object, **kwargs: object) -> None:
        raise AssertionError("本地 kb_* 工具触发了 http.client")

    original_socket = socket.socket
    original_create = socket.create_connection
    original_http = http.client.HTTPConnection
    original_https = http.client.HTTPSConnection
    socket.socket = explode_socket  # type: ignore[assignment]
    socket.create_connection = explode_socket  # type: ignore[assignment]
    http.client.HTTPConnection = explode_http  # type: ignore[assignment]
    http.client.HTTPSConnection = explode_http  # type: ignore[assignment]
    try:
        results = [
            await tools.kb_search("板卡"),
            await tools.kb_outline(),
            await tools.kb_read("docs/a.md"),
            await tools.kb_backlinks("b"),
            await tools.kb_status(),
            await tools.kb_reindex(),
            await tools.kb_extract(str(workspace / "docs/extract-me.txt")),
        ]
    finally:
        socket.socket = original_socket  # type: ignore[assignment]
        socket.create_connection = original_create  # type: ignore[assignment]
        http.client.HTTPConnection = original_http  # type: ignore[assignment]
        http.client.HTTPSConnection = original_https  # type: ignore[assignment]

    for result in results:
        assert "error" not in result, result
    assert results[0]["total"] == 1
    assert results[3]["rows"] == [["docs/a.md", 6, "local"]]
    assert results[4]["index"]["ready"] is True
    assert results[6]["text"] == "纯文本提取"


# --------------------------------------------------------- kb_reindex 版本参数


async def test_kb_reindex_does_not_accept_a_version_target(tmp_path: Path) -> None:
    """`kb_reindex` 的不变量：重建对象永远是当前工作区 + 当前镜像，不接受版本参数。

    方法签名里没有 `version`；传了也只会被 Python 的 `TypeError` 拒绝，绝不按
    某个历史版本去重建（`03` §3.2「不接受版本参数」）。
    """
    tools = _tools(tmp_path)
    with pytest.raises(TypeError):
        await tools.kb_reindex(version="V1.0")  # type: ignore[call-arg]


# ------------------------------------------------------------------ 覆盖补强


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _compact(payload: object) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _bundle(version: str, files: dict[str, bytes]) -> bytes:
    ordered = sorted(files, key=lambda item: item.encode("utf-8"))
    rows = [{"path": path, "md5": _md5(files[path]), "size": len(files[path])} for path in ordered]
    manifest_md5 = _md5(_compact(rows))
    manifest = {"version": version, "manifest_md5": manifest_md5, "files": rows}
    changes = {
        "from_version": None,
        "to_version": version,
        "mode": "full",
        "manifest_md5": manifest_md5,
        "changes": [
            {"path": path, "action": "add", "md5": _md5(files[path]), "size": len(files[path])}
            for path in ordered
        ],
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", _compact(manifest))
        archive.writestr("changes.json", _compact(changes))
        for path in ordered:
            archive.writestr(f"files/{path}", files[path])
    return buffer.getvalue()


def _install_mirror(tools: KbTools, version: str, files: dict[str, bytes]) -> None:
    store = MirrorStore(tools.state_dir)
    payload = _bundle(version, files)
    store.apply_bundle(
        payload,
        expected_from=None,
        expected_to=version,
        expected_bundle_md5=hashlib.md5(payload).hexdigest(),
    )


async def test_kb_read_falls_back_to_the_managed_mirror(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    _install_mirror(tools, "V1.0", {"docs/a.md": "镜像里的板卡说明".encode()})

    read = await tools.kb_read("docs/a.md")
    outline = await tools.kb_outline()
    status = await tools.kb_status()

    assert read["text"] == "镜像里的板卡说明"
    assert outline["dirs"] == [{"path": "docs", "files": ["docs/a.md"], "origin": "center"}]
    assert outline["local_version"] == "V1.0"
    assert status["mirror"] == {"version": "V1.0", "files": 1}
    assert status["local_version"] == "V1.0"


async def test_kb_search_marks_same_path_conflict_and_orders_local_first(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    _write(Path(tools.workspace), "docs/a.md", "---\ntitle: 本地板卡\n---\n\n板卡")
    _install_mirror(tools, "V1.0", {"docs/a.md": "---\ntitle: 镜像板卡\n---\n\n板卡".encode()})
    await _reindex(tools)

    result = await tools.kb_search("板卡")

    assert [row[4] for row in result["rows"]] == ["local", "center"]
    assert result["truncated"] is False
    assert result["warnings"]


async def test_kb_reindex_includes_mirror_documents(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    _write(Path(tools.workspace), "docs/local.md", "本地网络")
    _install_mirror(tools, "V1.0", {"docs/center.md": "镜像板卡".encode()})

    result = await tools.kb_reindex()

    assert result["markdown_files"] == 2
    assert result["version"] == "V1.0"
    assert result["markdown_files"] == 2


async def test_kb_reindex_creates_missing_workspace(tmp_path: Path) -> None:
    """空目录不是错误状态：reindex 自己建工作区（现场：安装目录还没建）。"""
    workspace = tmp_path / "missing"
    tools = KbTools(workspace=workspace, state_dir=tmp_path / "state")

    result = await tools.kb_reindex()

    assert "error" not in result, result
    assert workspace.is_dir()
    assert result["markdown_files"] == 0


async def test_kb_reindex_creates_missing_workspace_from_relative_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """两个缺陷的交叉现场：相对路径 + 目录不存在，reindex 必须自动建目录并成功。"""
    config_dir = tmp_path / "etc"
    config_dir.mkdir()
    path = config_dir / "client.yaml"
    path.write_text(
        "\n".join(
            [
                "version: 1",
                "client:",
                '  id: "client-home"',
                '  name: "lab"',
                "center:",
                '  ws_url: "wss://center.example/ws/v1/client"',
                '  api_url: "https://center.example/api/v1"',
                "credentials:",
                '  token_store: "inline"',
                '  token: "token"',
                "knowledge:",
                '  node_id: "client-home"',
                '  workspace: "workspace"',
                '  state_dir: "state"',
                "logging:",
                '  file: "logs/client.log"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    config = load_client_config(path)

    result = await KbTools.from_config(config).kb_reindex()

    assert "error" not in result, result
    assert (config_dir / "workspace").is_dir()
    assert (config_dir / "state").is_dir()


async def test_kb_status_without_workspace_keeps_going(tmp_path: Path) -> None:
    tools = KbTools(workspace=tmp_path / "missing", state_dir=tmp_path / "state")

    result = await tools.kb_status()

    assert result["workspace"]["files"] == 0
    assert result["index"]["ready"] is False
    assert any("工作区" in item for item in result["warnings"])
    assert any("索引" in item for item in result["warnings"])


async def test_kb_status_reads_local_sync_state_and_audit_log(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    _write(Path(tools.workspace), "docs/a.md", "板卡")
    await _reindex(tools)
    conn = sqlite3.connect(Path(tools.state_dir) / "index.db")
    try:
        conn.execute(
            "INSERT INTO kb_sync_state(id, mirror_version, manifest_md5, negative_checked_at,"
            " pending_report) VALUES (1, 'V1.4', 'abc', '2026-11-13T00:00:00.000Z', 1)"
        )
        conn.commit()
    finally:
        conn.close()
    (Path(tools.state_dir) / "sync-audit.log").write_text(
        '{"action":"discard_uncommitted","reason":"临时文件"}\n', encoding="utf-8"
    )

    result = await tools.kb_status()

    assert result["last_sync"]["mirror_version"] == "V1.4"
    assert result["last_sync"]["pending_report"] is True
    assert result["last_sync"]["audit"]["action"] == "discard_uncommitted"


async def test_kb_status_audit_log_plain_line(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    Path(tools.state_dir).mkdir(parents=True, exist_ok=True)
    (Path(tools.state_dir) / "sync-audit.log").write_text("plain audit line\n", encoding="utf-8")

    result = await tools.kb_status()

    assert result["last_sync"] == {"audit": {"line": "plain audit line"}}


async def test_kb_019_image_resolving_only_in_mirror_is_not_broken(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    _write(Path(tools.workspace), "docs/a.md", "![图](images/only-in-mirror.png)")
    _install_mirror(tools, "V1.0", {"docs/images/only-in-mirror.png": b"png"})

    status = await tools.kb_status()

    assert status["images"] == {"broken": 0, "docs_with_broken_images": 0}


async def test_kb_invalid_parameters_are_rejected(tmp_path: Path) -> None:
    tools = _tools(tmp_path)

    assert (await tools.kb_search(""))["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value
    assert (await tools.kb_search("x", 0))["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value
    assert (await tools.kb_search("x", True))["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value  # type: ignore[arg-type]
    assert (await tools.kb_read(""))["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value
    assert (await tools.kb_read("a.md", offset=-1))["error"][
        "code"
    ] == ErrorCode.E_INVALID_PARAMS.value
    assert (await tools.kb_read("a.md", max_lines=10001))["error"][
        "code"
    ] == ErrorCode.E_INVALID_PARAMS.value
    assert (await tools.kb_backlinks(""))["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value
    assert (await tools.kb_backlinks("a", "up"))["error"][
        "code"
    ] == ErrorCode.E_INVALID_PARAMS.value
    assert (await tools.kb_extract(""))["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value
    assert (await tools.kb_extract("ftp://example.com/a.txt"))["error"]["code"] == (
        ErrorCode.E_EXTRACT_UNSUPPORTED.value
    )


async def test_kb_extract_local_failure_reasons(tmp_path: Path) -> None:
    tools = _tools(tmp_path)

    missing = await tools.kb_extract(str(tmp_path / "missing.txt"))
    assert missing["error"]["code"] == ErrorCode.E_EXTRACT_FAILED.value
    assert missing["error"]["details"]["reason"] == "not_found"

    bad = tmp_path / "bad.txt"
    bad.write_bytes(b"\xff\xfe\x00")
    decoded = await tools.kb_extract(str(bad))
    assert decoded["error"]["details"]["reason"] == "decode"

    corrupt = tmp_path / "bad.docx"
    corrupt.write_bytes(b"not a zip")
    parsed = await tools.kb_extract(str(corrupt))
    assert parsed["error"]["details"]["reason"] == "parse_failed"


async def test_kb_extract_local_too_large_and_output_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _tools(tmp_path)
    path = tmp_path / "big.txt"
    path.write_text("0123456789", encoding="utf-8")

    monkeypatch.setattr(kb_tools_module, "MAX_EXTRACT_BYTES", 4)
    too_large = await tools.kb_extract(str(path))
    assert too_large["error"]["code"] == ErrorCode.E_PAYLOAD_TOO_LARGE.value

    monkeypatch.setattr(kb_tools_module, "MAX_EXTRACT_BYTES", 20 * 1024 * 1024)
    monkeypatch.setattr(kb_tools_module, "MAX_EXTRACT_OUTPUT_BYTES", 4)
    truncated = await tools.kb_extract(str(path))
    assert truncated["text"] == "0123"
    assert truncated["bytes"] == 10
    assert truncated["truncated"] is True


class _Headers:
    def __init__(self, content_type: str) -> None:
        self._content_type = content_type

    def get_content_type(self) -> str:
        return self._content_type


class _Response:
    def __init__(self, data: bytes, content_type: str) -> None:
        self._data = data
        self.headers = _Headers(content_type)

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self, size: int = -1) -> bytes:
        return self._data if size < 0 else self._data[:size]


async def test_kb_extract_url_html_and_content_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _tools(tmp_path)

    def html(request: object, timeout: float) -> _Response:
        del request, timeout
        return _Response(b"<h1>URL title</h1>", "text/html")

    monkeypatch.setattr(urllib.request, "urlopen", html)
    result = await tools.kb_extract("https://example.com/a")
    assert result["source_type"] == "html"
    assert "# URL title" in result["text"]

    def other(request: object, timeout: float) -> _Response:
        del request, timeout
        return _Response(b"binary", "application/octet-stream")

    monkeypatch.setattr(urllib.request, "urlopen", other)
    rejected = await tools.kb_extract("https://example.com/b")
    assert rejected["error"]["details"]["reason"] == "content_type"


async def test_kb_extract_url_failure_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _tools(tmp_path)

    def http_error(request: object, timeout: float) -> _Response:
        del request, timeout
        raise urllib.error.HTTPError("https://example.com", 404, "not found", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", http_error)
    assert (await tools.kb_extract("https://example.com/404"))["error"]["details"]["reason"] == (
        "http_status"
    )

    def timeout(request: object, timeout: float) -> _Response:
        del request, timeout
        raise TimeoutError

    monkeypatch.setattr(urllib.request, "urlopen", timeout)
    assert (await tools.kb_extract("https://example.com/slow"))["error"]["details"]["reason"] == (
        "timeout"
    )

    def url_error(request: object, timeout: float) -> _Response:
        del request, timeout
        raise urllib.error.URLError("boom")

    monkeypatch.setattr(urllib.request, "urlopen", url_error)
    assert (await tools.kb_extract("https://example.com/x"))["error"]["details"]["reason"] == (
        "fetch_failed"
    )


async def test_kb_extract_url_too_large(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = _tools(tmp_path)
    monkeypatch.setattr(kb_tools_module, "MAX_URL_BYTES", 4)

    def large(request: object, timeout: float) -> _Response:
        del request, timeout
        return _Response(b"12345", "text/html")

    monkeypatch.setattr(urllib.request, "urlopen", large)
    result = await tools.kb_extract("https://example.com/big")
    assert result["error"]["code"] == ErrorCode.E_PAYLOAD_TOO_LARGE.value


async def test_kb_extract_url_pdf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pypdf import PdfWriter

    tools = _tools(tmp_path)
    path = tmp_path / "remote.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    with path.open("wb") as handle:
        writer.write(handle)
    payload = path.read_bytes()

    def pdf(request: object, timeout: float) -> _Response:
        del request, timeout
        return _Response(payload, "application/pdf")

    monkeypatch.setattr(urllib.request, "urlopen", pdf)
    result = await tools.kb_extract("https://example.com/a.pdf")
    assert result["source_type"] == "pdf"


def test_kb_tools_from_config(tmp_path: Path) -> None:
    config = ClientConfig.model_validate(
        {
            "version": 1,
            "client": {"id": "c", "name": "n"},
            "center": {"ws_url": "ws://localhost:8080/ws", "api_url": "http://localhost:8080"},
            "credentials": {"token_store": "inline", "token": "t"},
            "knowledge": {
                "node_id": "c",
                "workspace": str(tmp_path / "ws"),
                "state_dir": str(tmp_path / "state"),
            },
            "logging": {"file": str(tmp_path / "log/client.log")},
        }
    )

    tools = KbTools.from_config(config)

    assert Path(tools.workspace) == tmp_path / "ws"
    assert Path(tools.state_dir) == tmp_path / "state"
