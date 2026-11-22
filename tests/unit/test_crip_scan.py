"""Unit tests for the crip_scan scanning skeleton (P10-03a)."""

from __future__ import annotations

import asyncio
import json
import os
import time
import tracemalloc

import pytest

from coglink.actions.crip_scan import (
    MAX_FILE_BYTES,
    MAX_MAX_FILES,
    MAX_SUMMARY_BYTES,
    ScanHttpError,
    ScanParamError,
    ScanParams,
    parse_scan_params,
    scan,
)
from coglink.common.ids import new_conn_id, new_request_id, new_task_id
from coglink.edge.runner import ActionRegistry, Lane, Runner
from coglink.protocol.ws import ResultMessage, TaskMessage, TaskOutcome

LOGIN = "/app/main-app/user/login"
REGISTRY = "/mc/install_app_config"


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


def test_limits_are_pinned() -> None:
    """R10 M-2：上限是产品契约，测试写死字面量，改实现常量必须变红。"""
    assert MAX_FILE_BYTES == 16 * 1024 * 1024
    assert MAX_SUMMARY_BYTES == 200 * 1024
    assert MAX_MAX_FILES == 600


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
        return f"// {url}".encode()

    def extract(text: str) -> tuple[list[str], list[str]]:
        return [text], []

    result = asyncio.run(scan(fetch, extract, _params(max_files=MAX_MAX_FILES)))

    assert result["truncated"] is True
    assert result["routes"] == MAX_MAX_FILES
    # login page + exactly max_files scripts (the registry probe is not a file)
    assert len([url for url in fetched if url != REGISTRY]) == MAX_MAX_FILES + 1


def test_scan_streams_not_accumulates() -> None:
    """P10-008(v8): two concurrent scans stream ≥300 MiB, peak stays under 80 MiB."""
    files = [f"/app/main-app/big{i}.js" for i in range(10)]
    total_bytes = 0

    async def fetch(url: str) -> bytes:
        nonlocal total_bytes
        if url == REGISTRY:
            return b"{}"
        if url == LOGIN:
            return _html(*files)
        # 每次都是独立副本，模拟两条并发流水线各自的 16 MiB 响应体。
        data = b"a" * MAX_FILE_BYTES
        total_bytes += len(data)
        await asyncio.sleep(0)
        return data

    def extract(text: str) -> tuple[list[str], list[str]]:
        assert len(text) == MAX_FILE_BYTES, "extract must see the whole decoded bundle"
        return ["/big"], []

    async def scenario() -> list[dict[str, object]]:
        return await asyncio.gather(
            scan(fetch, extract, _params()),
            scan(fetch, extract, _params()),
        )

    tracemalloc.start()
    try:
        results = asyncio.run(scenario())
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert total_bytes >= 300 * 1024 * 1024, (
        f"two scans only streamed {total_bytes / 1024 / 1024:.1f} MiB; "
        "the scenario must cover ≥300 MiB in total"
    )
    assert peak < 80 * 1024 * 1024, (
        f"peak traced heap {peak / 1024 / 1024:.1f} MiB ≥ 80 MiB; "
        "more than two 16 MiB bundles (bytes + decoded str) were resident at once"
    )
    assert all(result["routes"] == 1 for result in results)
    assert all(result["truncated"] is False for result in results)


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
    from coglink.actions.crip_scan import extract_js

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


def _detail_paths(detail: object) -> list[str]:
    assert isinstance(detail, list)
    return [item if isinstance(item, str) else str(item.get("path")) for item in detail]


def test_scan_reads_app_registry() -> None:
    """R10: the app registry supplies the sub-app count and menu routes."""
    payload = {
        "register": {"a": {}, "b": {}},
        "menu": [{"routes": [{"fullPath": "/x#/y"}]}],
    }

    async def fetch(url: str) -> bytes:
        if url == REGISTRY:
            return json.dumps(payload).encode()
        return b"<html><head></head></html>"

    def extract(text: str) -> tuple[list[str], list[str]]:
        return [], []

    result = asyncio.run(scan(fetch, extract, _params()))

    assert result["apps"] == 2
    assert result["routes"] >= 1
    assert result["registry_error"] is False
    assert "/x#/y" in _detail_paths(result["routes_detail"])


