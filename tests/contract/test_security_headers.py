"""A7/A8：管理页面与 Admin API 的统一安全响应头。"""

from __future__ import annotations

from httpx import Response
from starlette.testclient import TestClient


def _assert_admin_headers(response: Response) -> None:
    headers = response.headers
    assert headers["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert "style-src 'self' 'unsafe-inline'" in headers["Content-Security-Policy"]
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Referrer-Policy"] == "no-referrer"
    assert headers["Cache-Control"] == "no-store"


def test_admin_pages_and_api_set_security_headers(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    root = center.get("/admin", headers=admin_headers, follow_redirects=False)
    login = center.get("/admin/login")
    overview = center.get("/api/v1/admin/overview", headers=admin_headers)

    for response in (root, login, overview):
        _assert_admin_headers(response)


def test_csrf_rejection_also_sets_security_headers(https_center: TestClient) -> None:
    login = https_center.post(
        "/api/v1/admin/session",
        json={"username": "root", "password": "correct-horse-battery-staple"},
    )
    assert login.status_code == 200, login.text

    rejected = https_center.post(
        "/api/v1/admin/tokens", json={"name": "missing-csrf", "role": "viewer"}
    )
    assert rejected.status_code == 403, rejected.text
    _assert_admin_headers(rejected)
