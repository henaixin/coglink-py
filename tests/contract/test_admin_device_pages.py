"""P4-02b：设备管理页（`specs/R4-P4.md` §1 P4-02b、`07` P4 完成定义）。

页面判据：

- 清单按 `last_seen_at` 升降序、`state` 过滤、显示 `days_since_seen`；
- 重置有二次确认页，确认后才调 API；
- 清理两步：先 `dry_run` 看清单，再确认执行；
- 配额水位提示；
- reset / purge 仅 admin 可见，直接访问对 operator 403；
- 页面不出现 `device_secret`（TOK-018 的页面分句）。
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from pathlib import Path

from starlette.testclient import TestClient

from coglink.common.credentials import Secret, hash_secret
from coglink.common.ids import new_ulid
from coglink.common.time import utc_now_rfc3339

DEVICES_PAGE = "/admin/devices"
RESET_PAGE = "/admin/devices/{device_id}/reset"
PURGE_PAGE = "/admin/devices/purge"
SESSION_PATH = "/api/v1/admin/session"

ADMIN_USERNAME = "root"
ADMIN_PASSWORD = "correct-horse-battery-staple"
OPERATOR_USERNAME = "operator-device"
OPERATOR_PASSWORD = "operator-device-password"

DEVICE_SECRET = "device-secret-71ab54cd"

_CONFIRM_TOKEN_RE = re.compile(r'name="confirm_token" value="([^"]+)"')


def _confirm_token(html: str) -> str:
    """从预览页的确认表单里取出一次性令牌（浏览器提交时读的也是它）。"""
    match = _CONFIRM_TOKEN_RE.search(html)
    assert match is not None, html
    return match.group(1)


def _seed_user(admin_db: Path, *, username: str, role: str, password: str) -> None:
    conn = sqlite3.connect(admin_db, isolation_level=None)
    try:
        conn.execute(
            "INSERT INTO admin_user (user_id, username, password_hash, role, enabled, created_at)"
            " VALUES (?, ?, ?, ?, 1, ?)",
            (new_ulid(), username, hash_secret(Secret(password)), role, utc_now_rfc3339()),
        )
    finally:
        conn.close()


def _login(client: TestClient, *, username: str, password: str) -> str:
    response = client.post(SESSION_PATH, json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    token = response.json()["csrf_token"]
    assert isinstance(token, str) and token
    return token


def test_devices_page_sorts_filters_and_hides_secret(
    https_center: TestClient,
    seed_devices: Callable[..., list[object]],
) -> None:
    old = seed_devices(count=1, last_seen_days_ago=100, created_days_ago=300)[0]
    never = seed_devices(count=1, last_seen_days_ago=None, created_days_ago=50)[0]
    recent = seed_devices(count=1, last_seen_days_ago=2, created_days_ago=300)[0]
    disabled = seed_devices(count=1, last_seen_days_ago=1, created_days_ago=2, enabled=0)[0]

    _login(https_center, username=ADMIN_USERNAME, password=ADMIN_PASSWORD)

    page = https_center.get(f"{DEVICES_PAGE}?sort=last_seen_at&order=asc")
    assert page.status_code == 200, page.text
    positions = [page.text.index(device.device_id) for device in (old, never, recent)]
    assert positions == sorted(positions), positions[:3]
    assert "100 天" in page.text
    assert "从未连接" in page.text
    assert DEVICE_SECRET not in page.text

    filtered = https_center.get(f"{DEVICES_PAGE}?state=disabled")
    assert filtered.status_code == 200, filtered.text
    assert disabled.device_id in filtered.text
    assert old.device_id not in filtered.text


def test_devices_page_shows_quota_warning(
    https_quota_center: TestClient, seed_devices: Callable[..., list[object]]
) -> None:
    seed_devices(count=2, last_seen_days_ago=1, created_days_ago=1)
    _login(https_quota_center, username=ADMIN_USERNAME, password=ADMIN_PASSWORD)

    page = https_quota_center.get(DEVICES_PAGE)
    assert page.status_code == 200, page.text
    assert "设备配额：3 / 2" in page.text
    assert "已达水位" in page.text


def test_reset_has_confirmation_step_and_executes(
    https_center: TestClient,
    admin_db: Path,
    forward_db: Path,
    seed_devices: Callable[..., list[object]],
    query_db: Callable[..., list[tuple[object, ...]]],
) -> None:
    device = seed_devices(count=1, last_seen_days_ago=10, created_days_ago=20)[0]
    csrf = _login(https_center, username=ADMIN_USERNAME, password=ADMIN_PASSWORD)

    confirm = https_center.get(RESET_PAGE.format(device_id=device.device_id))
    assert confirm.status_code == 200, confirm.text
    assert "确认重置身份" in confirm.text
    assert "E_DEVICE_RESET" in confirm.text
    assert "reason" in confirm.text

    before = query_db(
        forward_db,
        "SELECT reenroll_required_at FROM principal WHERE entity_id = ?",
        (device.device_id,),
    )[0][0]
    assert before is None

    done = https_center.post(
        RESET_PAGE.format(device_id=device.device_id),
        data={"reason": "转手", "csrf_token": csrf},
    )
    assert done.status_code == 200, done.text
    assert device.device_code in done.text

    after = query_db(
        forward_db,
        "SELECT reenroll_required_at, enabled FROM principal WHERE entity_id = ?",
        (device.device_id,),
    )[0]
    assert after[0] is not None
    assert after[1] == 0


def test_purge_is_two_step_and_requires_confirmation(
    https_center: TestClient,
    forward_db: Path,
    seed_devices: Callable[..., list[object]],
    query_db: Callable[..., list[tuple[object, ...]]],
) -> None:
    stale = seed_devices(count=1, last_seen_days_ago=100, created_days_ago=200)[0]
    csrf = _login(https_center, username=ADMIN_USERNAME, password=ADMIN_PASSWORD)

    form = https_center.get(PURGE_PAGE)
    assert form.status_code == 200, form.text
    assert "第一步" in form.text
    assert "预览清理清单" in form.text

    preview = https_center.post(
        PURGE_PAGE,
        data={
            "older_than_days": "90",
            "state": "active",
            "reason": "季度清理",
            "step": "preview",
            "csrf_token": csrf,
        },
    )
    assert preview.status_code == 200, preview.text
    assert stale.device_code in preview.text
    assert "第二步：确认执行" in preview.text
    assert "确认执行清理" in preview.text
    still_there = query_db(
        forward_db,
        "SELECT purged_at FROM principal WHERE entity_id = ?",
        (stale.device_id,),
    )[0][0]
    assert still_there is None, "预览步骤不得改库"

    applied = https_center.post(
        PURGE_PAGE,
        data={
            "older_than_days": "90",
            "state": "active",
            "reason": "季度清理",
            "step": "apply",
            "confirm_token": _confirm_token(preview.text),
            "csrf_token": csrf,
        },
    )
    assert applied.status_code == 200, applied.text
    assert "已清理" in applied.text
    purged_at = query_db(
        forward_db,
        "SELECT purged_at FROM principal WHERE entity_id = ?",
        (stale.device_id,),
    )[0][0]
    assert purged_at is not None


def test_purge_direct_apply_without_preview_is_rejected(
    https_center: TestClient,
    forward_db: Path,
    seed_devices: Callable[..., list[object]],
    query_db: Callable[..., list[tuple[object, ...]]],
) -> None:
    """跳过第一步直接 `step=apply`：没有一次性令牌，必须拒绝且不改库。"""
    stale = seed_devices(count=1, last_seen_days_ago=100, created_days_ago=200)[0]
    csrf = _login(https_center, username=ADMIN_USERNAME, password=ADMIN_PASSWORD)

    denied = https_center.post(
        PURGE_PAGE,
        data={
            "older_than_days": "90",
            "state": "active",
            "reason": "跳过预览",
            "step": "apply",
            "csrf_token": csrf,
        },
    )
    assert denied.status_code == 400, denied.text
    assert "E_INVALID_PARAMS" in denied.text

    purged_at = query_db(
        forward_db,
        "SELECT purged_at FROM principal WHERE entity_id = ?",
        (stale.device_id,),
    )[0][0]
    assert purged_at is None, "没有预览令牌的 apply 不得改库"


def test_purge_replayed_confirm_token_is_rejected(
    https_center: TestClient,
    forward_db: Path,
    seed_devices: Callable[..., list[object]],
    query_db: Callable[..., list[tuple[object, ...]]],
) -> None:
    """一次性令牌用过即废：重放同一令牌必须 403，不重复执行清理。"""
    stale = seed_devices(count=1, last_seen_days_ago=100, created_days_ago=200)[0]
    csrf = _login(https_center, username=ADMIN_USERNAME, password=ADMIN_PASSWORD)

    preview = https_center.post(
        PURGE_PAGE,
        data={
            "older_than_days": "90",
            "state": "active",
            "reason": "重放测试",
            "step": "preview",
            "csrf_token": csrf,
        },
    )
    assert preview.status_code == 200, preview.text
    token = _confirm_token(preview.text)

    first = https_center.post(
        PURGE_PAGE,
        data={
            "older_than_days": "90",
            "state": "active",
            "reason": "重放测试",
            "step": "apply",
            "confirm_token": token,
            "csrf_token": csrf,
        },
    )
    assert first.status_code == 200, first.text
    assert (
        query_db(
            forward_db,
            "SELECT purged_at FROM principal WHERE entity_id = ?",
            (stale.device_id,),
        )[0][0]
        is not None
    )

    replay = https_center.post(
        PURGE_PAGE,
        data={
            "older_than_days": "90",
            "state": "active",
            "reason": "重放测试",
            "step": "apply",
            "confirm_token": token,
            "csrf_token": csrf,
        },
    )
    assert replay.status_code == 403, replay.text
    assert "E_AUTH_FORBIDDEN" in replay.text


def test_operator_sees_no_device_actions_and_is_forbidden(
    https_center: TestClient,
    admin_db: Path,
    seed_devices: Callable[..., list[object]],
) -> None:
    device = seed_devices(count=1, last_seen_days_ago=10, created_days_ago=20)[0]
    _seed_user(
        admin_db,
        username=OPERATOR_USERNAME,
        role="operator",
        password=OPERATOR_PASSWORD,
    )
    csrf = _login(https_center, username=OPERATOR_USERNAME, password=OPERATOR_PASSWORD)

    page = https_center.get(DEVICES_PAGE)
    assert page.status_code == 200, page.text
    assert "重置身份" not in page.text
    assert "清理设备" not in page.text

    reset = https_center.get(RESET_PAGE.format(device_id=device.device_id))
    assert reset.status_code == 403, reset.text
    assert "E_AUTH_FORBIDDEN" in reset.text

    purge = https_center.get(PURGE_PAGE)
    assert purge.status_code == 403, purge.text
    assert "E_AUTH_FORBIDDEN" in purge.text

    denied = https_center.post(
        RESET_PAGE.format(device_id=device.device_id),
        data={"reason": "越权", "csrf_token": csrf},
    )
    assert denied.status_code == 403, denied.text
    assert "E_AUTH_FORBIDDEN" in denied.text
