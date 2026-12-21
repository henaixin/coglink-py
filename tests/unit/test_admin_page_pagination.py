"""Admin pagination and batch-selection rendering contracts."""

from coglink.center.admin.pages import _render_submissions, _render_tasks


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