def test_scan_crawls_subapp_entry() -> None:
    """R10: each registered app's entry page contributes its bundles."""
    from coglink.actions.crip_scan import extract_js

    payload = {"register": {"sub1": {}}, "menu": []}
    entry = b'<html><head><script src="/app/sub1/app.js"></script></head></html>'
    js = b'const r=[{path:"/sub1/page",component:()=>a}];'

    async def fetch(url: str) -> bytes:
        if url == REGISTRY:
            return json.dumps(payload).encode()
        if url == "/app/sub1/":
            return entry
        if url == "/app/sub1/app.js":
            return js
        if url == LOGIN:
            return b"<html><head></head></html>"
        raise AssertionError(f"unexpected url: {url}")

    result = asyncio.run(scan(fetch, extract_js, _params()))

    assert result["apps"] == 1
    assert "/sub1/page" in _detail_paths(result["routes_detail"])


def test_scan_routes_include_path_fullpath_redirect_and_appbase() -> None:
    """P10-023: path/fullPath 各计一条，redirect 与 /app/<name>/ 入口也计入。"""
    from coglink.actions.crip_scan import extract_js

    payload = {
        "register": {"sub1": {}},
        "menu": [
            {
                "routes": [
                    {"path": "/menu-only", "fullPath": "/menu-only#/a"},
                    {"path": "/same", "fullPath": "/same"},
                ]
            }
        ],
    }
    js = b'const r=[{path:"/js",component:()=>a,redirect:"/after-login"}];'

    async def fetch(url: str) -> bytes:
        if url == REGISTRY:
            return json.dumps(payload).encode()
        if url == "/app/sub1/":
            return b'<script src="/app/sub1/app.js"></script>'
        if url == "/app/sub1/app.js":
            return js
        if url == LOGIN:
            return b"<html><head></head></html>"
        raise AssertionError(f"unexpected url: {url}")

    result = asyncio.run(scan(fetch, extract_js, _params()))
    paths = _detail_paths(result["routes_detail"])

    assert result["routes"] == len(paths)
    assert set(paths) == {
        "/menu-only",
        "/menu-only#/a",
        "/same",
        "/app/sub1/",
        "/js",
        "/after-login",
    }


def test_chunk_urls_parses_webpack_map() -> None:
    """R10-20: both webpack runtime shapes resolve to concrete chunk URLs."""
    from coglink.actions.crip_scan import chunk_urls

    js = (
        '__webpack_require__.u=function(e){return"chunks/"+e+".1.f53fd629."'
        '+{61:"c8e5aa11",196:"fcf7bb22"}[e]+".js"};'
        't.u=function(e){return"chunks/"+e+".1.ea320d4a."+{78:"3a95cc33"}[e]+".js"};'
    )

    assert chunk_urls(js, "/app/demo/") == [
        "/app/demo/chunks/61.1.f53fd629.c8e5aa11.js",
        "/app/demo/chunks/196.1.f53fd629.fcf7bb22.js",
        "/app/demo/chunks/78.1.ea320d4a.3a95cc33.js",
    ]


