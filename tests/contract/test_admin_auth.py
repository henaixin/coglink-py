"""P4-01 认证与会话契约（`specs/R4-P4.md` §2 注 3/5/6/12、安全规则 S1~S4）。

本文件只判认证地基，不碰角色矩阵与业务端点（ADMIN-002/003/004 属第 2 批）：

1. 登录 / 登出 / 当前会话，会话 256 位随机、登录轮换、cookie 三属性；
2. CSRF 统一中间件：缺 header、错值、只带 header 不带 cookie、Bearer 豁免；
3. token 只返回一次明文，库里只有加盐哈希 + prefix，列表只回 prefix；
4. 登录失败统一 401、按用户名 5 次 / 300 秒锁定、审计、CLI 解锁；
5. SEC-003：token 撤销后立即 401；SEC-010：暴力登录被限流并留痕。
"""

from __future__ import annotations

import hashlib
import io
import sqlite3
import sys
from pathlib import Path

import pytest
import yaml
from starlette.testclient import TestClient

from coglink.center.__main__ import main as cli_main
from coglink.common.config import CenterConfig

SESSION_PATH = "/api/v1/admin/session"
ME_PATH = "/api/v1/admin/me"
TOKENS_PATH = "/api/v1/admin/tokens"
SESSION_COOKIE = "coglink_admin_session"
CSRF_HEADER = "X-CSRF-Token"
ADMIN_USERNAME = "root"
ADMIN_PASSWORD = "correct-horse-battery-staple"


