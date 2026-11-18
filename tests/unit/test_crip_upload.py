"""W-3: `op=upload` 参数层、分片续传与合并顺序（P11-010/011/012/013/030/045）。

另含 R2 两次调用：T1 做 ①②、T2 只做 ③④（P11-014/037/044）。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable

import httpx
import pytest

from coglink.actions import crip_upload
from coglink.common.ids import new_conn_id, new_request_id, new_task_id
from coglink.protocol.errors import ErrorCode
from coglink.protocol.ws import TaskMessage, TaskOutcome

BASE_URL = "https://crip.example"
UPLOAD_PATH = "/am/algorithm/chunk/upload"
MERGE_PATH = "/am/algorithm/chunk/merge"
SAVE_PATH = "/am/algorithm/package/save"


def _raw(**overrides: object) -> dict[str, object]:
    raw: dict[str, object] = {
        "base_url": BASE_URL,
        "username": "operator",
        "password": "secret",
        "local_path": "/tmp/package.zip",
        "upload_path": UPLOAD_PATH,
        "merge_path": MERGE_PATH,
        "save_path": SAVE_PATH,
        "target": "edge",
    }
    raw.update(overrides)
    return raw


class FakeFile:
    """按需产出零字节的稀疏文件替身，避免测试真的分配 300 MiB。"""

    def __init__(self, size: int) -> None:
        self._size = size
        self._pos = 0
        self.closed = False

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 2:
            self._pos = self._size + offset
        elif whence == 1:
            self._pos += offset
        else:
            self._pos = offset
        return self._pos

    def tell(self) -> int:
        return self._pos

    def read(self, size: int = -1) -> bytes:
        remaining = self._size - self._pos
        count = remaining if size < 0 else min(size, remaining)
        count = max(count, 0)
        self._pos += count
        return b"\x00" * count

    def close(self) -> None:
        self.closed = True


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_source_xor() -> None:
    # 两个来源都给
    with pytest.raises(crip_upload.UploadParamError):
        crip_upload.parse_upload_params(_raw(source_url="https://example.com/pkg.zip"))

    # 两个来源都不给
    raw = _raw()
    raw.pop("local_path")
    with pytest.raises(crip_upload.UploadParamError):
        crip_upload.parse_upload_params(raw)


def test_rejects_inline_chunks() -> None:
    # 禁止 client 切片：字段名精确等于 chunk
    with pytest.raises(crip_upload.UploadParamError):
        crip_upload.parse_upload_params(_raw(chunk=b"PK\x03\x04"))

    # chunk_size_mb 只是尺寸参数，不受影响
    parsed = crip_upload.parse_upload_params(_raw(chunk_size_mb=8))
    assert parsed.chunk_size_mb == 8


def test_package_size_limit() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={})

    async def scenario() -> None:
        async with _client(handler):
            with pytest.raises(crip_upload.UploadParamError):
                crip_upload.parse_upload_params(_raw(size_bytes=crip_upload.MAX_PACKAGE_BYTES + 1))
            assert seen == []

    asyncio.run(scenario())


def test_upload_requires_target() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={})

    raw = _raw()
    raw.pop("target")

    async def scenario() -> None:
        async with _client(handler):
            with pytest.raises(crip_upload.UploadParamError):
                crip_upload.parse_upload_params(raw)
            assert seen == []

    asyncio.run(scenario())


def test_chunking_and_resume() -> None:
    size = 300 * 1024 * 1024
    chunk_posts: list[int] = []
    merge_posts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"uploaded": list(range(1, 53))})
        if request.url.path == MERGE_PATH:
            merge_posts.append(1)
            return httpx.Response(
                200,
                json={"chunks": 60, "bytes": size, "merge_status": "ok"},
            )
        chunk_posts.append(1)
        return httpx.Response(200, json={"ok": True})

    async def scenario() -> dict[str, object]:
        async with _client(handler) as client:
            return await crip_upload.upload_package(
                client,
                crip_upload.parse_upload_params(_raw()),
                "token",
                open_file=lambda _: FakeFile(size),
            )

    result = asyncio.run(scenario())

    assert len(chunk_posts) == 8
    assert merge_posts == [1]
    assert result["skipped"] == 52
    assert result["chunks"] == 60


def test_merge_then_save_order() -> None:
    size = 12 * 1024 * 1024
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(200, json={"uploaded": []})
        if request.url.path == MERGE_PATH:
            return httpx.Response(
                200,
                json={"chunks": 3, "bytes": size, "merge_status": "ok"},
            )
        return httpx.Response(200, json={"ok": True})

    async def scenario() -> None:
        async with _client(handler) as client:
            await crip_upload.upload_package(
                client,
                crip_upload.parse_upload_params(_raw()),
                "token",
                open_file=lambda _: FakeFile(size),
            )

    asyncio.run(scenario())

    chunk_positions = [
        index
        for index, (method, path) in enumerate(seen)
        if method == "POST" and path == UPLOAD_PATH
    ]
    merge_positions = [index for index, (_method, path) in enumerate(seen) if path == MERGE_PATH]

    assert len(chunk_positions) == 3
    assert merge_positions == [len(chunk_positions) + 1]
    assert max(chunk_positions) < merge_positions[0]
    # save 属下一批（T2），本批不得出现。
    assert all(path != SAVE_PATH for _method, path in seen)


# --- R2 两次调用（P11-037 / P11-044 / P11-014） ---------------------------

INSTALLED_PATH = "/am/algorithm/package/installed"
SUMMARY_FIELDS = {
    "bytes",
    "chunks",
    "skipped",
    "md5",
    "merge_status",
    "before",
    "after",
    "before_source",
    "verified",
    "confirmation",
    "unverified_fields",
    "risk_level",
}


class _Sink:
    async def report(self, *args: object) -> None:
        return None


def _task(params: dict[str, object]) -> TaskMessage:
    return TaskMessage(
        request_id=new_request_id(),
        task_id=new_task_id(),
        conn_id=new_conn_id(),
        action="crip_call",
        params=params,
        heartbeat_interval_ms=0,
        deadline_ms=1_800_000,
        stale_ttl_ms=60_000,
    )


def _harness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object, *, size: int = 4096
) -> tuple[dict[str, object], list[tuple[str, str]]]:
    package = tmp_path / "package.zip"  # type: ignore[operator]
    package.write_bytes(b"PK\x03\x04" + b"\x00" * (size - 4))
    requests: list[tuple[str, str]] = []
    state = {"saved": False}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        requests.append((request.method, path))
        if request.method == "GET" and path == UPLOAD_PATH:
            return httpx.Response(200, json={"uploaded": []})
        if request.method == "GET" and path == INSTALLED_PATH:
            version = "v3.0" if state["saved"] else "v2.2"
            return httpx.Response(200, json={"data": [{"name": "vehicle", "version": version}]})
        if path == MERGE_PATH:
            return httpx.Response(
                200,
                json={
                    "name": "vehicle",
                    "version": "v3.0",
                    "arch": "x86_64",
                    "publish_uuid": "pub-1",
                    "bytes": size,
                    "chunks": 1,
                    "md5": "abc123",
                    "merge_status": "ok",
                },
            )
        if path == SAVE_PATH:
            state["saved"] = True
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(
        crip_upload,
        "build_client",
        lambda _ms: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    async def _fake_login(*args: object, **kwargs: object) -> dict[str, object]:
        return {"user_token": "tok"}

    monkeypatch.setattr(crip_upload, "login", _fake_login)
    return _raw(local_path=str(package)), requests


def _run_two_calls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> tuple[dict[str, object], dict[str, object], list[tuple[str, str]], list[tuple[str, str]]]:
    raw, requests = _harness(monkeypatch, tmp_path)

    t1 = asyncio.run(crip_upload.upload_action(_task(raw), _Sink()))
    assert t1.outcome is TaskOutcome.SUCCEEDED
    data1 = t1.data or {}
    requests_after_t1 = list(requests)

    token = data1["confirm_token"]
    plan = data1["plan"]
    raw2 = dict(raw)
    raw2["confirm_token"] = token
    raw2["merge_result"] = plan["merge_result"]  # type: ignore[index]

    t2 = asyncio.run(crip_upload.upload_action(_task(raw2), _Sink()))
    assert t2.outcome is TaskOutcome.SUCCEEDED
    return data1, t2.data or {}, requests, requests_after_t1


def test_upload_two_calls(monkeypatch: pytest.MonkeyPatch, tmp_path: object) -> None:
    data1, data2, requests, requests_after_t1 = _run_two_calls(monkeypatch, tmp_path)

    plan = data1["plan"]
    assert plan["method"] == "POST"  # type: ignore[index]
    assert plan["path"] == SAVE_PATH  # type: ignore[index]
    assert plan["body"]["action"] == "save"  # type: ignore[index]
    assert plan["body"]["version"] == "v3.0"  # type: ignore[index]
    assert plan["merge_result"]["bytes"] == 4096  # type: ignore[index]
    assert plan["merge_result"]["chunks"] == 1  # type: ignore[index]
    assert plan["before"] == "v2.2"  # type: ignore[index]
    assert isinstance(plan["impact"], list) and plan["impact"]  # type: ignore[index]
    assert data1["risk_level"] == "R2"
    assert len(str(data1["confirm_token"])) > 40

    # T1 不调 save，也不产出 T2 摘要字段。
    assert all(path != SAVE_PATH for _method, path in requests_after_t1)
    for field in ("bytes", "chunks", "skipped", "md5", "merge_status", "after"):
        assert field not in data1

    # T2 只发 save + 回读；不重跑 ①②。
    chunk_posts = [1 for method, path in requests if method == "POST" and path == UPLOAD_PATH]
    save_posts = [1 for method, path in requests if method == "POST" and path == SAVE_PATH]
    assert len(chunk_posts) == 1
    assert len(save_posts) == 1
    last_save = max(index for index, (_m, path) in enumerate(requests) if path == SAVE_PATH)
    assert requests[last_save - 1][1] == INSTALLED_PATH
    assert requests[last_save + 1][1] == INSTALLED_PATH

    assert set(data2) >= SUMMARY_FIELDS
    assert data2["before"] == "v2.2"
    assert data2["after"] == "v3.0"
    assert data2["before_source"] == "api"
    assert data2["verified"] is True
    confirmation = data2["confirmation"]
    assert set(confirmation) == {"token_sha256_prefix", "issued_at", "used_at"}  # type: ignore[arg-type]
    assert len(confirmation["token_sha256_prefix"]) == 8  # type: ignore[index]


def test_t2_requires_merge_result(monkeypatch: pytest.MonkeyPatch, tmp_path: object) -> None:
    raw, requests = _harness(monkeypatch, tmp_path)
    t1 = asyncio.run(crip_upload.upload_action(_task(raw), _Sink()))
    data1 = t1.data or {}
    token = data1["confirm_token"]

    without = dict(raw)
    without["confirm_token"] = token
    result = asyncio.run(crip_upload.upload_action(_task(without), _Sink()))
    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_INVALID_PARAMS

    mutated = dict(data1["plan"]["merge_result"])  # type: ignore[index]
    mutated["md5"] = "deadbeef"
    mismatch = dict(raw)
    mismatch["confirm_token"] = token
    mismatch["merge_result"] = mutated
    result = asyncio.run(crip_upload.upload_action(_task(mismatch), _Sink()))
    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_INVALID_PARAMS

    assert all(path != SAVE_PATH for _method, path in requests)


def test_upload_result_summary_only(monkeypatch: pytest.MonkeyPatch, tmp_path: object) -> None:
    _data1, data2, _requests, _t1_requests = _run_two_calls(monkeypatch, tmp_path)

    summary = json.dumps(data2, ensure_ascii=False, default=str).encode()
    assert len(summary) < 2048
    assert b"PK\x03\x04" not in summary