def test_scan_follows_chunks() -> None:
    """R10-20: lazy chunks are queued from the entry bundle and scanned."""
    from coglink.actions.crip_scan import extract_js

    payload = {"register": {"demo": {}}, "menu": []}
    entry = b'<html><head><script src="/app/demo/app.js"></script></head></html>'
    entry_js = b't.u=function(e){return"chunks/"+e+".1.ea320d4a."+{78:"3a95cc33"}[e]+".js"};'
    chunk_js = b'const q="/am";const s={method:"get",url:"/x/y",baseURL:q};'

    async def fetch(url: str) -> bytes:
        if url == REGISTRY:
            return json.dumps(payload).encode()
        if url == "/app/demo/":
            return entry
        if url == "/app/demo/app.js":
            return entry_js
        if url == "/app/demo/chunks/78.1.ea320d4a.3a95cc33.js":
            return chunk_js
        if url == LOGIN:
            return b"<html><head></head></html>"
        raise AssertionError(f"unexpected url: {url}")

    result = asyncio.run(scan(fetch, extract_js, _params()))

    endpoints = [item.get("endpoint") for item in result["apis_detail"] if isinstance(item, dict)]
    assert "/am/x/y" in endpoints


def test_scan_is_concurrent_bounded() -> None:
    """P10-008(v8): the global pipeline slot keeps at most two bundles in flight."""
    srcs = [f"/app/main-app/c{i}.js" for i in range(6)]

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
        return f"// {url}".encode()

    def extract(text: str) -> tuple[list[str], list[str]]:
        return [text], [text]

    result = asyncio.run(scan(fetch, extract, _params()))

    assert peak == 2, "P10-008(v8): fetch→decode→extract runs two-up, never more"
    assert alive == 0
    assert result["routes"] == len(srcs)
    assert result["truncated"] is False


# --- P10-03d: action handler -------------------------------------------------


def _public_key() -> str:
    """A throwaway SM2 public key as 04||X||Y hex, for the login exchange."""
    from coglink.common import sm2

    point = sm2._point_mul(int.from_bytes(os.urandom(32), "big") % (sm2._N - 1) + 1, sm2._G)
    assert point is not None
    x, y = point
    return "04" + x.to_bytes(32, "big").hex() + y.to_bytes(32, "big").hex()


def _task(params: dict[str, object]) -> object:
    from coglink.common.ids import new_conn_id, new_request_id, new_task_id
    from coglink.protocol.ws import TaskMessage

    return TaskMessage(
        request_id=new_request_id(),
        task_id=new_task_id(),
        conn_id=new_conn_id(),
        action="crip_scan",
        params=params,
        heartbeat_interval_ms=0,
        deadline_ms=1_800_000,
        stale_ttl_ms=60_000,
    )


def _sink() -> object:
    from coglink.common.ids import new_task_id
    from coglink.edge.runner import ProgressSink
    from coglink.protocol.ws import ProgressMessage

    async def _discard(message: ProgressMessage) -> None:
        return None

    return ProgressSink(task_id=new_task_id(), send=_discard)


def _scan_params() -> dict[str, object]:
    return {
        "base_url": "https://crip.example.test",
        "username": "operator",
        "password": "s3cret",
    }


def _run_scan(monkeypatch, handler) -> object:
    import httpx

    from coglink.actions import crip_call
    from coglink.actions.crip_scan import crip_scan_action

    transport = httpx.MockTransport(handler)

    def _build_client(timeout_ms: int) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport)

    monkeypatch.setattr(crip_call, "build_client", _build_client)
    return asyncio.run(crip_scan_action(_task(_scan_params()), _sink()))


def test_scan_requires_login(monkeypatch) -> None:
    """P10-011: 登录 401 折成 E_AUTH_UNAUTHORIZED，且不返回部分清单。"""
    import httpx

    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    public_key = _public_key()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        return httpx.Response(401, json={"errorCode": 401, "message": "bad creds"})

    result = _run_scan(monkeypatch, handler)

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code == ErrorCode.E_AUTH_UNAUTHORIZED
    assert result.data is None


