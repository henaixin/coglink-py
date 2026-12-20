"""P4-05：知识库版本 / 审核 / 草稿 / 分发页面（`specs/R4-P4.md` 注 2/注 9、ADMIN-010、SEC-008）。

页面判据沿用 §4.2 的约定：以 ADMIN-010（无直连 DB）与 SEC-008（默认转义）为主，
另加注 9 的角色可见性矩阵。所有请求都是真 HTTP + HTML 断言，不 mock 服务层。
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from urllib.parse import quote, urlencode

import pytest
from starlette.testclient import TestClient

from coglink.common.credentials import Secret, hash_secret
from coglink.common.ids import new_ulid
from coglink.common.time import utc_now_rfc3339

KB = "/api/v1/admin/kb"
SESSION_PATH = "/api/v1/admin/session"
ADMIN_USERNAME = "root"
ADMIN_PASSWORD = "correct-horse-battery-staple"
OPERATOR_USERNAME = "operator-page"
OPERATOR_PASSWORD = "operator-page-password"
VIEWER_USERNAME = "viewer-page"
VIEWER_PASSWORD = "viewer-page-password"
PAGE_RELEASES = "/admin/kb/releases"
PAGE_RELEASE_DETAIL = "/admin/kb/releases/{version}"
PAGE_SUBMISSIONS = "/admin/kb/submissions"
PAGE_SUBMISSION_DETAIL = "/admin/kb/submissions/{submission_id}"
PAGE_DRAFT = "/admin/kb/draft"
PAGE_DRAFT_CREATE = "/admin/kb/draft/create"
PAGE_DRAFT_FILE = "/admin/kb/draft/files/{path:path}"
PAGE_DRAFT_DELETE = "/admin/kb/draft/delete/{path:path}"
PAGE_NODES = "/admin/kb/nodes"
PAGE_NODE_DETAIL = "/admin/kb/nodes/{node_id}"

PAGES_MODULE = (
    Path(__file__).resolve().parents[2] / "src" / "coglink" / "center" / "admin" / "pages.py"
)

_LABEL_ACCEPT = "接受并加入待发布"
_LABEL_REJECT = "拒绝提交"
_LABEL_SAVE = "保存文件"
_LABEL_DELETE = "删除文件"
_LABEL_PUBLISH = "发布草稿"


def _url_path(path: str) -> str:
    return quote(path, safe="/")


def _page_draft_file(path: str) -> str:
    return PAGE_DRAFT_FILE.replace("{path:path}", _url_path(path))


def _page_draft_delete(path: str) -> str:
    return PAGE_DRAFT_DELETE.replace("{path:path}", _url_path(path))


def _seed_user(admin_db: Path, *, username: str, role: str, password: str) -> None:
    """页面会话用例需要 operator / viewer 的真实登录用户。"""
    conn = sqlite3.connect(admin_db, isolation_level=None)
    try:
        conn.execute(
            "INSERT INTO admin_user (user_id, username, password_hash, role, enabled, created_at)"
            " VALUES (?, ?, ?, ?, 1, ?)",
            (
                new_ulid(),
                username,
                hash_secret(Secret(password)),
                role,
                utc_now_rfc3339(),
            ),
        )
    finally:
        conn.close()


def _login(client: TestClient, *, username: str, password: str) -> str:
    response = client.post(SESSION_PATH, json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    token = response.json()["csrf_token"]
    assert isinstance(token, str) and token
    return token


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
    https_center: TestClient, admin_headers: dict[str, str], admin_db: Path
) -> None:
    """真实浏览器路径：cookie 会话 + 表单隐藏 CSRF，operator 能完成审核。"""
    _bootstrap(https_center, admin_headers)
    node = _create_node(https_center, admin_headers, name="node-review")
    submission = _submit(
        https_center,
        node_id=str(node["node_id"]),
        token=str(node["client_token"]),
    )
    submission_id = str(submission["submission_id"])

    _seed_user(
        admin_db,
        username=OPERATOR_USERNAME,
        role="operator",
        password=OPERATOR_PASSWORD,
    )
    csrf = _login(https_center, username=OPERATOR_USERNAME, password=OPERATOR_PASSWORD)

    listing = https_center.get(PAGE_SUBMISSIONS)
    assert listing.status_code == 200, listing.text
    assert submission_id in listing.text

    detail = https_center.get(PAGE_SUBMISSION_DETAIL.format(submission_id=submission_id))
    assert detail.status_code == 200, detail.text
    assert "docs/new.md" in detail.text
    assert _LABEL_ACCEPT in detail.text
    assert _LABEL_REJECT in detail.text
    assert 'name="csrf_token"' in detail.text

    accepted = https_center.post(
        f"/admin/kb/submissions/{submission_id}/review",
        data={"status": "accepted", "comment": "可以", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert accepted.status_code == 303, accepted.text

    after = https_center.get(PAGE_SUBMISSION_DETAIL.format(submission_id=submission_id))
    assert "accepted" in after.text


def test_viewer_cannot_review_from_page(
    https_center: TestClient, admin_headers: dict[str, str], admin_db: Path
) -> None:
    _bootstrap(https_center, admin_headers)
    node = _create_node(https_center, admin_headers, name="node-viewer")
    submission = _submit(
        https_center,
        node_id=str(node["node_id"]),
        token=str(node["client_token"]),
    )
    submission_id = str(submission["submission_id"])

    _seed_user(
        admin_db,
        username=VIEWER_USERNAME,
        role="viewer",
        password=VIEWER_PASSWORD,
    )
    csrf = _login(https_center, username=VIEWER_USERNAME, password=VIEWER_PASSWORD)

    detail = https_center.get(PAGE_SUBMISSION_DETAIL.format(submission_id=submission_id))
    assert detail.status_code == 200, detail.text
    assert _LABEL_ACCEPT not in detail.text
    assert _LABEL_REJECT not in detail.text

    denied = https_center.post(
        f"/admin/kb/submissions/{submission_id}/review",
        data={"status": "accepted", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert denied.status_code == 403, denied.text
    assert "E_AUTH_FORBIDDEN" in denied.text

# ------------------------------------------------------------------ 草稿页


def test_draft_page_visibility_and_editing(
    https_center: TestClient,
    admin_headers: dict[str, str],
    operator_headers: dict[str, str],
    viewer_headers: dict[str, str],
) -> None:
    _bootstrap(https_center, admin_headers)

    admin_view = https_center.get(PAGE_DRAFT, headers=admin_headers)
    assert admin_view.status_code == 200, admin_view.text
    assert "revision" in admin_view.text

    operator_view = https_center.get(PAGE_DRAFT, headers=operator_headers)
    assert operator_view.status_code == 200, operator_view.text
    assert "revision" in operator_view.text
    assert _LABEL_SAVE not in operator_view.text
    assert _LABEL_DELETE not in operator_view.text

    viewer_view = https_center.get(PAGE_DRAFT, headers=viewer_headers)
    assert viewer_view.status_code == 403, viewer_view.text
    assert "revision" not in viewer_view.text

    file_path = "docs/new.md"
    first_save = _put_file(
        https_center, admin_headers, path=file_path, content="# 页面新增\n", revision=1
    )
    assert first_save.status_code == 200, first_save.text  # type: ignore[union-attr]

    edit_page = https_center.get(_page_draft_file(file_path), headers=admin_headers)
    assert edit_page.status_code == 200, edit_page.text
    assert _LABEL_SAVE in edit_page.text
    assert _LABEL_DELETE in edit_page.text
    assert 'name="csrf_token"' in edit_page.text

    csrf = _login(https_center, username=ADMIN_USERNAME, password=ADMIN_PASSWORD)
    saved = https_center.post(
        _page_draft_file(file_path),
        data={
            "content": "# 页面再次修改\n",
            "expected_revision": "2",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303, saved.text

    draft = https_center.get(f"{KB}/draft", headers=admin_headers)
    assert file_path in [item["path"] for item in draft.json()["files"]]
    assert draft.json()["revision"] == 3

    removed = https_center.post(
        _page_draft_delete(file_path),
        data={"expected_revision": "3", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert removed.status_code == 303, removed.text

    draft_after = https_center.get(f"{KB}/draft", headers=admin_headers)
    assert file_path not in [item["path"] for item in draft_after.json()["files"]]


def test_draft_file_named_delete_can_be_saved_and_deleted(
    https_center: TestClient, admin_headers: dict[str, str]
) -> None:
    _bootstrap(https_center, admin_headers)
    csrf = _login(https_center, username=ADMIN_USERNAME, password=ADMIN_PASSWORD)
    saved = https_center.post(
        _page_draft_file("delete"),
        data={
            "content": "# a file literally named delete\n",
            "expected_revision": "1",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303, saved.text

    page = https_center.get(_page_draft_file("delete"), headers=admin_headers)
    assert page.status_code == 200, page.text
    assert _LABEL_SAVE in page.text

    removed = https_center.post(
        _page_draft_delete("delete"),
        data={"expected_revision": "2", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert removed.status_code == 303, removed.text


def test_draft_cursor_is_bound_to_revision_and_page_recovers(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    _bootstrap(center, admin_headers)
    saved = _put_file(
        center, admin_headers, path="docs/second.md", content="# second\n", revision=1
    )
    assert saved.status_code == 200, saved.text
    saved = _put_file(
        center, admin_headers, path="docs/third.md", content="# third\n", revision=2
    )
    assert saved.status_code == 200, saved.text

    first_page = center.get(f"{KB}/draft?limit=1", headers=admin_headers)
    assert first_page.status_code == 200, first_page.text
    cursor = first_page.json()["next_cursor"]
    revision = first_page.json()["revision"]
    assert cursor

    changed = _put_file(
        center,
        admin_headers,
        path="docs/fourth.md",
        content="# fourth\n",
        revision=revision,
    )
    assert changed.status_code == 200, changed.text

    stale = center.get(f"{KB}/draft", headers=admin_headers, params={"limit": 1, "cursor": cursor})
    assert stale.status_code == 400, stale.text
    assert stale.json()["error"]["details"]["reason"] == "stale_revision"

    recovered = center.get(
        PAGE_DRAFT,
        headers=admin_headers,
        params={"limit": 1, "cursor": cursor},
    )
    assert recovered.status_code == 200, recovered.text
    assert "草稿已更新，已返回第 1 页" in recovered.text
    assert "第 1 页" in recovered.text


def test_viewer_cannot_write_draft_from_page(
    https_center: TestClient, admin_headers: dict[str, str], admin_db: Path
) -> None:
    _bootstrap(https_center, admin_headers)
    _seed_user(
        admin_db,
        username=VIEWER_USERNAME,
        role="viewer",
        password=VIEWER_PASSWORD,
    )
    csrf = _login(https_center, username=VIEWER_USERNAME, password=VIEWER_PASSWORD)

    denied = https_center.post(
        _page_draft_file("docs/base.md"),
        data={"content": "# x\n", "expected_revision": "1", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert denied.status_code == 403, denied.text
    assert "E_AUTH_FORBIDDEN" in denied.text


def test_page_form_without_csrf_is_rejected(
    https_center: TestClient, admin_headers: dict[str, str]
) -> None:
    """cookie 会话的页面写请求缺隐藏字段 → 中间件 403（M-1 的负向面）。"""
    _bootstrap(https_center, admin_headers)
    _login(https_center, username=ADMIN_USERNAME, password=ADMIN_PASSWORD)

    rejected = https_center.post(
        _page_draft_file("docs/base.md"),
        data={"content": "# 无 token\n", "expected_revision": "1"},
        follow_redirects=False,
    )
    assert rejected.status_code == 403, rejected.text
    assert "E_AUTH_FORBIDDEN" in rejected.text


def test_page_write_with_bearer_skips_csrf(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """保留一条 Bearer 页面写用例：Bearer 命中注 3 的豁免，不需要 CSRF。"""
    _bootstrap(center, admin_headers)

    saved = center.post(
        _page_draft_file("docs/base.md"),
        headers=admin_headers,
        data={"content": "# Bearer 写入\n", "expected_revision": "1"},
        follow_redirects=False,
    )
    assert saved.status_code == 303, saved.text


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
    assert "新建文件" not in draft.text

    create = center.get(PAGE_DRAFT_CREATE, headers=operator_headers)
    assert create.status_code == 403, create.text
    assert "<form" not in create.text


def test_kb_document_pages_preserve_version_and_search_links(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    _bootstrap(center, admin_headers)
    listing = center.get("/admin/kb/documents", headers=admin_headers, params={"version": "V1.0"})
    assert listing.status_code == 200, listing.text
    assert "version=V1.0" in listing.text
    detail = center.get(
        "/admin/kb/documents/docs/base.md", headers=admin_headers, params={"version": "V1.0"}
    )
    assert detail.status_code == 200, detail.text
    assert "# base" in detail.text
    search = center.get(
        "/admin/kb/search",
        headers=admin_headers,
        params={"q": "base", "scope": "release", "version": "V1.0"},
    )
    assert search.status_code == 200, search.text
    assert "/admin/kb/documents/docs/base.md?version=V1.0" in search.text


def test_documents_page_preserves_limit_in_next_page_link(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    _bootstrap(center, admin_headers)
    first = _put_file(
        center,
        admin_headers,
        path="docs/second.md",
        content="# second\n",
        revision=1,
    )
    assert first.status_code == 200
    published = _publish(center, admin_headers, summary="second")
    assert published.status_code == 201
    page = center.get("/admin/kb/documents", headers=admin_headers, params={"limit": 1})
    assert page.status_code == 200, page.text
    assert "limit=1" in page.text


def test_publish_forms_open_confirmation_and_keep_conflict_summary(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    _bootstrap(center, admin_headers)
    changed = _put_file(
        center,
        admin_headers,
        path="docs/changed.md",
        content="# changed\n",
        revision=1,
    )
    assert changed.status_code == 200
    releases = center.get(PAGE_RELEASES, headers=admin_headers)
    draft = center.get(PAGE_DRAFT, headers=admin_headers)
    assert 'method="get" action="/admin/kb/release-confirm"' in releases.text
    assert 'method="get" action="/admin/kb/release-confirm"' in draft.text

    revision = center.get(f"{KB}/draft", headers=admin_headers).json()["revision"]
    confirm = center.get(
        "/admin/kb/release-confirm", headers=admin_headers, params={"summary": "旧摘要"}
    )
    assert confirm.status_code == 200
    changed_again = _put_file(
        center, admin_headers, path="docs/other.md", content="# other\n", revision=revision
    )
    assert changed_again.status_code == 200
    conflict = center.post(
        "/admin/kb/release-confirm",
        headers=admin_headers,
        data={"summary": "旧摘要", "expected_revision": str(revision)},
        follow_redirects=False,
    )
    assert conflict.status_code == 409, conflict.text
    assert "旧摘要" in conflict.text
    assert "确认页 revision" in conflict.text


def test_delete_draft_page_is_read_only_and_publish_has_confirmation_summary(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    _bootstrap(center, admin_headers)
    deleted = center.request(
        "DELETE",
        f"{KB}/draft/files/docs/base.md",
        headers=admin_headers,
        json={"expected_revision": 1},
    )
    assert deleted.status_code == 200
    page = center.get("/admin/kb/draft/files/docs/base.md", headers=admin_headers)
    assert page.status_code == 200, page.text
    assert "已标记删除" in page.text
    assert _LABEL_SAVE not in page.text
    confirm = center.get(
        "/admin/kb/release-confirm", headers=admin_headers, params={"summary": "确认说明"}
    )
    assert confirm.status_code == 200, confirm.text
    assert "确认说明" in confirm.text
    assert "delete" in confirm.text
    revision = center.get(f"{KB}/draft", headers=admin_headers).json()["revision"]
    published = center.post(
        "/admin/kb/release-confirm",
        headers=admin_headers,
        data={"summary": "确认说明", "expected_revision": str(revision)},
        follow_redirects=False,
    )
    assert published.status_code == 302, published.text
    assert "/admin/kb/releases/V1.1" in published.headers["location"]


def test_page_revision_conflict_keeps_submitted_content(
    https_center: TestClient, admin_headers: dict[str, str]
) -> None:
    _bootstrap(https_center, admin_headers)
    csrf = _login(https_center, username=ADMIN_USERNAME, password=ADMIN_PASSWORD)
    first = https_center.post(
        _page_draft_file("docs/base.md"),
        data={"content": "# first\n", "expected_revision": "1", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert first.status_code == 303
    conflict = https_center.post(
        _page_draft_file("docs/base.md"),
        data={"content": "<script>keep me</script>", "expected_revision": "1", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert conflict.status_code == 409, conflict.text
    assert "keep me" in conflict.text
    assert "expected_revision" in conflict.text
    assert "actual_revision" in conflict.text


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


def test_batch_accept_stages_submissions_and_draft_shows_them(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """R22：批量接受两个提交 → 都进入待发布页，不自动发布。"""
    _bootstrap(center, admin_headers)
    node = _create_node(center, admin_headers, name="node-batch")
    node_id = str(node["node_id"])
    token = str(node["client_token"])
    first = _submit(center, node_id=node_id, token=token, path="docs/one.md", content="# one\n")
    second = _submit(center, node_id=node_id, token=token, path="docs/two.md", content="# two\n")

    batch = center.post(
        "/admin/kb/submissions/batch",
        headers={
            **admin_headers,
            "Content-Type": "application/x-www-form-urlencoded",
        },
        content=urlencode(
            [
                ("submission_id", str(first["submission_id"])),
                ("submission_id", str(second["submission_id"])),
            ]
        ),
    )
    assert batch.status_code == 200, batch.text
    assert "接受并加入待发布：2" in batch.text
    assert "逐条结果" in batch.text
    assert str(first["submission_id"]) in batch.text
    assert str(second["submission_id"]) in batch.text

    repeated = center.post(
        "/admin/kb/submissions/batch",
        headers={
            **admin_headers,
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data={"submission_id": str(first["submission_id"])},
    )
    assert repeated.status_code == 200, repeated.text
    assert "跳过" in repeated.text
    assert "部分失败" not in repeated.text

    draft = center.get(PAGE_DRAFT, headers=admin_headers)
    assert draft.status_code == 200, draft.text
    assert "已纳入待发布的提交" in draft.text
    assert str(first["submission_id"]) in draft.text
    assert str(second["submission_id"]) in draft.text
    assert "docs/one.md" in draft.text and "docs/two.md" in draft.text
    assert _LABEL_PUBLISH in draft.text


def test_batch_empty_selection_reports_feedback_and_preserves_filter(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    batch = center.post(
        "/admin/kb/submissions/batch",
        headers={
            **admin_headers,
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data={"status": "accepted"},
    )
    assert batch.status_code == 200, batch.text
    assert "未选择任何提交，未执行审核" in batch.text
    assert 'href="/admin/kb/submissions?status=accepted"' in batch.text
    assert "接受并加入待发布：0" not in batch.text


def test_review_page_shows_warning_when_staging_fails(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """R22：审核已接受但加入待发布失败时，页面不能只报“成功 N 个”。"""
    _bootstrap(center, admin_headers)
    node = _create_node(center, admin_headers, name="node-page-stage")
    node_id = str(node["node_id"])
    token = str(node["client_token"])
    first = _submit(center, node_id=node_id, token=token, path="docs/page-first.md")
    staged = center.post(
        f"{KB}/submissions/{first['submission_id']}/review",
        headers=admin_headers,
        json={"status": "accepted", "stage": True},
    )
    assert staged.status_code == 200, staged.text
    published = _publish(center, admin_headers, summary="V1.1")
    assert published.status_code == 201, published.text

    stale = _submit(center, node_id=node_id, token=token, path="docs/page-stale.md")
    page = center.post(
        f"{PAGE_SUBMISSIONS}/{stale['submission_id']}/review",
        headers=admin_headers,
        data={"status": "accepted", "stage": "true"},
    )
    assert page.status_code == 200, page.text
    assert "提交已接受，但没有加入待发布草稿" in page.text
    assert "E_KB_BASE_VERSION_CONFLICT" not in page.text  # 只展示可读 message/hint
