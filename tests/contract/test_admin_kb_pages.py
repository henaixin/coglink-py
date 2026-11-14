"""P4-05：知识库版本 / 审核 / 草稿 / 分发页面（`specs/R4-P4.md` 注 2/注 9、ADMIN-010、SEC-008）。

页面判据沿用 §4.2 的约定：以 ADMIN-010（无直连 DB）与 SEC-008（默认转义）为主，
另加注 9 的角色可见性矩阵。所有请求都是真 HTTP + HTML 断言，不 mock 服务层。
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from urllib.parse import quote

import pytest
from starlette.testclient import TestClient

from coglink.common.ids import new_ulid
from coglink.common.time import utc_now_rfc3339

KB = "/api/v1/admin/kb"
PAGE_RELEASES = "/admin/kb/releases"
PAGE_RELEASE_DETAIL = "/admin/kb/releases/{version}"
PAGE_SUBMISSIONS = "/admin/kb/submissions"
PAGE_SUBMISSION_DETAIL = "/admin/kb/submissions/{submission_id}"
PAGE_DRAFT = "/admin/kb/draft"
PAGE_DRAFT_FILE = "/admin/kb/draft/files/{path:path}"
PAGE_NODES = "/admin/kb/nodes"
PAGE_NODE_DETAIL = "/admin/kb/nodes/{node_id}"

PAGES_MODULE = (
    Path(__file__).resolve().parents[2] / "src" / "coglink" / "center" / "admin" / "pages.py"
)

_LABEL_ACCEPT = "接受提交"
_LABEL_REJECT = "拒绝提交"
_LABEL_SAVE = "保存文件"
_LABEL_DELETE = "删除文件"
_LABEL_PUBLISH = "发布草稿"


def _url_path(path: str) -> str:
    return quote(path, safe="/")


def _page_draft_file(path: str) -> str:
    return PAGE_DRAFT_FILE.replace("{path:path}", _url_path(path))


def _put_file(
    center: TestClient,
    headers: dict[str, str],
    *,
    path: str,
    content: str,
    revision: int,
) -> object:
    return center.put(
        f"{KB}/draft/files/{_url_path(path)}",
        headers=headers,
        json={"content": content, "expected_revision": revision},
    )


def _publish(center: TestClient, headers: dict[str, str], *, summary: str = "发布") -> object:
    return center.post(f"{KB}/releases", headers=headers, json={"summary": summary})


def _bootstrap(center: TestClient, headers: dict[str, str]) -> None:
    response = _put_file(center, headers, path="docs/base.md", content="# base\n", revision=1)
    assert response.status_code == 200, response.text  # type: ignore[union-attr]
    created = _publish(center, headers, summary="bootstrap")
    assert created.status_code == 201, created.text  # type: ignore[union-attr]


def _create_node(center: TestClient, headers: dict[str, str], *, name: str) -> dict:
    response = center.post(f"{KB}/nodes", headers=headers, json={"name": name})
    assert response.status_code == 201, response.text
    body = response.json()
    assert isinstance(body, dict)
    return body


def _submit(
    center: TestClient,
    *,
    node_id: str,
    token: str,
    path: str = "docs/new.md",
    summary: str = "提交",
    content: str = "# new\n",
) -> dict:
    response = center.post(
        "/api/v1/kb/submissions",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "node_id": node_id,
            "base_version": "V1.0",
            "summary": summary,
            "changes": [{"path": path, "action": "add", "content": content}],
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert isinstance(body, dict)
    return body


# ------------------------------------------------------------------ 版本页


def test_release_list_and_detail_with_diff(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    _bootstrap(center, admin_headers)
    changed = _put_file(
        center,
        admin_headers,
        path="docs/base.md",
        content="# base v2\n",
        revision=1,
    )
    assert changed.status_code == 200, changed.text
    published = _publish(center, admin_headers, summary="第二版")
    assert published.status_code == 201, published.text

    listing = center.get(PAGE_RELEASES, headers=admin_headers)
    assert listing.status_code == 200, listing.text
    assert "V1.1" in listing.text
    assert "V1.0" in listing.text
    assert _LABEL_PUBLISH in listing.text

    detail = center.get(
        PAGE_RELEASE_DETAIL.format(version="V1.1"),
        headers=admin_headers,
        params={"from": "V1.0"},
    )
    assert detail.status_code == 200, detail.text
    assert "docs/base.md" in detail.text
    assert "modify" in detail.text

    automatic = center.get(PAGE_RELEASE_DETAIL.format(version="V1.1"), headers=admin_headers)
    assert automatic.status_code == 200, automatic.text
    assert "modify" in automatic.text


# ------------------------------------------------------------------ 审核页


def test_submission_pages_and_operator_review(
    center: TestClient, admin_headers: dict[str, str], operator_headers: dict[str, str]
) -> None:
    _bootstrap(center, admin_headers)
    node = _create_node(center, admin_headers, name="node-review")
    submission = _submit(
        center,
        node_id=str(node["node_id"]),
        token=str(node["client_token"]),
    )
    submission_id = str(submission["submission_id"])

    listing = center.get(PAGE_SUBMISSIONS, headers=operator_headers)
    assert listing.status_code == 200, listing.text
    assert submission_id in listing.text

    detail = center.get(
        PAGE_SUBMISSION_DETAIL.format(submission_id=submission_id),
        headers=operator_headers,
    )
    assert detail.status_code == 200, detail.text
    assert "docs/new.md" in detail.text
    assert _LABEL_ACCEPT in detail.text
    assert _LABEL_REJECT in detail.text

    accepted = center.post(
        f"/admin/kb/submissions/{submission_id}/review",
        headers=operator_headers,
        data={"status": "accepted", "comment": "可以"},
        follow_redirects=False,
    )
    assert accepted.status_code == 303, accepted.text

    after = center.get(
        PAGE_SUBMISSION_DETAIL.format(submission_id=submission_id),
        headers=operator_headers,
    )
    assert "accepted" in after.text


def test_viewer_cannot_review_from_page(
    center: TestClient, admin_headers: dict[str, str], viewer_headers: dict[str, str]
) -> None:
    _bootstrap(center, admin_headers)
    node = _create_node(center, admin_headers, name="node-viewer")
    submission = _submit(
        center,
        node_id=str(node["node_id"]),
        token=str(node["client_token"]),
    )
    submission_id = str(submission["submission_id"])

    detail = center.get(
        PAGE_SUBMISSION_DETAIL.format(submission_id=submission_id), headers=viewer_headers
    )
    assert detail.status_code == 200, detail.text
    assert _LABEL_ACCEPT not in detail.text
    assert _LABEL_REJECT not in detail.text

    denied = center.post(
        f"/admin/kb/submissions/{submission_id}/review",
        headers=viewer_headers,
        data={"status": "accepted"},
        follow_redirects=False,
    )
    assert denied.status_code == 403, denied.text
    assert "E_AUTH_FORBIDDEN" in denied.text


# ------------------------------------------------------------------ 草稿页


def test_draft_page_visibility_and_editing(
    center: TestClient,
    admin_headers: dict[str, str],
    operator_headers: dict[str, str],
    viewer_headers: dict[str, str],
) -> None:
    _bootstrap(center, admin_headers)

    admin_view = center.get(PAGE_DRAFT, headers=admin_headers)
    assert admin_view.status_code == 200, admin_view.text
    assert "revision" in admin_view.text

    operator_view = center.get(PAGE_DRAFT, headers=operator_headers)
    assert operator_view.status_code == 200, operator_view.text
    assert "revision" in operator_view.text
    assert _LABEL_SAVE not in operator_view.text
    assert _LABEL_DELETE not in operator_view.text

    viewer_view = center.get(PAGE_DRAFT, headers=viewer_headers)
    assert viewer_view.status_code == 403, viewer_view.text
    assert "revision" not in viewer_view.text

    file_path = "docs/new.md"
    first_save = _put_file(
        center, admin_headers, path=file_path, content="# 页面新增\n", revision=1
    )
    assert first_save.status_code == 200, first_save.text  # type: ignore[union-attr]

    edit_page = center.get(_page_draft_file(file_path), headers=admin_headers)
    assert edit_page.status_code == 200, edit_page.text
    assert _LABEL_SAVE in edit_page.text
    assert _LABEL_DELETE in edit_page.text

    saved = center.post(
        _page_draft_file(file_path),
        headers=admin_headers,
        data={"content": "# 页面再次修改\n", "expected_revision": "2"},
        follow_redirects=False,
    )
    assert saved.status_code == 303, saved.text

    draft = center.get(f"{KB}/draft", headers=admin_headers)
    assert file_path in [item["path"] for item in draft.json()["files"]]
    assert draft.json()["revision"] == 3

    removed = center.post(
        _page_draft_file(file_path) + "/delete",
        headers=admin_headers,
        data={"expected_revision": "3"},
        follow_redirects=False,
    )
    assert removed.status_code == 303, removed.text

    draft_after = center.get(f"{KB}/draft", headers=admin_headers)
    assert file_path not in [item["path"] for item in draft_after.json()["files"]]


def test_viewer_cannot_write_draft_from_page(
    center: TestClient, admin_headers: dict[str, str], viewer_headers: dict[str, str]
) -> None:
    _bootstrap(center, admin_headers)

    denied = center.post(
        _page_draft_file("docs/base.md"),
        headers=viewer_headers,
        data={"content": "# x\n", "expected_revision": "1"},
        follow_redirects=False,
    )
    assert denied.status_code == 403, denied.text
    assert "E_AUTH_FORBIDDEN" in denied.text


def test_operator_sees_no_write_buttons(
    center: TestClient, admin_headers: dict[str, str], operator_headers: dict[str, str]
) -> None:
    _bootstrap(center, admin_headers)

    releases = center.get(PAGE_RELEASES, headers=operator_headers)
    assert releases.status_code == 200, releases.text
    assert _LABEL_PUBLISH not in releases.text

    draft = center.get(PAGE_DRAFT, headers=operator_headers)
    assert draft.status_code == 200, draft.text
    assert _LABEL_SAVE not in draft.text
    assert _LABEL_DELETE not in draft.text


# ------------------------------------------------------------- 分发状态页


def test_distribution_page_shows_applied_version_and_last_error(
    center: TestClient,
    admin_headers: dict[str, str],
    viewer_headers: dict[str, str],
    knowledge_db: Path,
) -> None:
    _bootstrap(center, admin_headers)
    node = _create_node(center, admin_headers, name="node-dist")
    node_id = str(node["node_id"])

    conn = sqlite3.connect(knowledge_db, isolation_level=None)
    try:
        conn.execute(
            "INSERT INTO kb_node_applied (node_id, applied_version, last_check_at,"
            " last_sync_at, last_status, last_error_code, bytes_downloaded, duration_ms,"
            " updated_at) VALUES (?, 'V1.0', ?, ?, 'failed', 'E_KB_HASH_MISMATCH', 10, 5, ?)",
            (node_id, utc_now_rfc3339(), utc_now_rfc3339(), utc_now_rfc3339()),
        )
        conn.execute(
            "INSERT INTO kb_sync_event (event_id, node_id, request_id, kind, from_version,"
            " to_version, mode, status, error_code, bytes, duration_ms, created_at)"
            " VALUES (?, ?, 'req-sync', 'download', NULL, 'V1.1', 'delta', 'failed',"
            " 'E_KB_HASH_MISMATCH', 10, 5, ?)",
            (new_ulid(), node_id, utc_now_rfc3339()),
        )
    finally:
        conn.close()

    listing = center.get(PAGE_NODES, headers=viewer_headers)
    assert listing.status_code == 200, listing.text
    assert "node-dist" in listing.text
    assert "V1.0" in listing.text
    assert "E_KB_HASH_MISMATCH" in listing.text

    detail = center.get(PAGE_NODE_DETAIL.format(node_id=node_id), headers=viewer_headers)
    assert detail.status_code == 200, detail.text
    assert "E_KB_HASH_MISMATCH" in detail.text
    assert "req-sync" in detail.text


# ------------------------------------------------------------------ SEC-008


_SCRIPT = "<script>alert('s')</script>"
_IMAGE = "<img src=x onerror=alert(1)>"


def test_sec_008_kb_pages_escape_dynamic_values(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    _bootstrap(center, admin_headers)
    node = _create_node(center, admin_headers, name=_IMAGE)
    submission = _submit(
        center,
        node_id=str(node["node_id"]),
        token=str(node["client_token"]),
        path=f"docs/{_SCRIPT}.md",
        summary=_SCRIPT,
        content=_IMAGE,
    )
    submission_id = str(submission["submission_id"])

    assert (
        _put_file(
            center,
            admin_headers,
            path=f"docs/{_SCRIPT}.md",
            content=_IMAGE,
            revision=1,
        ).status_code
        == 200
    )

    escaped_sources = (
        PAGE_RELEASES,
        PAGE_RELEASE_DETAIL.format(version="V1.0"),
        PAGE_SUBMISSIONS,
        PAGE_SUBMISSION_DETAIL.format(submission_id=submission_id),
        PAGE_DRAFT,
        _page_draft_file(f"docs/{_SCRIPT}.md"),
        PAGE_NODES,
        PAGE_NODE_DETAIL.format(node_id=node["node_id"]),
    )
    escaped_seen = False
    for path in escaped_sources:
        response = center.get(path, headers=admin_headers)
        assert response.status_code == 200, (path, response.text)
        # 原文绝不出现；命中的页面必须给出实体形式。
        assert _SCRIPT not in response.text, path
        assert _IMAGE not in response.text, path
        if "&lt;script&gt;" in response.text or "&lt;img" in response.text:
            escaped_seen = True
    assert escaped_seen, "所有页面都没有出现转义后的动态值，XSS 断言没有命中面"


# ------------------------------------------------------------------ ADMIN-010


_FORBIDDEN_PAGE_TOKENS = (
    "sqlite3",
    "SingleWriter",
    "from coglink.common.db",
    "SELECT ",
    "INSERT ",
    "UPDATE ",
    "DELETE FROM",
)


def test_admin_010_page_module_has_no_database_access() -> None:
    assert PAGES_MODULE.is_file(), f"页面模块不存在：{PAGES_MODULE}"
    source = PAGES_MODULE.read_text(encoding="utf-8")
    hits = [token for token in _FORBIDDEN_PAGE_TOKENS if token in source]
    assert hits == [], f"页面模块出现直连数据库痕迹：{hits}"


def test_admin_010_kb_pages_only_hit_admin_api(
    center: TestClient,
    admin_headers: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    _bootstrap(center, admin_headers)
    node = _create_node(center, admin_headers, name="node-log")
    _submit(
        center,
        node_id=str(node["node_id"]),
        token=str(node["client_token"]),
    )

    with caplog.at_level(logging.INFO, logger="coglink.center.admin.pages"):
        for path in (
            PAGE_RELEASES,
            PAGE_SUBMISSIONS,
            PAGE_DRAFT,
            PAGE_NODES,
        ):
            response = center.get(path, headers=admin_headers)
            assert response.status_code == 200, (path, response.text)

    paths: list[str] = []
    for record in caplog.records:
        fields = getattr(record, "coglink_fields", None)
        if isinstance(fields, dict) and "path" in fields:
            paths.append(str(fields["path"]))
    assert paths
    assert all(path.startswith("/api/v1/admin/") for path in paths), paths
