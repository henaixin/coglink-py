"""Unit tests for the crip_scan scanning skeleton (P10-03a)."""

from __future__ import annotations

import asyncio
import json

import pytest

from coglink.actions.crip_scan import (
    MAX_FILE_BYTES,
    MAX_MAX_FILES,
    ScanHttpError,
    ScanParamError,
    ScanParams,
    parse_scan_params,
    scan,
)

LOGIN = "/app/main-app/user/login"


def _params(**overrides: object) -> ScanParams:
    raw: dict[str, object] = {
        "base_url": "https://crip.example.test",
        "username": "operator",
        "password": "s3cret",
    }
    raw.update(overrides)
    return parse_scan_params(raw)


def _html(*srcs: str) -> bytes:
    body = "".join(f'<script type="text/javascript" src="{src}"></script>' for src in srcs)
    return f"<html><head>{body}</head><body></body></html>".encode()


def test_skip_over_limit() -> None:
    """P10-009: a single oversized file is skipped, the scan keeps going."""
    big = "/app/main-app/big.js"
    small = "/app/main-app/small.js"

    async def fetch(url: str) -> bytes:
        if url == LOGIN:
            return _html(big, small)
        if url == big:
            return b"x" * (MAX_FILE_BYTES + 1)
        if url == small:
            return b"console.log('ok')"
        raise AssertionError(f"unexpected url: {url}")

    def extract(text: str) -> tuple[list[str], list[str]]:
        assert text == "console.log('ok')", "extract must only see in-limit files"
        return ["/orders"], ["/api/orders"]

    result = asyncio.run(scan(fetch, extract, _params()))

    assert result["skipped_over_limit"] == 1
    assert result["routes"] == 1
    assert result["apis"] == 1
    assert result["routes_detail"] == ["/orders"]
    assert result["apis_detail"] == ["/api/orders"]
    assert result["truncated"] is False
    assert "Traceback" not in json.dumps(result, ensure_ascii=False)


def test_max_files_bounds() -> None:
    """P10-010: max_files is capped at 600 by parse, and truncation is reported."""
    with pytest.raises(ScanParamError):
        _params(max_files=MAX_MAX_FILES + 1)

    srcs = [f"/app/main-app/f{i}.js" for i in range(700)]
    fetched: list[str] = []

    async def fetch(url: str) -> bytes:
        fetched.append(url)
        if url == LOGIN:
            return _html(*srcs)
        return b"var a = 1;"

    def extract(text: str) -> tuple[list[str], list[str]]:
        return [text], []

    result = asyncio.run(scan(fetch, extract, _params(max_files=MAX_MAX_FILES)))

    assert result["truncated"] is True
    assert result["routes"] == MAX_MAX_FILES
    # login page + exactly max_files scripts
    assert len(fetched) == MAX_MAX_FILES + 1


def test_scan_streams_not_accumulates() -> None:
    """P10-008: files are processed one at a time, never in flight together."""
    srcs = [f"/app/main-app/s{i}.js" for i in range(6)]

    alive = 0
    peak = 0

    async def fetch(url: str) -> bytes:
        nonlocal alive, peak
        if url == LOGIN:
            return _html(*srcs)
        alive += 1
        peak = max(peak, alive)
        await asyncio.sleep(0)
        alive -= 1
        return b"var a = 1;"

    def extract(text: str) -> tuple[list[str], list[str]]:
        return ["/r"], ["/api/a"]

    result = asyncio.run(scan(fetch, extract, _params()))

    assert peak == 1
    assert alive == 0
    assert result["routes"] == len(srcs)
    assert result["truncated"] is False


def test_auth_error_propagates() -> None:
    """A fetch-level auth failure aborts the scan instead of returning a partial list."""

    async def fetch(url: str) -> bytes:
        raise ScanHttpError("auth", "login rejected")

    def extract(text: str) -> tuple[list[str], list[str]]:
        raise AssertionError("extract must not run")

    with pytest.raises(ScanHttpError) as excinfo:
        asyncio.run(scan(fetch, extract, _params()))

    assert excinfo.value.kind == "auth"


def test_extract_routes_and_apis() -> None:
    """Routes need router context; APIs resolve a variable baseURL and method."""
    from coglink.actions.crip_scan import extract_js

    js = "\n".join(
        (
            'const vn="/list_api";',
            'const svc={method:"post",url:"fast_app",baseURL:vn};',
            'const r=[{path:"/data/inference-output/algo",component:()=>a}];',
            'const noise={path:"M 0,0 L 8,4"};',
        )
    )

    routes, apis = extract_js(js)

    assert routes == [{"path": "/data/inference-output/algo"}]
    assert apis == [{"endpoint": "/list_api/fast_app", "method": "POST"}]


def test_extract_path_escape_noise() -> None:
    """Dotted paths and paths without router context are dropped."""
    from coglink.actions.crip_scan import extract_js

    js = (
        'const r0=[{path:"/x"}];\n'
        'const pad="' + "z" * 400 + '";\n'
        'const r1=[{path:"../etc/passwd",component:()=>a}];\n'
    )

    routes, _apis = extract_js(js)

    assert routes == []


def test_summary_only() -> None:
    """P10-007: the scan summary never echoes raw bundle source."""
    from coglink.actions.crip_scan import MAX_SUMMARY_BYTES, extract_js

    js = (
        b'const r=[{path:"/home",component:()=>import("./a.js")}];'
        b"function boot(){return 1;}"
        b'const svc={baseURL:"/api",method:"Get",url:"items"};'
    )

    async def fetch(url: str) -> bytes:
        if url == LOGIN:
            return _html("/app/main-app/main.js")
        return js

    result = asyncio.run(scan(fetch, extract_js, _params()))
    text = json.dumps(result, ensure_ascii=False)

    assert len(text.encode("utf-8")) < MAX_SUMMARY_BYTES
    for token in ("import ", "function(", "=>"):
        assert token not in text
