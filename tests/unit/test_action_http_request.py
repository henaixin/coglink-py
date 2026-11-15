"""R7 / P7-02：`http_request` 的协议限制、重定向、正文上限与超时。

`http_request` 是 `ljb_call(action="http_request", params=…)` 的一个 action，不是新工具。

本文件用本地 `http.server` 起真服务，重点钉住四条容易做错的边界：

- 只允许 `http/https`，`file://` 在参数解析阶段就拒；
- 正文读取有上限（64 KiB 截断），**不能整包读进内存**（PERF-005 的教训）；
- 重定向最多跟 5 跳，且不自动带 cookie；
- 超时走 `E_TASK_FAILED`（冻结码表里没有 `E_TASK_TIMEOUT`），`details.timed_out=true`。
"""

from __future__ import annotations

import logging
import socket
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from coglink.common.ids import new_conn_id, new_request_id, new_task_id
from coglink.common.log import configure_logging
from coglink.edge.http_request import (
    BODY_LIMIT_BYTES,
    DEFAULT_TIMEOUT_MS,
    MAX_REDIRECTS,
    MAX_TIMEOUT_MS,
    ParamError,
    http_request_action,
    parse_params,
)
from coglink.edge.runner import ProgressSink
from coglink.protocol.errors import ErrorCode
from coglink.protocol.ws import ProgressMessage, ResultMessage, TaskMessage, TaskOutcome


def _task(params: dict[str, object]) -> TaskMessage:
    return TaskMessage(
        request_id=new_request_id(),
        task_id=new_task_id(),
        conn_id=new_conn_id(),
        action="http_request",
        params=params,
        heartbeat_interval_ms=0,
        deadline_ms=1_800_000,
        stale_ttl_ms=60_000,
    )


def _sink() -> ProgressSink:
    async def _discard(message: ProgressMessage) -> None:
        return None

    return ProgressSink(task_id=new_task_id(), send=_discard)


async def _run(params: dict[str, object]) -> ResultMessage:
    return await http_request_action(_task(params), _sink())


class _Handler(BaseHTTPRequestHandler):
    """测试服务器：每条路径一个确定行为，并把收到的请求头记下来。"""

    seen: list[dict[str, str]] = []
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return None

    def _record(self) -> None:
        self.seen.append({key.lower(): value for key, value in self.headers.items()})

    def _send(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self._record()
        if self.path == "/ok":
            self._send(200, b"hello", {"X-Test": "yes"})
        elif self.path == "/big":
            self._send(200, b"a" * (BODY_LIMIT_BYTES + 4096))
        elif self.path == "/redirect":
            self._send(302, b"", {"Location": "/ok"})
        elif self.path == "/redirect-cookie":
            self._send(
                302,
                b"",
                {"Location": "/needs-no-cookie", "Set-Cookie": "session=leak"},
            )
        elif self.path == "/needs-no-cookie":
            self._send(200, b"clean")
        elif self.path == "/redirect-loop":
            self._send(302, b"", {"Location": "/redirect-loop"})
        elif self.path == "/slow":
            import time

            time.sleep(1.0)
            self._send(200, b"late")
        else:
            self._send(404, b"not found")

    def do_POST(self) -> None:
        self._record()
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        self._send(200, body, {"X-Method": "POST"})


@pytest.fixture(scope="module")
def server() -> Iterator[tuple[str, list[dict[str, str]]]]:
    _Handler.seen = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", _Handler.seen
    finally:
        httpd.shutdown()
        thread.join(timeout=5)
        httpd.server_close()


def test_defaults_and_upper_bound_are_part_of_the_contract() -> None:
    assert DEFAULT_TIMEOUT_MS == 30_000
    assert MAX_TIMEOUT_MS == 120_000
    assert BODY_LIMIT_BYTES == 64 * 1024
    assert MAX_REDIRECTS == 5

    parsed = parse_params({"url": "http://example.com/path"})
    assert parsed.method == "GET"
    assert parsed.timeout_ms == DEFAULT_TIMEOUT_MS
    assert parsed.tls_verify is True
    assert parsed.headers is None
    assert parsed.body is None


def test_timeout_above_the_cap_is_clamped_not_rejected() -> None:
    parsed = parse_params({"url": "http://example.com/", "timeout_ms": MAX_TIMEOUT_MS + 1})
    assert parsed.timeout_ms == MAX_TIMEOUT_MS


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"url": ""},
        {"url": "file:///etc/passwd"},
        {"url": "ftp://example.com/x"},
        {"url": "not a url"},
        {"url": "http://"},
        {"url": "http://example.com/", "method": ""},
        {"url": "http://example.com/", "method": "GE T"},
        {"url": "http://example.com/", "timeout_ms": 0},
        {"url": "http://example.com/", "timeout_ms": "1000"},
        {"url": "http://example.com/", "headers": "Accept: */*"},
        {"url": "http://example.com/", "headers": {"X-Bad": "a\r\nInjected: 1"}},
        {"url": "http://example.com/", "body": 42},
        {"url": "http://example.com/", "tls_verify": "yes"},
    ],
)
def test_invalid_params_are_rejected(params: dict[str, object]) -> None:
    with pytest.raises(ParamError):
        parse_params(params)