def test_scan_success_summary(monkeypatch) -> None:
    """登录 200 后摘要带上 op/executed_on，路由明细按列表返回。"""
    import httpx

    from coglink.protocol.ws import TaskOutcome

    public_key = _public_key()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        if path.endswith("/um/user/login"):
            return httpx.Response(200, json={"user_token": "userToken=TK", "user_id": "u1"})
        if path == LOGIN:
            return httpx.Response(200, content=_html("/app/main-app/main.js"))
        if path == "/app/main-app/main.js":
            return httpx.Response(200, content=b'const r=[{path:"/home",component:()=>a}];')
        raise AssertionError(f"unexpected url: {path}")

    result = _run_scan(monkeypatch, handler)

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.error is None
    assert result.data is not None
    assert result.data["op"] == "scan"
    assert result.data["executed_on"] == "edge"
    assert isinstance(result.data["routes_detail"], list)
    assert result.data["routes"] == 1


def test_token_prefix_is_preserved_in_authorization() -> None:
    """R10-18: the ``userToken=`` prefix must survive ``_user_token`` verbatim."""
    from coglink.actions import crip_scan

    assert crip_scan._user_token({"user_token": "userToken=ABC"}) == "userToken=ABC"


def test_scan_sends_bearer_with_full_token(monkeypatch) -> None:
    """RC-10-09: scan 的业务请求必须带登录返回的完整 token（含 userToken=）。"""
    import httpx

    from coglink.protocol.ws import TaskOutcome

    public_key = _public_key()
    token = "userToken=FULL-TOKEN-123"
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        if path.endswith("/um/user/login"):
            return httpx.Response(200, json={"user_token": token, "user_id": "u1"})
        if path == LOGIN:
            return httpx.Response(200, content=_html("/app/main-app/main.js"))
        if path == "/app/main-app/main.js":
            return httpx.Response(200, content=b'const r=[{path:"/home",component:()=>a}];')
        raise AssertionError(f"unexpected url: {path}")

    result = _run_scan(monkeypatch, handler)
    assert result.outcome is TaskOutcome.SUCCEEDED

    business = [request for request in seen if "authorization" in request.headers]
    assert business, "scan 未发出任何带 Authorization 的业务请求"
    assert business[0].headers["authorization"] == f"Bearer {token}"


def test_scan_tolerates_per_file_failure() -> None:
    """P5-R10: one unfetchable chunk must not sink the whole scan."""
    from coglink.actions.crip_scan import extract_js

    payload = {"register": {"demo": {}}, "menu": []}
    entry = b'<html><head><script src="/app/demo/app.js"></script></head></html>'
    app_js = (
        b't.u=function(e){return"chunks/"+e+".1.ea320d4a."+{78:"3a95cc33"}[e]+".js"};'
        b'const q="/am";const s={method:"get",url:"/x/y",baseURL:q};'
    )

    async def fetch(url: str) -> bytes:
        if url == REGISTRY:
            return json.dumps(payload).encode()
        if url == "/app/demo/":
            return entry
        if url == "/app/demo/app.js":
            return app_js
        if url.startswith("/app/demo/chunks/"):
            raise ScanHttpError("reachable", "chunk 404")
        if url == LOGIN:
            return b"<html><head></head></html>"
        raise AssertionError(f"unexpected url: {url}")

    result = asyncio.run(scan(fetch, extract_js, _params()))

    assert result["skipped_fetch_error"] == 1
    endpoints = [item.get("endpoint") for item in result["apis_detail"] if isinstance(item, dict)]
    assert "/am/x/y" in endpoints


def test_scan_propagates_auth_error() -> None:
    """A fetch-level auth failure aborts the scan instead of returning a partial list."""

    async def fetch(url: str) -> bytes:
        raise ScanHttpError("auth", "login rejected")

    def extract(text: str) -> tuple[list[str], list[str]]:
        raise AssertionError("extract must not run")

    with pytest.raises(ScanHttpError) as excinfo:
        asyncio.run(scan(fetch, extract, _params()))

    assert excinfo.value.kind == "auth"


