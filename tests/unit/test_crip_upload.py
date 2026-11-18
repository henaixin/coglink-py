"""W-3: `op=upload` 参数层、分片续传与合并顺序（P11-010/011/012/013/030/045）。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import httpx
import pytest

from coglink.actions import crip_upload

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
