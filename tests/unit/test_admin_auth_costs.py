"""A18：Bearer 匹配短路，且 last_used_at 写入按 60 秒节流。"""

from __future__ import annotations

from typing import Any

import pytest

from coglink.center.admin.auth import AdminAuthenticator
from coglink.center.admin.sessions import SessionSigner


class _Writer:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.updated: list[tuple[object, ...]] = []

    async def fetch_all(self, sql: str, params: tuple[object, ...] = ()) -> list[dict[str, Any]]:
        return self.rows

    async def execute(self, sql: str, params: tuple[object, ...] = ()) -> None:
        self.updated.append(params)


async def test_bearer_match_breaks_on_first_success(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        {
            "token_id": "tok-1",
            "role": "admin",
            "token_hash": "hash-1",
            "revoked_at": None,
            "expires_at": None,
        },
        {
            "token_id": "tok-2",
            "role": "admin",
            "token_hash": "hash-2",
            "revoked_at": None,
            "expires_at": None,
        },
    ]
    writer = _Writer(rows)
    calls: list[str] = []

    def accept(stored_hash: str, candidate: object) -> bool:
        calls.append(stored_hash)
        return True

    monkeypatch.setattr("coglink.center.admin.auth.verify_secret", accept)
    authenticator = AdminAuthenticator(writer, signer=SessionSigner(b"test-secret"))
    principal = await authenticator.require_admin("Bearer short-prefix-token")

    assert principal.token_id == "tok-1"
    assert calls == ["hash-1"]


async def test_last_used_at_is_written_at_most_once_per_minute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        {
            "token_id": "tok-throttle",
            "role": "admin",
            "token_hash": "hash",
            "revoked_at": None,
            "expires_at": None,
        }
    ]
    writer = _Writer(rows)
    now = [100.0]
    monkeypatch.setattr("coglink.center.admin.auth.verify_secret", lambda *_: True)
    monkeypatch.setattr("coglink.center.admin.auth.time.monotonic", lambda: now[0])
    authenticator = AdminAuthenticator(writer, signer=SessionSigner(b"test-secret"))

    await authenticator.require_admin("Bearer same-token")
    now[0] = 101.0
    await authenticator.require_admin("Bearer same-token")
    now[0] = 161.0
    await authenticator.require_admin("Bearer same-token")

    assert len(writer.updated) == 2
