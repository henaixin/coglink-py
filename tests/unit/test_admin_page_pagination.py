"""Admin page pagination and batch-selection rendering contracts."""

from coglink.center.admin.pages import _pagination, _render_submissions, _render_tasks


def test_pagination_keeps_filters_and_builds_previous_cursor_stack() -> None:
    first = _pagination(
        {"next_cursor": "opaque-1"},
        path="/admin/devices",
        query={"state": "disabled", "sort": "created_at"},
        cursor=None,
        previous=[],
        count=2,
        total=5,
    )
    assert "第 1 页 / 本页 2 条 / 共 5 条" in first
    assert "state=disabled" in first
    assert "cursor=opaque-1" in first
    assert "prev_cursor" in first

    second = _pagination(
        {"next_cursor": "opaque-2"},
        path="/admin/devices",
        query={"state": "disabled"},
        cursor="opaque-1",
        previous=[""],
        count=2,
    )
    assert "第 2 页 / 本页 2 条" in second
    assert "上一页" in second
    assert "cursor=opaque-1" in second
    assert "cursor=opaque-2" in second


def test_submission_batch_controls_are_bound_to_current_page_rows() -> None:
    html = _render_submissions(
        {
            "submissions": [
                {"submission_id": "sub-1", "status": "pending"},
                {"submission_id": "sub-2", "status": "rejected"},
            ]
        },
        role="admin",
        csrf="csrf",
    )
    assert 'id="submission-select-all"' in html
    assert 'id="submission-selected-count">已选 0 个' in html
    assert 'id="submission-batch-submit" type="submit" disabled' in html
    assert 'name="submission_id" value="sub-1"' in html
    assert "form.addEventListener('submit'" in html
    assert "submit.textContent='提交中…'" in html
    assert html.index('name="submission_id" value="sub-1"') > html.index(
        '<form method="post" action="/admin/kb/submissions/batch">'
    )
    assert "const boxes=[...document.querySelectorAll" in html


def test_staged_submission_is_not_selectable_again() -> None:
    html = _render_submissions(
        {
            "submissions": [
                {
                    "submission_id": "sub-staged",
                    "status": "accepted",
                    "staged_at": "2026-12-20T01:00:00Z",
                }
            ]
        },
        role="admin",
        csrf="csrf",
    )
    assert 'value="sub-staged"' not in html
    assert "待发布" in html


def test_submission_batch_form_preserves_status_filter() -> None:
    html = _render_submissions(
        {"submissions": [{"submission_id": "sub-accepted", "status": "accepted"}]},
        role="admin",
        csrf="csrf",
        status="accepted",
    )
    assert 'name="status" value="accepted"' in html


def test_task_page_reports_last_page_without_inventing_total() -> None:
    html = _render_tasks(
        {"tasks": [{"task_id": "task-1", "status": "succeeded"}]},
        role="admin",
        pagination=(
            '<nav class="pagination">第 2 页 / 本页 1 条，已是最后一页</nav>'
        ),
    )
    assert "第 2 页 / 本页 1 条" in html
    assert "已是最后一页" in html
    assert "总页数" not in html
