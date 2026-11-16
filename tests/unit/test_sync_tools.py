"""`sync_*` 与本地同步状态的边界分支（P3-12 / P3-13）。

集成用例已经覆盖「真 center + 真镜像」的主路径；本文件用 `httpx.MockTransport`
把网络错误、center 错误响应和参数校验逐条打出来，避免主路径之外的错误分支长期
无人执行。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from coglink.client import sync_tools as sync_tools_module
from coglink.client.sync_tools import SyncTools
from coglink.kb.snapshot import WorkspaceSnapshot
from coglink.kb.sync_state import read_sync_state, set_pending_report, write_sync_state
from coglink.protocol.errors import ErrorCode


def _tools(
    tmp_path: Path,
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    client_token: str | None = "token",
) -> tuple[SyncTools, httpx.AsyncClient]:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://center.test")
    tools = SyncTools(
        node_id="node-home",
        workspace=workspace,
        state_dir=tmp_path / "state",
        api_url="http://center.test",
        client_token=client_token,
        http_client=http,
    )
    return tools, http


def _receipt() -> dict[str, object]:
    return {
        "submission_id": "sub_test",
        "node_id": "node-home",
        "base_version": "V1.0",
        "status": "pending",
        "summary": "",
        "file_count": 0,
        "files": [],
        "duplicates": [],
    }


def _error(code: str = "E_INVALID_PARAMS") -> dict[str, object]:
    return {
        "error": {
            "code": code,
            "message": "x",
            "retryable": False,
            "source": "center",
            "request_id": "req-center",
        }
    }


def _write(root: Path, path: str, text: str) -> None:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


# --------------------------------------------------------------- 参数校验


@pytest.mark.parametrize(
    "changes",
    [
        [],
        "not-a-list",
        [{"path": "", "action": "add", "content": "x"}],
        [{"path": "a.md", "action": "move", "content": "x"}],
        [{"path": "a.md", "action": "add"}],
        [{"path": "a.md", "action": "add", "content": "x", "content_base64": "eA=="}],
        [{"path": "a.md", "action": "delete", "content": "x"}],
        [{"path": "../a.md", "action": "add", "content": "x"}],
        [{"path": "a.md", "action": "add", "content": 1}],
        [{"path": "a.md", "action": "add", "content_base64": 1}],
        [{"path": "a.md", "action": "add", "content_base64": "!!!"}],
        [{"path": "a.md", "action": "add", "content": "x", "md5": 1}],
        [{"path": "a.md", "action": "add", "content": "x", "dedupe_key": 1}],
        [
            {"path": "a.md", "action": "add", "content": "x"},
            {"path": "a.md", "action": "add", "content": "y"},
        ],
    ],
)
async def test_sync_submit_rejects_bad_changes(tmp_path: Path, changes: object) -> None:
    tools, http = _tools(tmp_path, lambda request: httpx.Response(201, json=_receipt()))
    try:
        result = await tools.sync_submit(changes)  # type: ignore[arg-type]
    finally:
        await http.aclose()

    assert "error" in result, result


async def test_sync_submit_rejects_bad_summary_and_base_version(tmp_path: Path) -> None:
    tools, http = _tools(tmp_path, lambda request: httpx.Response(201, json=_receipt()))
    try:
        bad_summary = await tools.sync_submit(
            [{"path": "a.md", "action": "add", "content": "x"}],
            summary=1,  # type: ignore[arg-type]
        )
        bad_base = await tools.sync_submit(
            [{"path": "a.md", "action": "add", "content": "x"}],
            base_version=1,  # type: ignore[arg-type]
        )
    finally:
        await http.aclose()

    assert bad_summary["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value
    assert bad_base["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value


async def test_sync_submit_accepts_base64_and_delete(tmp_path: Path) -> None:
    tools, http = _tools(tmp_path, lambda request: httpx.Response(201, json=_receipt()))
    try:
        result = await tools.sync_submit(
            [
                {"path": "docs/a.md", "action": "add", "content_base64": "eA=="},
                {"path": "docs/b.md", "action": "delete"},
            ]
        )
    finally:
        await http.aclose()

    assert "error" not in result, result


async def test_sync_submit_center_unreachable_and_failure(tmp_path: Path) -> None:
    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    offline_tools, offline_http = _tools(tmp_path, offline)
    try:
        unreachable = await offline_tools.sync_submit(
            [{"path": "a.md", "action": "add", "content": "x"}]
        )
    finally:
        await offline_http.aclose()

    failure_tools, failure_http = _tools(
        tmp_path, lambda request: httpx.Response(400, json=_error())
    )
    try:
        failed = await failure_tools.sync_submit(
            [{"path": "a.md", "action": "add", "content": "x"}]
        )
    finally:
        await failure_http.aclose()

    assert unreachable["error"]["code"] == ErrorCode.E_KB_SYNC_UNAVAILABLE.value
    assert failed["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value


# ------------------------------------------------------------------- status


async def test_sync_status_without_release_adds_warning(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json={"node_id": "node-home", "applied_version": None})
        return httpx.Response(404, json=_error("E_KB_VERSION_NOT_FOUND"))

    tools, http = _tools(tmp_path, handler)
    try:
        status = await tools.sync_status()
    finally:
        await http.aclose()

    assert status["center_latest"] is None
    assert status["update_available"] is False
    assert any("E_KB_VERSION_NOT_FOUND" in item for item in status["warnings"])


async def test_sync_status_center_failure_is_passed_through(tmp_path: Path) -> None:
    tools, http = _tools(
        tmp_path, lambda request: httpx.Response(401, json=_error("E_AUTH_UNAUTHORIZED"))
    )
    try:
        result = await tools.sync_status()
    finally:
        await http.aclose()

    assert result["error"]["code"] == "E_AUTH_UNAUTHORIZED"


async def test_sync_status_warns_when_snapshot_is_truncated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        sync_tools_module,
        "take_snapshot",
        lambda *args, **kwargs: WorkspaceSnapshot(entries=(), taken_at="", truncated=True),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json={"node_id": "node-home"})
        return httpx.Response(200, json={"version": "V1.0"})

    tools, http = _tools(tmp_path, handler)
    try:
        status = await tools.sync_status()
    finally:
        await http.aclose()

    assert status["uncommitted"]["truncated"] is True
    assert any("扫描上限" in item for item in status["warnings"])


# ----------------------------------------------------------------- download


async def test_sync_download_argument_validation(tmp_path: Path) -> None:
    tools, http = _tools(tmp_path, lambda request: httpx.Response(200, json={}))
    try:
        bad_mode = await tools.sync_download(mode="turbo")
        bad_flag = await tools.sync_download(discard_uncommitted="yes")  # type: ignore[arg-type]
        bad_reason = await tools.sync_download(discard_reason="x")
        bad_version = await tools.sync_download(version="")
    finally:
        await http.aclose()

    for result in (bad_mode, bad_flag, bad_reason, bad_version):
        assert result["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value


async def test_sync_download_first_sync_requires_empty_workspace(tmp_path: Path) -> None:
    tools, http = _tools(tmp_path, lambda request: httpx.Response(200, json={"version": "V1.0"}))
    _write(tools.workspace, "docs/a.md", "本地文件")
    try:
        result = await tools.sync_download()
    finally:
        await http.aclose()

    assert result["error"]["code"] == ErrorCode.E_KB_UNCOMMITTED.value
    assert "首次同步" in result["error"]["hint"]


async def test_sync_download_center_unreachable_and_empty_center(tmp_path: Path) -> None:
    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    offline_tools, offline_http = _tools(tmp_path, offline)
    try:
        unreachable = await offline_tools.sync_download()
    finally:
        await offline_http.aclose()

    empty_tools, empty_http = _tools(
        tmp_path, lambda request: httpx.Response(404, json=_error("E_KB_VERSION_NOT_FOUND"))
    )
    try:
        empty = await empty_tools.sync_download()
    finally:
        await empty_http.aclose()

    assert unreachable["error"]["code"] == ErrorCode.E_KB_SYNC_UNAVAILABLE.value
    assert empty["error"]["code"] == ErrorCode.E_KB_VERSION_NOT_FOUND.value


async def test_sync_download_bundle_error_and_unreachable(tmp_path: Path) -> None:
    def bundle_error(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/bundle"):
            return httpx.Response(404, json=_error("E_KB_VERSION_NOT_FOUND"))
        return httpx.Response(200, json={"version": "V1.0"})

    tools, http = _tools(tmp_path, bundle_error)
    try:
        failed = await tools.sync_download()
    finally:
        await http.aclose()

    def bundle_offline(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/bundle"):
            raise httpx.ConnectError("offline", request=request)
        return httpx.Response(200, json={"version": "V1.0"})

    offline_tools, offline_http = _tools(tmp_path, bundle_offline)
    try:
        unreachable = await offline_tools.sync_download()
    finally:
        await offline_http.aclose()

    assert failed["error"]["code"] == "E_KB_VERSION_NOT_FOUND"
    assert unreachable["error"]["code"] == ErrorCode.E_KB_SYNC_UNAVAILABLE.value


async def test_sync_download_bad_bundle_is_rejected_by_mirror(tmp_path: Path) -> None:
    payload = b"not a zip"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/bundle"):
            return httpx.Response(
                200,
                content=payload,
                headers={"X-Bundle-MD5": hashlib.md5(payload).hexdigest()},
            )
        return httpx.Response(200, json={"version": "V1.0"})

    tools, http = _tools(tmp_path, handler)
    try:
        result = await tools.sync_download()
    finally:
        await http.aclose()

    assert result["error"]["code"] == ErrorCode.E_KB_HASH_MISMATCH.value


async def test_retry_pending_report_success_and_failure(tmp_path: Path) -> None:
    write_sync_state(tmp_path / "state", mirror_version="V1.0", pending_report=True)

    def ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"applied_version": "V1.0"})

    tools, http = _tools(tmp_path, ok)
    try:
        await tools._retry_pending_report("node-home")  # noqa: SLF001 - 补报入口只此一处
    finally:
        await http.aclose()
    assert read_sync_state(tmp_path / "state").pending_report is False  # type: ignore[union-attr]

    write_sync_state(tmp_path / "state", mirror_version="V1.0", pending_report=True)

    def fail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json=_error("E_UNAVAILABLE"))

    tools2, http2 = _tools(tmp_path, fail)
    try:
        await tools2._retry_pending_report("node-home")  # noqa: SLF001
    finally:
        await http2.aclose()
    assert read_sync_state(tmp_path / "state").pending_report is True  # type: ignore[union-attr]


# ------------------------------------------------------------ list / get


async def test_sync_list_validation_and_center_errors(tmp_path: Path) -> None:
    tools, http = _tools(tmp_path, lambda request: httpx.Response(400, json=_error()))
    try:
        bad_status = await tools.sync_list_submissions(status="merged")
        bad_limit = await tools.sync_list_submissions(limit=0)
        bad_cursor = await tools.sync_list_submissions(cursor=1)  # type: ignore[arg-type]
        failed = await tools.sync_list_submissions()
    finally:
        await http.aclose()

    assert bad_status["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value
    assert bad_limit["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value
    assert bad_cursor["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value
    assert failed["error"]["code"] == "E_INVALID_PARAMS"


async def test_sync_list_unreachable(tmp_path: Path) -> None:
    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    tools, http = _tools(tmp_path, offline)
    try:
        result = await tools.sync_list_submissions()
    finally:
        await http.aclose()

    assert result["error"]["code"] == ErrorCode.E_KB_SYNC_UNAVAILABLE.value


async def test_sync_get_validation_and_center_errors(tmp_path: Path) -> None:
    tools, http = _tools(
        tmp_path, lambda request: httpx.Response(403, json=_error("E_AUTH_FORBIDDEN"))
    )
    try:
        empty_id = await tools.sync_get_submission("")
        bad_bytes = await tools.sync_get_submission("sub_x", max_bytes=0)
        bad_paths = await tools.sync_get_submission("sub_x", paths="docs/a.md")  # type: ignore[arg-type]
        bad_path = await tools.sync_get_submission("sub_x", paths=["../a.md"])
        forbidden = await tools.sync_get_submission("sub_x")
    finally:
        await http.aclose()

    assert empty_id["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value
    assert bad_bytes["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value
    assert bad_paths["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value
    assert bad_path["error"]["code"] == ErrorCode.E_INVALID_PATH.value
    assert forbidden["error"]["code"] == "E_AUTH_FORBIDDEN"


async def test_sync_get_unreachable_and_path_filter(tmp_path: Path) -> None:
    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    offline_tools, offline_http = _tools(tmp_path, offline)
    try:
        unreachable = await offline_tools.sync_get_submission("sub_x")
    finally:
        await offline_http.aclose()

    detail = {
        "submission_id": "sub_x",
        "status": "pending",
        "files": [
            {"path": "docs/a.md", "action": "add", "bytes": 1, "md5": "x"},
            {"path": "docs/b.md", "action": "delete", "bytes": 0, "md5": None},
        ],
    }
    tools, http = _tools(tmp_path, lambda request: httpx.Response(200, json=detail))
    try:
        filtered = await tools.sync_get_submission("sub_x", paths=["docs/a.md"])
    finally:
        await http.aclose()

    assert unreachable["error"]["code"] == ErrorCode.E_KB_SYNC_UNAVAILABLE.value
    assert [item["path"] for item in filtered["diff"]] == ["docs/a.md"]
    assert filtered["truncated"] is False


# --------------------------------------------------------------- 纯函数 / 本地


async def test_client_can_create_and_close_its_own_transport(tmp_path: Path) -> None:
    tools = SyncTools(
        node_id="node-home",
        workspace=tmp_path / "workspace",
        state_dir=tmp_path / "state",
        api_url="http://center.test",
        client_token=None,
    )
    tools._client()  # noqa: SLF001 - 只为触发懒创建
    await tools.aclose()


def test_parse_response_handles_non_json_and_non_object() -> None:
    plain = sync_tools_module._response_error(  # noqa: SLF001
        httpx.Response(500, content=b"boom")
    )
    missing = sync_tools_module._response_error(  # noqa: SLF001
        httpx.Response(404, content=b"not found")
    )
    empty = sync_tools_module._parse_response(httpx.Response(200, json=[1, 2]))  # noqa: SLF001

    assert plain["error"]["code"] == ErrorCode.E_UNAVAILABLE.value
    # 404 是「不存在」，不能报成可重试的 E_UNAVAILABLE。
    assert missing["error"]["code"] == ErrorCode.E_NOT_FOUND.value
    assert missing["error"]["retryable"] is False
    assert empty == {}


def test_api_base_url_strips_version_prefix_once() -> None:
    assert sync_tools_module._api_base_url("http://center.test/api/v1") == "http://center.test"  # noqa: SLF001
    assert sync_tools_module._api_base_url("http://center.test/api/v1/") == "http://center.test"  # noqa: SLF001
    assert sync_tools_module._api_base_url("http://center.test") == "http://center.test"  # noqa: SLF001
    assert (  # noqa: SLF001
        sync_tools_module._api_base_url("https://center.test/proxy/api/v1")
        == "https://center.test/proxy"
    )


def test_update_available_rejects_invalid_versions() -> None:
    assert sync_tools_module._update_available("V1.0", "bad") is True  # noqa: SLF001


def test_mirror_applied_at_handles_missing_and_invalid(tmp_path: Path) -> None:
    assert sync_tools_module._mirror_applied_at(tmp_path) is None  # noqa: SLF001

    (tmp_path / ".coglink-manifest.json").write_text("not json", encoding="utf-8")
    assert sync_tools_module._mirror_applied_at(tmp_path) is None  # noqa: SLF001

    (tmp_path / ".coglink-manifest.json").write_text("[]", encoding="utf-8")
    assert sync_tools_module._mirror_applied_at(tmp_path) is None  # noqa: SLF001

    (tmp_path / ".coglink-manifest.json").write_text(
        json.dumps({"applied_at": "2026-11-13T00:00:00Z"}), encoding="utf-8"
    )
    assert sync_tools_module._mirror_applied_at(tmp_path) == "2026-11-13T00:00:00Z"  # noqa: SLF001


async def test_read_workspace_blocks_escape_and_rebuild_index_tolerates_missing(
    tmp_path: Path,
) -> None:
    tools, http = _tools(tmp_path, lambda request: httpx.Response(200, json={}))
    try:
        assert tools._read_workspace("../escape.md") is None  # noqa: SLF001
        await tools._rebuild_index()  # noqa: SLF001 - 工作区存在，正常重建
    finally:
        await http.aclose()

    missing = SyncTools(
        node_id="node-home",
        workspace=tmp_path / "missing",
        state_dir=tmp_path / "state2",
        api_url="http://center.test",
        client_token=None,
    )
    await missing._rebuild_index()  # noqa: SLF001 - 目录会被自动创建，不再报错


async def test_sync_status_creates_missing_workspace_and_state_dir(tmp_path: Path) -> None:
    """同步工具也要容忍目录缺失：空目录不是失败状态。"""
    workspace = tmp_path / "workspace-missing"
    state_dir = tmp_path / "state-missing"
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
        base_url="http://center.test",
    )
    tools = SyncTools(
        node_id="node-home",
        workspace=workspace,
        state_dir=state_dir,
        api_url="http://center.test",
        client_token=None,
        http_client=http,
    )
    try:
        result = await tools.sync_status()
    finally:
        await http.aclose()

    assert "error" not in result, result
    assert workspace.is_dir()
    assert state_dir.is_dir()


def test_sync_state_read_edges_and_set_pending(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    assert read_sync_state(state_dir) is None
    set_pending_report(state_dir, True)
    assert read_sync_state(state_dir) is None

    write_sync_state(state_dir, mirror_version="V1.0", manifest_md5="abc")
    assert read_sync_state(state_dir).pending_report is False  # type: ignore[union-attr]
    set_pending_report(state_dir, True)
    assert read_sync_state(state_dir).pending_report is True  # type: ignore[union-attr]
    set_pending_report(state_dir, False)
    assert read_sync_state(state_dir).pending_report is False  # type: ignore[union-attr]

    assert sync_tools_module._optional_str(1) is None  # noqa: SLF001
    assert sync_tools_module._select_files([1, {"path": "docs/a.md"}], None) == [  # noqa: SLF001
        1,
        {"path": "docs/a.md"},
    ]


def test_sync_state_read_corrupt_database(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "index.db").write_bytes(b"not a sqlite database")
    assert read_sync_state(state_dir) is None


def test_sync_state_read_without_row(tmp_path: Path) -> None:
    from coglink.common.db import Database, default_migrations_dir

    state_dir = tmp_path / "state"
    database = Database(
        path=state_dir / "index.db",
        migrations_dir=default_migrations_dir("client_knowledge"),
    )
    database.migrate()
    assert read_sync_state(state_dir) is None
