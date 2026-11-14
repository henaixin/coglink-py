"""P3-12 / P3-13：`sync_*` 5 个工具的 MCP 契约与决策字段。

本文件只断言 `specs/R3-P3.md` §2 与 `03` §4 / `11` §7.4 写明的形状：

- 工具面恰好 17 个；`sync_publish` / `sync_set_submission_status` /
  `sync_mark_applied` **不存在**（SUB-008）；
- `sync_status` 一次给全版本、`uncommitted`、`can_download`、`blocked_reason`；
- `sync_submit` 的回执不含正文，`base_version` 省略时取本地镜像版本；
- `sync_list_submissions` / `sync_get_submission` 只用 `client_token`、作用域固定 self，
  取他人提交返回 `E_AUTH_FORBIDDEN` 且不泄露 id 是否存在（SUB-003）；
- `sync_download` 的 `discard_uncommitted` 必须带 `discard_reason`。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from coglink.center.app import create_app
from coglink.center.knowledge.draft import DraftService
from coglink.center.knowledge.release import ReleaseService
from coglink.center.knowledge.submission import SubmissionChange, SubmissionService
from coglink.client.kb_tools import KbTools
from coglink.client.mcp_server import LjbTools, build_server
from coglink.client.sync_tools import SyncTools
from coglink.common.config import CenterConfig
from coglink.common.db import Database, SingleWriter, default_migrations_dir
from coglink.protocol.errors import ErrorCode
from coglink.protocol.tools import TOOL_GROUPS, ToolGroup

FORBIDDEN_TOOLS = {"sync_publish", "sync_set_submission_status", "sync_mark_applied"}


@dataclass(slots=True)
class Harness:
    tools: SyncTools
    kb: KbTools
    server: object
    release: ReleaseService
    draft: DraftService
    submissions: SubmissionService
    workspace: Path
    state_dir: Path
    transport: httpx.ASGITransport


def _center_config(tmp_path: Path) -> CenterConfig:
    secret_key = tmp_path / "etc" / "secret_key"
    secret_key.parent.mkdir(parents=True, exist_ok=True)
    secret_key.write_text("test-secret-key\n", encoding="utf-8")
    return CenterConfig.model_validate(
        {
            "version": 1,
            "server": {"public_url": "https://coglink.test"},
            "storage": {
                "admin_db": (tmp_path / "admin.db").as_posix(),
                "forward_db": (tmp_path / "forward.db").as_posix(),
                "knowledge_db": (tmp_path / "knowledge.db").as_posix(),
                "blob_dir": (tmp_path / "blobs").as_posix(),
            },
            "security": {"secret_key_file": secret_key.as_posix()},
            "logging": {"dir": (tmp_path / "log").as_posix()},
        }
    )


async def _seed_v1(release: ReleaseService, draft: DraftService) -> None:
    await draft.put_file(
        path="docs/a.md",
        content="---\ntitle: A\n---\n\n板卡 v1。\n".encode(),
        expected_revision=1,
        updated_by="fixture-admin",
    )
    await release.publish(summary="V1.0", created_by="fixture-admin")


@pytest.fixture
async def harness(
    tmp_path: Path,
    forward_db: Path,
    admin_db: Path,
    creds: dict[str, str],
) -> AsyncIterator[Harness]:
    assert forward_db.exists() and admin_db.exists()
    config = _center_config(tmp_path)
    app = create_app(config)
    async with app.router.lifespan_context(app):
        database = Database(
            path=tmp_path / "knowledge.db",
            migrations_dir=default_migrations_dir("center_knowledge"),
        )
        database.migrate()
        writer = SingleWriter(database, name="sync-contract-publish")
        await writer.start()
        release = ReleaseService(writer)
        draft = DraftService(writer, release)
        submissions = SubmissionService(writer, release, draft)
        await _seed_v1(release, draft)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://center.test") as http:
            workspace = tmp_path / "workspace"
            workspace.mkdir()
            state_dir = tmp_path / "state"
            tools = SyncTools(
                node_id=creds["client_id"],
                workspace=workspace,
                state_dir=state_dir,
                api_url="http://center.test",
                client_token=creds["client_token"],
                http_client=http,
            )
            kb = KbTools(workspace=workspace, state_dir=state_dir)
            try:
                yield Harness(
                    tools=tools,
                    kb=kb,
                    server=build_server(LjbTools(), kb, tools),
                    release=release,
                    draft=draft,
                    submissions=submissions,
                    workspace=workspace,
                    state_dir=state_dir,
                    transport=transport,
                )
            finally:
                await tools.aclose()
        await writer.close()


async def _pull_v1(harness: Harness) -> dict[str, object]:
    result = await harness.tools.sync_download()
    assert "error" not in result, result
    assert result["version"] == "V1.0"
    return result


def _write(workspace: Path, path: str, text: str) -> None:
    target = workspace / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


# --------------------------------------------------------------------- 工具面


async def test_registers_exactly_seventeen_tools(harness: Harness) -> None:
    listed = await harness.server.list_tools()  # type: ignore[attr-defined]
    names = {tool.name for tool in listed}
    expected = {
        member.value
        for group in (ToolGroup.LJB, ToolGroup.KB, ToolGroup.SYNC)
        for member in TOOL_GROUPS[group]
    }
    assert names == expected
    assert len(names) == 17


async def test_three_removed_tools_do_not_exist(harness: Harness) -> None:
    """SUB-008：发布、审核、applied 直写都不在工具面。"""
    names = {tool.name for tool in await harness.server.list_tools()}  # type: ignore[attr-defined]
    assert not (names & FORBIDDEN_TOOLS)


# ------------------------------------------------------------------- sync_status


async def test_sync_status_before_first_sync(harness: Harness) -> None:
    status = await harness.tools.sync_status()

    assert "error" not in status, status
    assert status["node_id"] == "client-lab"
    assert status["local_version"] is None
    assert status["applied_version"] is None
    assert status["center_latest"] == "V1.0"
    assert status["update_available"] is True
    assert status["uncommitted"]["count"] == 0
    assert status["can_download"] is True
    assert status["blocked_reason"] is None
    assert set(status) == {
        "node_id",
        "local_version",
        "applied_version",
        "center_latest",
        "update_available",
        "uncommitted",
        "can_download",
        "blocked_reason",
        "last_sync",
        "pending_report",
        "warnings",
    }


async def test_sync_status_reports_already_latest_after_download(harness: Harness) -> None:
    """KB-012：本地已是最新 → `already_latest`，`can_download=false`。"""
    await _pull_v1(harness)

    status = await harness.tools.sync_status()

    assert status["local_version"] == "V1.0"
    assert status["applied_version"] == "V1.0"
    assert status["center_latest"] == "V1.0"
    assert status["update_available"] is False
    assert status["can_download"] is False
    assert status["blocked_reason"] == "already_latest"


async def test_sync_status_prioritises_uncommitted_over_already_latest(harness: Harness) -> None:
    await _pull_v1(harness)
    _write(harness.workspace, "docs/a.md", "改过的板卡 v1。")

    status = await harness.tools.sync_status()

    assert status["uncommitted"]["count"] == 1
    assert status["can_download"] is False
    assert status["blocked_reason"] == "uncommitted_changes"


async def test_sync_status_offline_is_not_a_failure(harness: Harness) -> None:
    """KB-015：center 不可达 → `center_unreachable` + warning，不抛错。"""

    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    offline_http = httpx.AsyncClient(transport=httpx.MockTransport(offline))
    tools = SyncTools(
        node_id="client-lab",
        workspace=harness.workspace,
        state_dir=harness.state_dir,
        api_url="http://center.test",
        client_token="client-token-9f3c1d2e",
        http_client=offline_http,
    )
    try:
        status = await tools.sync_status()
    finally:
        await offline_http.aclose()

    assert "error" not in status, status
    assert status["center_latest"] is None
    assert status["update_available"] is None
    assert status["can_download"] is False
    assert status["blocked_reason"] == "center_unreachable"
    assert any("E_KB_SYNC_UNAVAILABLE" in item for item in status["warnings"])


# ------------------------------------------------------------------- sync_submit


async def test_sync_submit_defaults_base_version_and_has_no_body(harness: Harness) -> None:
    await _pull_v1(harness)
    _write(harness.workspace, "docs/new.md", "---\ntitle: 新\n---\n\n新内容 SECRET。\n")
    body = (harness.workspace / "docs/new.md").read_bytes()

    receipt = await harness.tools.sync_submit(
        changes=[
            {
                "path": "docs/new.md",
                "action": "add",
                "content": body.decode(),
                "md5": _md5(body),
            }
        ],
        summary="新增一页",
    )

    assert "error" not in receipt, receipt
    assert receipt["status"] == "pending"
    assert receipt["base_version"] == "V1.0"
    assert receipt["file_count"] == 1
    serialised = json.dumps(receipt, ensure_ascii=False)
    assert "SECRET" not in serialised
    assert "content" not in serialised
    assert "content_base64" not in serialised
    assert receipt["duplicates"] == []


async def test_sync_submit_updates_the_local_baseline(harness: Harness) -> None:
    await _pull_v1(harness)
    _write(harness.workspace, "docs/a.md", "更新后的板卡。")
    body = (harness.workspace / "docs/a.md").read_bytes()

    receipt = await harness.tools.sync_submit(
        changes=[
            {"path": "docs/a.md", "action": "modify", "content": body.decode(), "md5": _md5(body)}
        ]
    )

    assert "error" not in receipt, receipt
    baseline = json.loads((harness.state_dir / "submit-baseline.json").read_text(encoding="utf-8"))
    assert baseline["files"]["docs/a.md"] == _md5(body)
    assert (await harness.tools.sync_status())["uncommitted"]["count"] == 0


async def test_sync_submit_delete_of_missing_path_is_path_missing(harness: Harness) -> None:
    await _pull_v1(harness)

    result = await harness.tools.sync_submit(
        changes=[{"path": "docs/missing.md", "action": "delete"}]
    )

    assert result["error"]["code"] == ErrorCode.E_KB_PATH_MISSING.value


# ------------------------------------------------------- sync_list_submissions


async def test_sync_list_submissions_is_self_only_and_has_pending_total(harness: Harness) -> None:
    await _pull_v1(harness)
    own = await harness.tools.sync_submit(
        changes=[{"path": "docs/own.md", "action": "add", "content": "own"}]
    )
    assert "error" not in own, own
    other = await harness.submissions.create(
        node_id="node-other",
        base_version="V1.0",
        summary="别人的提交",
        changes=[SubmissionChange(path="docs/other.md", action="add", content=b"other")],
    )

    page = await harness.tools.sync_list_submissions()

    assert "error" not in page, page
    ids = {item["submission_id"] for item in page["items"]}
    assert own["submission_id"] in ids
    assert other.submission.submission_id not in ids
    assert page["pending_total"] >= 2
    assert page["next_cursor"] is None


async def test_sync_list_submissions_rejects_scope(harness: Harness) -> None:
    result = await harness.tools.sync_list_submissions(scope="all")  # type: ignore[call-arg]

    assert result["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value


async def test_sync_list_submissions_status_all_and_pagination(harness: Harness) -> None:
    await _pull_v1(harness)
    for index in range(3):
        created = await harness.tools.sync_submit(
            changes=[{"path": f"docs/{index}.md", "action": "add", "content": f"doc-{index}"}]
        )
        assert "error" not in created, created

    first = await harness.tools.sync_list_submissions(status="all", limit=2)
    assert len(first["items"]) == 2
    assert first["next_cursor"]

    rest = await harness.tools.sync_list_submissions(
        status="all", limit=2, cursor=first["next_cursor"]
    )
    assert len(rest["items"]) == 1
    assert rest["next_cursor"] is None


# -------------------------------------------------------- sync_get_submission


async def test_sync_get_submission_own_detail_and_diff(harness: Harness) -> None:
    await _pull_v1(harness)
    _write(harness.workspace, "docs/a.md", "---\ntitle: A\n---\n\n板卡 v2。\n")
    body = (harness.workspace / "docs/a.md").read_bytes()
    receipt = await harness.tools.sync_submit(
        changes=[
            {"path": "docs/a.md", "action": "modify", "content": body.decode(), "md5": _md5(body)}
        ]
    )
    assert "error" not in receipt, receipt

    detail = await harness.tools.sync_get_submission(receipt["submission_id"])

    assert "error" not in detail, detail
    assert detail["submission_id"] == receipt["submission_id"]
    assert detail["status"] == "pending"
    assert "content" not in json.dumps(detail, ensure_ascii=False)
    assert detail["diff"][0]["path"] == "docs/a.md"
    assert "板卡 v2" in detail["diff"][0]["text"]
    assert detail["truncated"] is False


async def test_sync_get_submission_other_node_is_forbidden_without_leak(harness: Harness) -> None:
    """SUB-003：他人提交 → `E_AUTH_FORBIDDEN`；不存在的 id 同码，不泄露存在性。"""
    other = await harness.submissions.create(
        node_id="node-other",
        base_version="V1.0",
        summary="别人的提交",
        changes=[SubmissionChange(path="docs/other.md", action="add", content=b"other")],
    )

    foreign = await harness.tools.sync_get_submission(other.submission.submission_id)
    missing = await harness.tools.sync_get_submission("sub_missing")

    assert foreign["error"]["code"] == ErrorCode.E_AUTH_FORBIDDEN.value
    assert missing["error"]["code"] == ErrorCode.E_AUTH_FORBIDDEN.value
    assert "node-other" not in json.dumps(foreign, ensure_ascii=False)


async def test_sync_get_submission_matches_direct_http_with_version_prefixed_api_url(
    harness: Harness,
) -> None:
    """R3 验收回归：`11` §2.1 的 `api_url` 带 `/api/v1`，工具不能再拼一层前缀。

    旧实现把 `api_url="http://host/api/v1"` 与冻结路径 `/api/v1/kb/...` 交给 httpx
    拼接，实际请求 `/api/v1/api/v1/kb/submissions/{id}`，center 返回 404，工具报
    `E_UNAVAILABLE`；而同一 token 的直取 HTTP 是 200。这里从 MCP 工具入口复现。
    """
    await _pull_v1(harness)
    _write(harness.workspace, "docs/a.md", "---\ntitle: A\n---\n\n板卡 v3。\n")
    receipt = await harness.tools.sync_submit(
        changes=[{"path": "docs/a.md", "action": "modify", "content": "板卡 v3。"}]
    )
    assert "error" not in receipt, receipt
    submission_id = receipt["submission_id"]
    token = harness.tools.client_token
    assert token is not None

    async with httpx.AsyncClient(
        transport=harness.transport, base_url="http://center.test"
    ) as direct_http:
        direct = await direct_http.get(
            f"/api/v1/kb/submissions/{submission_id}",
            headers={"Authorization": f"Bearer {token}"},
        )

    async with httpx.AsyncClient(
        transport=harness.transport, base_url="http://center.test/api/v1"
    ) as prefixed_http:
        prefixed_tools = SyncTools(
            node_id=harness.tools.node_id,
            workspace=harness.workspace,
            state_dir=harness.state_dir,
            api_url="http://center.test/api/v1",
            client_token=token,
            http_client=prefixed_http,
        )
        prefixed_server = build_server(LjbTools(), harness.kb, prefixed_tools)
        try:
            result = await prefixed_server.call_tool(  # type: ignore[attr-defined]
                "sync_get_submission", {"submission_id": submission_id}
            )
        finally:
            await prefixed_tools.aclose()

    assert direct.status_code == 200, direct.text
    assert result.is_error is False, result.content[0].text
    tool_payload = json.loads(result.content[0].text)
    assert tool_payload["submission_id"] == submission_id
    assert tool_payload["submission_id"] == json.loads(direct.text)["submission_id"]


async def test_sync_get_submission_truncates_by_max_bytes(harness: Harness) -> None:
    await _pull_v1(harness)
    large = "\n".join(f"第 {index} 行：板卡排查记录。" for index in range(200))
    _write(harness.workspace, "docs/large.md", large)
    receipt = await harness.tools.sync_submit(
        changes=[{"path": "docs/large.md", "action": "add", "content": large}]
    )
    assert "error" not in receipt, receipt

    detail = await harness.tools.sync_get_submission(receipt["submission_id"], max_bytes=200)

    assert detail["truncated"] is True
    assert len(detail["diff"][0]["text"].encode()) <= 200


# ----------------------------------------------------------------- sync_download


async def test_sync_download_already_latest_is_noop(harness: Harness) -> None:
    await _pull_v1(harness)
    active_before = (harness.state_dir / "mirror" / "active.json").read_bytes()

    result = await harness.tools.sync_download()

    assert "error" not in result, result
    assert result["already_latest"] is True
    assert result["changed_files"] == 0
    assert (harness.state_dir / "mirror" / "active.json").read_bytes() == active_before


async def test_sync_download_discard_requires_reason(harness: Harness) -> None:
    """KB-024：`discard_uncommitted=true` 缺 `discard_reason` → `E_INVALID_PARAMS`。"""
    await _pull_v1(harness)
    _write(harness.workspace, "docs/tmp.md", "临时内容")

    result = await harness.tools.sync_download(discard_uncommitted=True)

    assert result["error"]["code"] == ErrorCode.E_INVALID_PARAMS.value


async def test_sync_download_discard_writes_audit_and_keeps_workspace(harness: Harness) -> None:
    """KB-025 / KB-026：放弃本地增量后下载成功，审计留痕，工作区文件原样存在。"""
    await _pull_v1(harness)
    _write(harness.workspace, "docs/local-only.md", "只在本地的排查记录")
    await harness.draft.put_file(
        path="docs/b.md",
        content=b"center b",
        expected_revision=(await harness.draft.get_draft()).revision,
        updated_by="fixture-admin",
    )
    await harness.release.publish(summary="V1.1", created_by="fixture-admin")

    result = await harness.tools.sync_download(
        discard_uncommitted=True, discard_reason="临时排查文件，不需要进知识库"
    )

    assert "error" not in result, result
    assert result["version"] == "V1.1"
    assert result["discarded"]["count"] == 1
    assert result["discarded"]["paths_sample"] == ["docs/local-only.md"]
    audit = (harness.state_dir / "sync-audit.log").read_text(encoding="utf-8").splitlines()
    assert len(audit) == 1
    entry = json.loads(audit[0])
    assert entry["action"] == "discard_uncommitted"
    assert entry["reason"] == "临时排查文件，不需要进知识库"
    assert entry["files"][0]["path"] == "docs/local-only.md"
    assert (harness.workspace / "docs/local-only.md").read_text(encoding="utf-8") == (
        "只在本地的排查记录"
    )


async def test_sync_download_no_longer_contains_discarded_file(harness: Harness) -> None:
    """KB-026：新镜像不含被放弃的文件，但检索仍以 `origin=local` 命中。"""
    await _pull_v1(harness)
    _write(harness.workspace, "docs/local-only.md", "本地独有的板卡记录")
    await harness.draft.put_file(
        path="docs/b.md",
        content=b"center b",
        expected_revision=(await harness.draft.get_draft()).revision,
        updated_by="fixture-admin",
    )
    await harness.release.publish(summary="V1.1", created_by="fixture-admin")

    result = await harness.tools.sync_download(
        discard_uncommitted=True, discard_reason="临时排查文件"
    )
    assert "error" not in result, result
    assert not (harness.state_dir / "mirror" / "versions" / "V1.1" / "docs/local-only.md").exists()

    await harness.kb.kb_reindex()
    search = await harness.kb.kb_search("本地独有")
    assert [(row[0], row[4]) for row in search["rows"]] == [("docs/local-only.md", "local")]


def test_sync_tools_from_config(tmp_path: Path) -> None:
    from coglink.common.config import ClientConfig

    config = ClientConfig.model_validate(
        {
            "version": 1,
            "client": {"id": "node-home", "name": "n"},
            "center": {"ws_url": "ws://localhost:8080/ws", "api_url": "http://localhost:8080"},
            "credentials": {"token_store": "inline", "token": "t"},
            "knowledge": {
                "node_id": "node-home",
                "workspace": str(tmp_path / "ws"),
                "state_dir": str(tmp_path / "state"),
            },
            "logging": {"file": str(tmp_path / "log/client.log")},
        }
    )

    tools = SyncTools.from_config(config)

    assert tools.node_id == "node-home"
    assert Path(tools.workspace) == tmp_path / "ws"


def test_sync_state_round_trip(tmp_path: Path) -> None:
    from coglink.kb.sync_state import read_sync_state, write_sync_state

    write_sync_state(
        tmp_path,
        mirror_version="V1.2",
        manifest_md5="abc",
        pending_report=True,
    )
    state = read_sync_state(tmp_path)

    assert state is not None
    assert state.mirror_version == "V1.2"
    assert state.manifest_md5 == "abc"
    assert state.pending_report is True
    assert (
        sqlite3.connect(tmp_path / "index.db")
        .execute("SELECT COUNT(*) FROM kb_sync_state")
        .fetchone()[0]
        == 1
    )
