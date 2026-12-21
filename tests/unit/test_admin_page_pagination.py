"""Admin pagination and batch-selection rendering contracts."""

from coglink.center.admin.pages import (
    _render_devices,
    _render_draft,
    _render_releases,
    _render_submissions,
    _render_tasks,
    _requested_page_size,
)


def test_pagination_renders_numbered_controls_and_page_size_selector() -> None:
    html = _render_tasks(
        {
            "tasks": [{"task_id": "task-51", "status": "succeeded"}],
            "total": 120,
            "limit": 10,
            "next_cursor": "next",
        },
        role="admin",
        page=6,
    )

    assert "第 6 页 / 本页 1 条 / 共 120 条，约 12 页" in html
    assert 'href="/admin/tasks?limit=10"' in html
    assert 'href="/admin/tasks?limit=10&amp;page=12"' in html
    assert 'name="limit"' in html
    assert '<option value="10" selected>10</option>' in html
    assert '<option value="100">100</option>' in html
    assert "…" in html
    assert 'name="page" type="number"' in html


def test_submission_batch_controls_keep_final_pagination_filters() -> None:
    html = _render_submissions(
        {
            "submissions": [
                {"submission_id": "sub-1", "status": "accepted"},
                {
                    "submission_id": "sub-staged",
                    "status": "accepted",
                    "staged_at": "2026-12-20T01:00:00Z",
                },
            ],
            "next_cursor": "opaque-next",
        },
        role="admin",
        csrf="csrf",
        status_filter="accepted",
        staged_filter=False,
        cursor="opaque-current",
        prev_cursors=["opaque-previous"],
    )
    assert 'id="submission-select-all"' in html
    assert 'id="submission-selected-count">已选 0 个' in html
    assert 'id="submission-batch-submit" type="submit" disabled' in html
    assert 'name="submission_id" value="sub-1"' in html
    assert 'value="sub-staged"' not in html
    assert 'name="status" value="accepted"' in html
    assert 'name="staged" value="false"' in html
    assert 'name="cursor" value="opaque-current"' in html
    assert 'name="prev_cursor" value="opaque-previous"' in html
    assert "form.addEventListener('submit'" in html
    assert "submit.textContent='提交中…'" in html


def test_submission_pagination_is_outside_batch_form_and_status_links_keep_limit() -> None:
    html = _render_submissions(
        {"submissions": [{"submission_id": "sub-1", "status": "pending"}], "limit": 10},
        role="admin",
        csrf="csrf",
    )

    batch_end = html.index("</form>")
    pagination_size = html.index('<form class="pagination-size"')
    assert batch_end < pagination_size
    assert 'href="/admin/kb/submissions?status=pending&amp;limit=10"' in html


def test_device_filter_links_keep_page_size() -> None:
    html = _render_devices(
        {"devices": [], "limit": 20},
        role="admin",
        quota={},
        sort="last_seen_at",
        order="desc",
        state="",
    )

    assert (
        'href="/admin/devices?sort=last_seen_at&amp;order=desc&amp;limit=20&amp;state=active"'
        in html
    )


def test_invalid_page_size_uses_default_selected_option() -> None:
    html = _render_tasks({"tasks": [], "total": 0, "limit": 50}, role="admin")

    assert _requested_page_size(30) == 50
    assert '<option value="50" selected>50</option>' in html
    assert 'value="30"' not in html


def test_stale_draft_notice_is_rendered_once() -> None:
    html = _render_draft(
        {"files": [], "limit": 10, "total": 0},
        role="admin",
        csrf="csrf",
        notice="草稿已更新，已返回第 1 页。",
    )

    assert html.count("草稿已更新，已返回第 1 页。") == 1


def test_refresh_links_keep_page_state() -> None:
    tasks = _render_tasks(
        {"tasks": [], "limit": 10, "total": 40},
        role="admin",
        status_filter="failed",
        cursor="opaque-current",
        prev_cursors=["opaque-previous"],
        page=2,
    )
    releases = _render_releases(
        {"releases": [], "limit": 20, "total": 40},
        role="admin",
        csrf="csrf",
        cursor="opaque-current",
        prev_cursors=["opaque-previous"],
        page=2,
    )

    assert (
        'href="/admin/tasks?status=failed&amp;limit=10&amp;page=2&amp;cursor=opaque-current'
        in tasks
    )
    assert (
        'href="/admin/kb/releases?limit=20&amp;page=2&amp;cursor=opaque-current'
        in releases
    )


def test_cursor_history_has_home_and_keeps_page_size() -> None:
    html = _render_tasks(
        {"tasks": [], "limit": 10, "total": 40},
        role="admin",
        status_filter="failed",
        cursor="opaque-current",
    )

    assert 'href="/admin/tasks?status=failed&amp;limit=10"' in html
    assert 'href="/admin/tasks?status=failed&amp;limit=10">上一页' in html
