"""写接口的 `Idempotency-Key` 重放（`04` §7.5、`06`）。

同一把键 + 同一请求体 → 返回首次结果，不重复处理；同键不同请求体由
`IdempotencyStore.lookup` 抛 `E_IDEMPOTENCY_CONFLICT`。这里只做 HTTP 层的
「读头 → 查询 → 回包」与「回包前保存」，业务事务由调用方负责。
"""

from __future__ import annotations

from collections.abc import Mapping

from fastapi import Request
from fastapi.responses import JSONResponse

from coglink.center.admin.audit import (
    IDEMPOTENCY_HEADER,
    IdempotencyStore,
    request_fingerprint,
)
from coglink.center.http import json_response

__all__ = ["IDEMPOTENCY_HEADER", "remember_response", "replay_response"]


async def replay_response(
    request: Request,
    store: IdempotencyStore,
    *,
    scope: str,
    body: object,
    request_id: str,
) -> JSONResponse | None:
    """命中缓存则直接返回首次结果；未命中或没带键返回 `None`。"""
    key = request.headers.get(IDEMPOTENCY_HEADER)
    if not key:
        return None
    cached = await store.lookup(key, scope=scope, request_hash=request_fingerprint(body))
    if cached is None:
        return None
    return json_response(cached.body, status_code=cached.status_code, request_id=request_id)


async def remember_response(
    request: Request,
    store: IdempotencyStore,
    *,
    scope: str,
    body: object,
    status_code: int,
    payload: Mapping[str, object],
) -> None:
    """保存本次结果，供同一个键重放。没带键时什么也不做。"""
    key = request.headers.get(IDEMPOTENCY_HEADER)
    if not key:
        return
    await store.save(
        key,
        scope=scope,
        request_hash=request_fingerprint(body),
        status_code=status_code,
        body=dict(payload),
    )