def test_error_mapping(monkeypatch) -> None:
    """P10-012/RC-10-05：五种传输/平台失败各自折成对应结果。"""
    import httpx

    from coglink.actions import crip_scan as crip_scan_module
    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    # ① 登录 401 → E_AUTH_UNAUTHORIZED
    public_key = _public_key()

    def unauthorized(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        return httpx.Response(401, json={"errorCode": 401, "message": "bad creds"})

    auth = _run_scan(monkeypatch, unauthorized)
    assert auth.outcome is TaskOutcome.FAILED
    assert auth.error is not None
    assert auth.error.code == ErrorCode.E_AUTH_UNAUTHORIZED

    # ② kind="timeout" → E_TASK_FAILED + details["timed_out"]
    # 动作层先登录再扫描，所以这里要让登录成功，才能走到被替身替换的 scan。
    def healthy(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        if path.endswith("/um/user/login"):
            return httpx.Response(200, json={"user_token": "userToken=TK", "user_id": "u1"})
        return httpx.Response(200, content=b"<html><head></head></html>")

    async def timed_out(*args: object, **kwargs: object) -> object:
        raise ScanHttpError("timeout", "请求超时")

    monkeypatch.setattr(crip_scan_module, "scan", timed_out)
    timed = _run_scan(monkeypatch, healthy)
    assert timed.outcome is TaskOutcome.FAILED
    assert timed.error is not None
    assert timed.error.code == ErrorCode.E_TASK_FAILED
    assert timed.error.details == {"timed_out": True}

    # ③ kind="reachable" → E_TASK_FAILED + details["reachable"]
    async def unreachable(*args: object, **kwargs: object) -> object:
        raise ScanHttpError("reachable", "连不上")

    monkeypatch.setattr(crip_scan_module, "scan", unreachable)
    down = _run_scan(monkeypatch, healthy)
    assert down.outcome is TaskOutcome.FAILED
    assert down.error is not None
    assert down.error.code == ErrorCode.E_TASK_FAILED
    assert down.error.details == {"reachable": False}

    # 下面两例走真实 scan，先撤掉上面的替身。
    monkeypatch.undo()

    # ④ 5xx + 业务 errorCode → 不判失败，计入 skipped_fetch_error 与 platform_error_codes
    platform_code = 5001201

    def server_error(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        if path.endswith("/um/user/login"):
            return httpx.Response(200, json={"user_token": "userToken=TK", "user_id": "u1"})
        if path == LOGIN:
            return httpx.Response(200, content=_html("/app/main-app/main.js"))
        return httpx.Response(500, json={"errorCode": platform_code, "message": "boom"})

    degraded = _run_scan(monkeypatch, server_error)
    assert degraded.outcome is TaskOutcome.SUCCEEDED
    assert degraded.error is None
    assert degraded.data is not None
    assert degraded.data["skipped_fetch_error"] >= 1
    assert platform_code in degraded.data["platform_error_codes"]

    # ⑤ HTTP 200 + 非零 errorCode → 凭据类失败 E_AUTH_UNAUTHORIZED
    def auth_in_body(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        if path.endswith("/um/user/login"):
            return httpx.Response(200, json={"user_token": "userToken=TK", "user_id": "u1"})
        return httpx.Response(200, json={"errorCode": 40301, "message": "token invalid"})

    rejected = _run_scan(monkeypatch, auth_in_body)
    assert rejected.outcome is TaskOutcome.FAILED
    assert rejected.error is not None
    assert rejected.error.code == ErrorCode.E_AUTH_UNAUTHORIZED


def test_include_filters_output() -> None:
    """M-4: include={"apis"} 时不产出 routes，只保留 apis。"""
    from coglink.actions.crip_scan import extract_js

    js = (
        b'const r=[{path:"/home",component:()=>a}];'
        b'const q="/api";const s={method:"get",url:"/items",baseURL:q};'
    )

    async def fetch(url: str) -> bytes:
        if url == LOGIN:
            return _html("/app/main-app/main.js")
        if url == "/app/main-app/main.js":
            return js
        return b"<html><head></head></html>"

    result = asyncio.run(scan(fetch, extract_js, _params(include={"apis"})))

    assert result["routes"] == 0
    assert result["routes_detail"] == []
    assert result["apis"] > 0


def test_cross_file_dedupe() -> None:
    """M-5: 同一 route / api 出现在多个文件时，跨文件只计一次。"""
    a = "/app/main-app/a.js"
    b = "/app/main-app/b.js"

    async def fetch(url: str) -> bytes:
        if url == LOGIN:
            return _html(a, b)
        if url in (a, b):
            return b"var a = 1;"
        return b"<html><head></head></html>"

    def extract(text: str) -> tuple[list[str], list[str]]:
        return ["/shared"], ["/api/shared"]

    result = asyncio.run(scan(fetch, extract, _params()))

    assert result["routes"] == 1
    assert result["apis"] == 1
    assert result["routes_detail"] == ["/shared"]
    assert result["apis_detail"] == ["/api/shared"]


def test_slow_lane_does_not_block_probe() -> None:
    """P10-020：SLOW 车道被占满时，FAST 车道的 tcp_probe 仍在 1 秒内完成。"""

    def _task(action: str) -> TaskMessage:
        return TaskMessage(
            request_id=new_request_id(),
            task_id=new_task_id(),
            conn_id=new_conn_id(),
            action=action,
            params={},
            heartbeat_interval_ms=60_000,
            deadline_ms=60_000,
            stale_ttl_ms=60_000,
        )

    async def scenario() -> None:
        release = asyncio.Event()
        probe_calls: list[str] = []

        def succeeded(task: TaskMessage) -> ResultMessage:
            return ResultMessage(
                request_id=task.request_id,
                task_id=task.task_id,
                outcome=TaskOutcome.SUCCEEDED,
            )

        async def blocking_scan(task: TaskMessage, sink: object) -> ResultMessage:
            await release.wait()
            return succeeded(task)

        async def fast_probe(task: TaskMessage, sink: object) -> ResultMessage:
            probe_calls.append(task.task_id)
            return succeeded(task)

        registry = ActionRegistry(
            {"crip_scan": blocking_scan, "tcp_probe": fast_probe, "crip_call": fast_probe}
        )
        assert registry.lane_of("crip_scan") is Lane.SLOW
        assert registry.lane_of("crip_call") is Lane.FAST
        assert registry.lane_of("tcp_probe") is Lane.FAST

        runner = Runner(registry, slow_lane=2, fast_lane=1, queue_size=8)
        await runner.start()
        try:
            blockers = [asyncio.create_task(runner.handle(_task("crip_scan"))) for _ in range(2)]
            for _ in range(200):
                if runner.lane_stats(Lane.SLOW).running == 2:
                    break
                await asyncio.sleep(0.005)
            assert runner.lane_stats(Lane.SLOW).running == 2, "SLOW 车道应已被两个扫描占满"

            started = time.monotonic()
            result = await asyncio.wait_for(runner.handle(_task("tcp_probe")), timeout=1.0)
            elapsed = time.monotonic() - started

            assert result.outcome is TaskOutcome.SUCCEEDED
            assert probe_calls, "FAST 车道的 handler 必须被调用"
            assert elapsed < 1.0, f"慢池占满拖住了快池：{elapsed:.3f}s"
        finally:
            release.set()
            await asyncio.gather(*blockers, return_exceptions=True)
            await runner.stop()

    asyncio.run(scenario())


# --- R10 终审：RC-10-05 残口 A/B + M-6 ---------------------------------------


def test_login_page_200_error_code_aborts(monkeypatch) -> None:
    """RC-10-05 残口 B：登录页 200+errorCode 必须上抛，不能返回部分清单。"""
    import httpx

    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    public_key = _public_key()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        if path.endswith("/um/user/login"):
            return httpx.Response(200, json={"user_token": "userToken=TK"})
        if path == REGISTRY:
            return httpx.Response(200, json={"register": {}, "menu": []})
        return httpx.Response(200, json={"errorCode": 40301, "message": "token invalid"})

    result = _run_scan(monkeypatch, handler)

    assert result.outcome is TaskOutcome.FAILED
    assert result.data is None
    assert result.error is not None
    assert result.error.code == ErrorCode.E_AUTH_UNAUTHORIZED


def test_registry_200_error_code_aborts(monkeypatch) -> None:
    """RC-10-05 残口 B：注册表 200+errorCode 必须上抛，不能返回部分清单。"""
    import httpx

    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    public_key = _public_key()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        if path.endswith("/um/user/login"):
            return httpx.Response(200, json={"user_token": "userToken=TK"})
        if path == REGISTRY:
            return httpx.Response(200, json={"errorCode": 40301, "message": "token invalid"})
        if path == LOGIN:
            return httpx.Response(200, content=_html("/app/main-app/main.js"))
        if path == "/app/main-app/main.js":
            return httpx.Response(200, content=b'const r=[{path:"/home",component:()=>a}];')
        raise AssertionError(f"unexpected url: {path}")

    result = _run_scan(monkeypatch, handler)

    assert result.outcome is TaskOutcome.FAILED
    assert result.data is None
    assert result.error is not None
    assert result.error.code == ErrorCode.E_AUTH_UNAUTHORIZED


def test_login_page_5xx_degrades(monkeypatch) -> None:
    """RC-10-05 残口 A：登录页 5xx 按没抓到处理，仍 SUCCEEDED。"""
    import httpx

    from coglink.protocol.ws import TaskOutcome

    public_key = _public_key()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        if path.endswith("/um/user/login"):
            return httpx.Response(200, json={"user_token": "userToken=TK"})
        if path == REGISTRY:
            return httpx.Response(
                200,
                json={"register": {}, "menu": [{"routes": [{"path": "/reg-home"}]}]},
            )
        if path == LOGIN:
            return httpx.Response(500, json={"errorCode": 5001201, "message": "boom"})
        raise AssertionError(f"unexpected url: {path}")

    result = _run_scan(monkeypatch, handler)

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.error is None
    assert result.data is not None
    assert result.data["login_page_error"] is True
    assert result.data["routes"] >= 1


def test_scan_streams_body_instead_of_reading_all(monkeypatch) -> None:
    """M-6：超限响应必须按块读并在越界时中止，不能整体读进内存。"""
    import httpx

    from coglink.actions import crip_call
    from coglink.actions.crip_scan import crip_scan_action
    from coglink.protocol.ws import TaskOutcome

    public_key = _public_key()
    huge = "/app/main-app/huge.js"
    chunk = b"a" * (1024 * 1024)
    total_chunks = 64
    read_total = [0]

    class _Chunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(total_chunks):
                read_total[0] += len(chunk)
                yield chunk

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/um/get_public_key"):
                return httpx.Response(200, json={"public_key": public_key})
            if path.endswith("/um/user/login"):
                return httpx.Response(200, json={"user_token": "userToken=TK"})
            if path == LOGIN:
                return httpx.Response(200, content=_html(huge))
            if path == huge:
                return httpx.Response(200, stream=_Chunks())
            return httpx.Response(200, content=b"<html></html>")

    transport = _Transport()

    def _build_client(timeout_ms: int) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport)

    monkeypatch.setattr(crip_call, "build_client", _build_client)
    result = asyncio.run(crip_scan_action(_task(_scan_params()), _sink()))

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data is not None
    assert result.data["skipped_over_limit"] == 1
    limit = MAX_FILE_BYTES + 2 * 1024 * 1024
    assert read_total[0] <= limit, (
        f"实际读出 {read_total[0] / 1024 / 1024:.1f} MiB；"
        f"超过上限后必须中止（全量 {total_chunks} MiB 说明被改回 response.content）"
    )


def test_subapp_auth_aborts(monkeypatch) -> None:
    """P11-023：只有子应用入口 200+errorCode 时也必须中止整体扫描。"""
    import httpx

    from coglink.protocol.errors import ErrorCode
    from coglink.protocol.ws import TaskOutcome

    public_key = _public_key()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/um/get_public_key"):
            return httpx.Response(200, json={"public_key": public_key})
        if path.endswith("/um/user/login"):
            return httpx.Response(200, json={"user_token": "userToken=TK"})
        if path == REGISTRY:
            return httpx.Response(200, json={"register": {"sub1": {}}, "menu": []})
        if path == LOGIN:
            return httpx.Response(200, content=_html("/app/main-app/main.js"))
        if path == "/app/main-app/main.js":
            return httpx.Response(200, content=b"const r=[];")
        if path == "/app/sub1/":
            return httpx.Response(200, json={"errorCode": 40301, "message": "token invalid"})
        raise AssertionError(f"unexpected url: {path}")

    result = _run_scan(monkeypatch, handler)

    assert result.outcome is TaskOutcome.FAILED
    assert result.data is None
    assert result.error is not None
    assert result.error.code == ErrorCode.E_AUTH_UNAUTHORIZED


def test_include_menu_only() -> None:
    """P11-024：include=["menu"] 只回菜单路由，apis/routes 均为 0。"""
    payload = {
        "register": {},
        "menu": [{"routes": [{"path": "/menu/a"}, {"fullPath": "/menu/b#/c"}]}],
    }

    async def fetch(url: str) -> bytes:
        if url == REGISTRY:
            return json.dumps(payload).encode()
        return b"<html><head></head></html>"

    def extract(text: str) -> tuple[list[str], list[str]]:
        return [], []

    result = asyncio.run(scan(fetch, extract, _params(include={"menu"})))

    assert result["apis"] == 0
    assert result["routes"] == 0
    assert _detail_paths(result["routes_detail"]) == ["/menu/a", "/menu/b#/c"]


def test_menu_routes_deep_walk() -> None:
    """P11-026: 两级嵌套菜单也要收集深层 path（只取一级会漏掉）。"""
    payload = {
        "register": {},
        "menu": [
            {
                "routes": [
                    {
                        "path": "/menu/l1",
                        "children": [{"path": "/menu/l2", "title": "deep"}],
                    }
                ]
            }
        ],
    }

    async def fetch(url: str) -> bytes:
        if url == REGISTRY:
            return json.dumps(payload).encode()
        return b"<html><head></head></html>"

    def extract(text: str) -> tuple[list[str], list[str]]:
        return [], []

    result = asyncio.run(scan(fetch, extract, _params(include={"menu"})))

    paths = _detail_paths(result["routes_detail"])
    assert "/menu/l1" in paths
    assert "/menu/l2" in paths


# --- R18-B3: 文案中文 + 登录取码兼容 data.errorCode ---------------------------


def test_param_error_messages_are_chinese() -> None:
    """R18-B3 ⑤：缺 base_url 的 message 必须是中文，不再回英文框架句。"""
    with pytest.raises(ScanParamError) as excinfo:
        parse_scan_params({})
    message = str(excinfo.value)
    assert "必填" in message
    assert "must be a non-empty string" not in message
    assert any("\u4e00" <= char <= "\u9fff" for char in message)


def test_business_error_reads_nested_data_code() -> None:
    """R18-B3 ⑥：登录失败码在 data.errorCode 时也必须识别。"""
    from coglink.actions.crip_scan import _business_error

    assert _business_error({"data": {"errorCode": 210020030}}) is True
    assert _business_error({"data": {"errorCode": 0}}) is False
    assert _business_error({"errorCode": 210014001}) is True
    assert _business_error({"user_token": "userToken=TK"}) is False