async def test_get_returns_status_headers_and_body(
    server: tuple[str, list[dict[str, str]]],
) -> None:
    base, _ = server

    result = await _run({"url": f"{base}/ok"})

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.error is None
    assert result.data is not None
    assert set(result.data) == {"status", "headers", "body", "body_truncated", "duration_ms"}
    assert result.data["status"] == 200
    assert result.data["body"] == "hello"
    assert result.data["body_truncated"] is False
    assert result.data["headers"]["x-test"] == "yes"


async def test_post_body_and_headers_are_sent(server: tuple[str, list[dict[str, str]]]) -> None:
    base, seen = server
    seen.clear()

    result = await _run(
        {
            "url": f"{base}/echo",
            "method": "post",
            "headers": {"Content-Type": "text/plain", "X-From-Client": "1"},
            "body": "payload",
        }
    )

    assert result.data is not None
    assert result.data["status"] == 200
    assert result.data["headers"]["x-method"] == "POST"
    assert result.data["body"] == "payload"
    assert seen[-1]["x-from-client"] == "1"


async def test_body_is_capped_and_flagged(server: tuple[str, list[dict[str, str]]]) -> None:
    base, _ = server

    result = await _run({"url": f"{base}/big"})

    assert result.data is not None
    assert len(str(result.data["body"])) == BODY_LIMIT_BYTES
    assert result.data["body_truncated"] is True


async def test_redirect_is_followed(server: tuple[str, list[dict[str, str]]]) -> None:
    base, _ = server

    result = await _run({"url": f"{base}/redirect"})

    assert result.data is not None
    assert result.data["status"] == 200
    assert result.data["body"] == "hello"


async def test_redirects_stop_after_five_hops(
    server: tuple[str, list[dict[str, str]]],
) -> None:
    base, seen = server
    seen.clear()

    result = await _run({"url": f"{base}/redirect-loop"})

    assert result.data is not None
    assert result.data["status"] == 302, "超过 5 跳后返回最后一个重定向响应，不再跟"
    assert len(seen) == MAX_REDIRECTS + 1, "初始请求 + 最多 5 跳"


async def test_cookies_are_not_forwarded(server: tuple[str, list[dict[str, str]]]) -> None:
    base, seen = server
    seen.clear()

    result = await _run({"url": f"{base}/redirect-cookie"})

    assert result.data is not None
    assert result.data["body"] == "clean"
    assert "cookie" not in seen[-1], "重定向后不能自动带上对方 Set-Cookie"


async def test_timeout_is_a_task_failure(server: tuple[str, list[dict[str, str]]]) -> None:
    base, _ = server

    result = await _run({"url": f"{base}/slow", "timeout_ms": 100})

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_TASK_FAILED
    assert result.error.details is not None
    assert result.error.details["timed_out"] is True


async def test_connection_failure_reports_reachability_and_sanitized_target() -> None:
    """连不上时必须能看出「不可达 / 连接错误 / 打到哪」，且 query 里的凭据被脱敏。"""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = int(probe.getsockname()[1])
    probe.close()

    result = await _run(
        {
            "url": f"http://127.0.0.1:{port}/health?token=super-secret&page=2",
            "timeout_ms": 1000,
        }
    )

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_TASK_FAILED
    details = result.error.details
    assert details is not None
    assert details["reachable"] is False
    assert details["error_type"] == "connect_error"
    target = str(details["url"])
    assert target.startswith(f"http://127.0.0.1:{port}/health?")
    assert "super-secret" not in target, "query 中的凭据必须脱敏"
    assert "token=" in target
    assert "page=2" in target


async def test_request_body_is_not_logged_in_plaintext(
    server: tuple[str, list[dict[str, str]]], tmp_path: Path
) -> None:
    base, _ = server
    marker = "P7-02-http-body-secret-marker"
    configure_logging(component="edge-http-test", level="info", log_dir=tmp_path / "log")

    result = await _run(
        {
            "url": f"{base}/echo",
            "method": "POST",
            "body": marker,
        }
    )

    assert result.data is not None
    assert result.data["body"] == marker, "请求确实发出了"
    for handler in logging.getLogger("coglink").handlers:
        handler.flush()
    log_text = (tmp_path / "log" / "edge-http-test.log").read_text(encoding="utf-8")
    assert marker not in log_text, "请求体明文进了日志"
    assert "body_length" in log_text


@pytest.fixture(autouse=True)
def _reset_logging() -> Iterator[None]:
    yield
    logger = logging.getLogger("coglink")
    for handler in list(logger.handlers):
        if getattr(handler, "_coglink_owned", False):
            logger.removeHandler(handler)
            handler.close()