def _config_file(tmp_path: Path, config: CenterConfig) -> Path:
    path = tmp_path / "center.yaml"
    path.write_text(
        yaml.safe_dump(config.model_dump(mode="json"), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path


def _login(
    client: TestClient,
    *,
    username: str = ADMIN_USERNAME,
    password: str = ADMIN_PASSWORD,
) -> object:
    return client.post(SESSION_PATH, json={"username": username, "password": password})


def _csrf(client: TestClient) -> str:
    response = _login(client)
    assert response.status_code == 200, response.text
    token = response.json()["csrf_token"]
    assert isinstance(token, str) and token
    return token


def _count(admin_db: Path, sql: str, params: tuple[object, ...] = ()) -> int:
    conn = sqlite3.connect(admin_db, isolation_level=None)
    try:
        return int(conn.execute(sql, params).fetchone()[0])
    finally:
        conn.close()


def _rows(admin_db: Path, sql: str, params: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(admin_db, isolation_level=None)
    try:
        return [tuple(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


# ---------------------------------------------------------------- 登录 / 会话


def test_login_sets_secure_http_only_lax_cookie(https_center: TestClient) -> None:
    """S1：登录成功下发 HttpOnly + Secure + SameSite=Lax 的会话 cookie。"""
    response = _login(https_center)

    assert response.status_code == 200, response.text
    set_cookie = response.headers["set-cookie"]
    lowered = set_cookie.lower()
    assert "httponly" in lowered
    assert "secure" in lowered
    assert "samesite=lax" in lowered

    session_id = https_center.cookies.get(SESSION_COOKIE)
    assert isinstance(session_id, str) and session_id
    # 256 位随机：43 个 base64url 字符，不是 26 位 ULID。
    assert len(session_id) >= 43
    assert len(session_id) != 26

    body = response.json()
    assert body["user"]["username"] == ADMIN_USERNAME
    assert body["user"]["role"] == "admin"
    assert isinstance(body["csrf_token"], str) and body["csrf_token"]


def test_me_returns_current_user_and_csrf_state(https_center: TestClient) -> None:
    _csrf(https_center)

    response = https_center.get(ME_PATH)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["username"] == ADMIN_USERNAME
    assert body["role"] == "admin"
    assert body["csrf_required"] is True


def test_login_success_is_audited(https_center: TestClient, admin_headers: dict[str, str]) -> None:
    response = _login(https_center)
    assert response.status_code == 200, response.text
    user_id = response.json()["user"]["user_id"]

    audit = https_center.get(
        "/api/v1/admin/audit",
        headers=admin_headers,
        params={"action": "auth.login.succeeded"},
    )
    assert audit.status_code == 200, audit.text
    entries = audit.json()["audits"]
    assert len(entries) == 1, entries
    entry = entries[0]
    assert entry["actor_type"] == "user"
    assert entry["actor_id"] == user_id
    assert entry["result"] == "ok"
    assert entry["source_ip"]
    assert entry["detail"]["role"] == "admin"
    assert "testclient" in entry["detail"]["user_agent"].lower()


def test_login_origin_and_referer_must_be_same_origin(https_center: TestClient) -> None:
    same_origin = https_center.post(
        SESSION_PATH,
        headers={"Origin": "https://coglink.test"},
        json={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD},
    )
    assert same_origin.status_code == 200, same_origin.text

    cross_origin = https_center.post(
        SESSION_PATH,
        headers={"Origin": "https://evil.example"},
        json={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD},
    )
    assert cross_origin.status_code == 403, cross_origin.text
    assert cross_origin.json()["error"]["code"] == "E_AUTH_FORBIDDEN"

    cross_referer = https_center.post(
        SESSION_PATH,
        headers={"Referer": "https://evil.example/login"},
        json={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD},
    )
    assert cross_referer.status_code == 403, cross_referer.text

    same_referer = https_center.post(
        SESSION_PATH,
        headers={"Referer": "https://coglink.test/admin/login"},
        json={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD},
    )
    assert same_referer.status_code == 200, same_referer.text


def test_login_rotation_issues_new_session_and_invalidates_old(
    https_center: TestClient, admin_db: Path
) -> None:
    """S1：登录成功必须换新；旧会话立即失效。"""
    first = _login(https_center)
    assert first.status_code == 200
    old_id = https_center.cookies.get(SESSION_COOKIE)
    assert isinstance(old_id, str)

    second = _login(https_center)
    assert second.status_code == 200
    new_id = https_center.cookies.get(SESSION_COOKIE)
    assert isinstance(new_id, str)
    assert new_id != old_id

    # 旧会话行已被删除，拿旧 cookie 访问 /me 立即 401。
    assert (
        _count(
            admin_db,
            "SELECT COUNT(*) FROM admin_session WHERE session_hash = ?",
            (hashlib.sha256(old_id.encode()).hexdigest(),),
        )
        == 0
    )
    https_center.cookies.set(SESSION_COOKIE, old_id, domain="coglink.test", path="/")
    old_response = https_center.get(ME_PATH)
    assert old_response.status_code == 401

    # 库里存的是哈希，不是 cookie 明文。
    stored = _rows(admin_db, "SELECT session_hash, csrf_hash FROM admin_session")[0]
    assert stored[0] == hashlib.sha256(new_id.encode()).hexdigest()
    assert stored[0] != new_id


def test_logout_requires_csrf_and_invalidates_session(
    https_center: TestClient, admin_db: Path
) -> None:
    csrf = _csrf(https_center)

    missing = https_center.delete(SESSION_PATH)
    assert missing.status_code == 403
    assert missing.json()["error"]["code"] == "E_AUTH_FORBIDDEN"

    wrong = https_center.delete(SESSION_PATH, headers={CSRF_HEADER: "wrong"})
    assert wrong.status_code == 403

    ok = https_center.delete(SESSION_PATH, headers={CSRF_HEADER: csrf})
    assert ok.status_code == 200
    assert https_center.get(ME_PATH).status_code == 401
    assert _count(admin_db, "SELECT COUNT(*) FROM admin_session") == 0


# --------------------------------------------------------------------- CSRF


def test_csrf_missing_header_rejects_cookie_write(https_center: TestClient) -> None:
    _csrf(https_center)
    response = https_center.post(TOKENS_PATH, json={"name": "agent", "role": "viewer"})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "E_AUTH_FORBIDDEN"


def test_csrf_wrong_header_rejects_cookie_write(https_center: TestClient) -> None:
    _csrf(https_center)
    response = https_center.post(
        TOKENS_PATH,
        headers={CSRF_HEADER: "not-the-csrf-token"},
        json={"name": "agent", "role": "viewer"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "E_AUTH_FORBIDDEN"


def test_csrf_wrong_form_token_rejects_cookie_write(https_center: TestClient) -> None:
    """cookie 会话 + urlencoded 表单里的错误 `csrf_token` 必须 403。

    页面没有自定义请求头的能力，只能把同一个 token 放进隐藏字段。这条用例固定
    「读表单字段并做常量时间比对」的行为：错值被拒，正确值能穿过中间件（随后由
    端点按 JSON 体规则报 400——那是业务校验，不是 CSRF）。
    """
    csrf = _csrf(https_center)
    wrong = https_center.post(
        TOKENS_PATH,
        data={"name": "agent", "role": "viewer", "csrf_token": "not-the-csrf-token"},
    )
    assert wrong.status_code == 403, wrong.text
    assert wrong.json()["error"]["code"] == "E_AUTH_FORBIDDEN"

    passed = https_center.post(
        TOKENS_PATH,
        data={"name": "agent", "role": "viewer", "csrf_token": csrf},
    )
    assert passed.status_code == 400, passed.text
    assert passed.json()["error"]["code"] == "E_INVALID_PARAMS"


def test_csrf_header_without_cookie_is_unauthenticated(https_center: TestClient) -> None:
    """只带 header 不带 cookie：没有身份，必须拒绝（而不是因为 header 存在就放行）。"""
    response = https_center.post(
        TOKENS_PATH,
        headers={CSRF_HEADER: "anything"},
        json={"name": "agent", "role": "viewer"},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "E_AUTH_UNAUTHORIZED"


def test_bearer_write_is_exempt_from_csrf(
    https_center: TestClient, admin_headers: dict[str, str]
) -> None:
    response = https_center.post(
        TOKENS_PATH,
        headers=admin_headers,
        json={"name": "agent", "role": "viewer"},
    )
    assert response.status_code == 200, response.text


def test_cookie_write_with_valid_csrf_succeeds(https_center: TestClient) -> None:
    csrf = _csrf(https_center)
    response = https_center.post(
        TOKENS_PATH,
        headers={CSRF_HEADER: csrf},
        json={"name": "agent", "role": "viewer"},
    )
    assert response.status_code == 200, response.text


def test_token_routes_403_go_through_gate_and_write_audit(
    center: TestClient,
    operator_headers: dict[str, str],
    viewer_headers: dict[str, str],
    admin_db: Path,
) -> None:
    """M-6：token 三条路由的非 admin 403 必须经 AdminGate 落审计（注 10）。"""
    attempts = (
        ("GET", TOKENS_PATH, None),
        ("POST", TOKENS_PATH, {"name": "nope", "role": "viewer"}),
        ("DELETE", f"{TOKENS_PATH}/tok-missing", None),
    )
    for headers in (operator_headers, viewer_headers):
        for method, path, body in attempts:
            response = center.request(method, path, headers=headers, json=body)
            assert response.status_code == 403, (method, path, response.text)
            assert response.json()["error"]["code"] == "E_AUTH_FORBIDDEN"

    rows = _rows(
        admin_db,
        "SELECT action, result FROM admin_audit"
        " WHERE error_code = 'E_AUTH_FORBIDDEN'"
        " AND action IN ('admin.token.list', 'admin.token.create', 'admin.token.revoke')",
    )
    assert len(rows) == 6, rows
    assert {action for action, _ in rows} == {
        "admin.token.list",
        "admin.token.create",
        "admin.token.revoke",
    }
    assert all(result == "error" for _, result in rows)


# --------------------------------------------------------------------- token


def test_token_plaintext_returned_once_and_only_prefix_listed(
    https_center: TestClient, admin_db: Path, admin_headers: dict[str, str]
) -> None:
    """S4：签发响应含明文；库里只有加盐哈希 + prefix；列表只回 prefix。"""
    created = https_center.post(
        TOKENS_PATH, headers=admin_headers, json={"name": "agent-a", "role": "viewer"}
    )
    assert created.status_code == 200, created.text
    body = created.json()
    token = body["token"]
    assert isinstance(token, str) and len(token) >= 43
    assert body["prefix"] == token[:8]

    rows = _rows(
        admin_db,
        "SELECT token_hash, prefix, expires_at FROM admin_token WHERE token_id = ?",
        (body["token_id"],),
    )
    stored_hash, prefix, expires_at = rows[0]
    assert stored_hash.startswith("$argon2")
    assert token not in str(stored_hash)
    assert prefix == token[:8]
    assert expires_at is not None

    listed = https_center.get(TOKENS_PATH, headers=admin_headers)
    assert listed.status_code == 200, listed.text
    payload = listed.json()
    items = payload["tokens"]
    item = next(entry for entry in items if entry["token_id"] == body["token_id"])
    assert item["prefix"] == token[:8]
    assert "token" not in item
    assert "token_hash" not in item
    assert token not in listed.text
    assert str(stored_hash) not in listed.text


def test_sec_003_revoked_token_is_immediately_401(
    https_center: TestClient, admin_headers: dict[str, str]
) -> None:
    created = https_center.post(
        TOKENS_PATH, headers=admin_headers, json={"name": "short-lived", "role": "admin"}
    )
    assert created.status_code == 200
    token = created.json()["token"]
    token_id = created.json()["token_id"]
    headers = {"Authorization": f"Bearer {token}"}

    assert https_center.get(TOKENS_PATH, headers=headers).status_code == 200

    revoked = https_center.delete(f"{TOKENS_PATH}/{token_id}", headers=admin_headers)
    assert revoked.status_code == 200, revoked.text

    response = https_center.get(TOKENS_PATH, headers=headers)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "E_AUTH_UNAUTHORIZED"


def test_expired_token_is_401(
    https_center: TestClient, admin_db: Path, admin_headers: dict[str, str]
) -> None:
    created = https_center.post(
        TOKENS_PATH, headers=admin_headers, json={"name": "expired", "role": "viewer"}
    )
    token_id = created.json()["token_id"]
    token = created.json()["token"]
    conn = sqlite3.connect(admin_db, isolation_level=None)
    try:
        conn.execute(
            "UPDATE admin_token SET expires_at = '2000-01-01T00:00:00.000Z' WHERE token_id = ?",
            (token_id,),
        )
    finally:
        conn.close()

    response = https_center.get(TOKENS_PATH, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401


def test_cannot_revoke_last_enabled_admin_token(
    https_center: TestClient, admin_headers: dict[str, str]
) -> None:
    listed = https_center.get(TOKENS_PATH, headers=admin_headers)
    assert listed.status_code == 200, listed.text
    admin_tokens = [item for item in listed.json()["tokens"] if item["role"] == "admin"]
    assert len(admin_tokens) == 1

    response = https_center.delete(
        f"{TOKENS_PATH}/{admin_tokens[0]['token_id']}", headers=admin_headers
    )
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "E_CONFLICT"
    assert "create-admin-token" in error["hint"]


# ---------------------------------------------------------- 登录失败与锁定


def test_login_failure_is_uniform_and_audited(https_center: TestClient, admin_db: Path) -> None:
    """S3：用户不存在与密码错返回同一 code / 文案；失败写审计。"""
    unknown = _login(https_center, username="nobody", password="whatever")
    wrong = _login(https_center, username=ADMIN_USERNAME, password="wrong")

    for response in (unknown, wrong):
        assert response.status_code == 401
        error = response.json()["error"]
        assert error["code"] == "E_AUTH_UNAUTHORIZED"
        assert error["retryable"] is False

    assert unknown.json()["error"]["message"] == wrong.json()["error"]["message"]
    assert unknown.json()["error"]["hint"] == wrong.json()["error"]["hint"]
    assert (
        _count(admin_db, "SELECT COUNT(*) FROM admin_audit WHERE action = 'auth.login.failed'") == 2
    )


def test_sec_010_five_failures_lock_user_and_cli_unlocks(
    https_center: TestClient,
    admin_db: Path,
    tmp_path: Path,
    center_config_model: CenterConfig,
) -> None:
    """SEC-010：5 次失败后锁定 300 秒，审计留痕；`admin unlock <user>` 解锁。"""
    for _ in range(5):
        response = _login(https_center, password="wrong")
        assert response.status_code == 401

    locked = _login(https_center, password="wrong")
    assert locked.status_code == 429
    assert locked.json()["error"]["code"] == "E_RATE_LIMITED"

    # 锁定期间即使密码正确也不放行。
    still_locked = _login(https_center)
    assert still_locked.status_code == 429

    assert (
        _count(admin_db, "SELECT COUNT(*) FROM admin_audit WHERE action = 'auth.login.failed'") >= 6
    )

    config_path = _config_file(tmp_path, center_config_model)
    assert cli_main(["admin", "unlock", ADMIN_USERNAME, "--config", str(config_path)]) == 0
    assert _count(admin_db, "SELECT COUNT(*) FROM admin_login_lock") == 0

    after = _login(https_center)
    assert after.status_code == 200, after.text


def test_admin_passwd_changes_hash_and_audits_login(
    https_center: TestClient,
    admin_db: Path,
    tmp_path: Path,
    center_config_model: CenterConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = _login(https_center)
    assert old.status_code == 200, old.text

    config_path = _config_file(tmp_path, center_config_model)
    new_password = "new-correct-horse-battery-staple"
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{new_password}\n"))
    assert (
        cli_main(
            [
                "admin",
                "passwd",
                "--username",
                ADMIN_USERNAME,
                "--config",
                str(config_path),
            ]
        )
        == 0
    )

    rejected = _login(https_center, password=ADMIN_PASSWORD)
    assert rejected.status_code == 401, rejected.text
    accepted = _login(https_center, password=new_password)
    assert accepted.status_code == 200, accepted.text
    changed = _count(
        admin_db, "SELECT COUNT(*) FROM admin_audit WHERE action = 'admin.user.passwd'"
    )
    assert changed == 1
