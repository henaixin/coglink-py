"""P14-019 / P14-019b：管理页视觉层的两条硬约束。"""

from __future__ import annotations

import re

from coglink.center.admin.pages import _STYLE, _error_page, _page

_EXTERNAL_ASSET = re.compile(
    r"<(?:link|script)\b[^>]*(?:href|src)\s*=\s*[\"']?https?://",
    re.IGNORECASE,
)


def test_inline_only() -> None:
    """页面只带内联样式：没有外链 CSS/JS，样式覆盖配色与窄屏。"""
    rendered = _page("任务列表", "<p>示例</p>", role="admin")

    assert "<style>" in rendered
    assert _EXTERNAL_ASSET.search(rendered) is None
    assert "http://" not in rendered
    assert "https://" not in rendered

    assert "@media" in _STYLE
    assert "720px" in _STYLE
    for status_class in ("td.st-ok", "td.st-fail", "td.st-run"):
        assert status_class in _STYLE


def test_table_and_error_page() -> None:
    """表格有斑马纹；错误页给下一步指引，而不是裸状态码。"""
    assert "nth-child(even)" in _STYLE
    assert "position:sticky" in _STYLE

    response = _error_page(500, {"error": {"code": "E_INTERNAL", "message": "内部错误"}})
    body = response.body.decode("utf-8")

    assert "下一步" in body
    assert "请" in body
    assert "<h1>500</h1>" not in body
    assert "E_INTERNAL" in body
