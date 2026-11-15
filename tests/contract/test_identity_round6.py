"""R6 / P6-01：身份、配置与 TLS 的六条验收判据（`specs/R6-P6.md` §2）。

TOK-013/014/017 跑的是**真实 center 进程**（uvicorn + 真 SQLite）与**真实 edge 子进程**；
enroll 请求通过一个只做计数的 ASGI 包装层观测，计数为 0 证明「没有发请求」，而不是
靠产品日志自证。TOK-005/CFG-004/SEC-005 分别走真实 HTTP、真实启动校验、真实 TLS 握手。
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import uvicorn
import yaml
from starlette.testclient import TestClient

from coglink.center.app import create_app
from coglink.client.runtime import _open_socket
from coglink.common.config import CenterConfig, ClientConfig, EdgeConfig
from coglink.common.credentials import fingerprint_secret
from coglink.common.ids import new_ulid
from coglink.common.time import utc_now_rfc3339
from coglink.protocol.routes import ENROLL_PATH, KB_CURRENT_PATH

ROOT = Path(__file__).resolve().parents[2]
SOURCE_ENV: dict[str, str] = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
WS_EDGE_PATH = "/ws/v1/edge"


# ---------------------------------------------------------------- 真实 center


class _CountingApp:
    """只观测，不改写请求：enroll 次数与 WS 连接数从这里读。"""

    def __init__(self, app: Any, counter: dict[str, int]) -> None:
        self._app = app
        self._counter = counter

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http" and scope["path"] == ENROLL_PATH:
            self._counter["enroll"] += 1
        elif scope["type"] == "websocket":
            self._counter["ws"] += 1
        await self._app(scope, receive, send)


def _center_config(root: Path) -> CenterConfig:
    secret_key = root / "etc" / "secret_key"
    secret_key.parent.mkdir(parents=True, exist_ok=True)
    secret_key.write_text("test-secret-key-r6-identity\n", encoding="utf-8")
    return CenterConfig.model_validate(
        {
            "version": 1,
            "server": {"public_url": "http://127.0.0.1", "max_body_mb": 32},
            "storage": {
                "admin_db": (root / "admin.db").as_posix(),
                "forward_db": (root / "forward.db").as_posix(),
                "knowledge_db": (root / "knowledge.db").as_posix(),
                "blob_dir": (root / "blobs").as_posix(),
            },
            "security": {"secret_key_file": secret_key.as_posix()},
            "logging": {"level": "error", "dir": (root / "log").as_posix()},
        }
    )


@dataclass
class _LiveCenter:
    base_url: str
    forward_db: Path
    counter: dict[str, int]
    server: uvicorn.Server
    thread: threading.Thread

    @classmethod
    def start(cls, root: Path) -> _LiveCenter:
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        port = int(listener.getsockname()[1])
        listener.close()

        counter = {"enroll": 0, "ws": 0}
        config = uvicorn.Config(
            _CountingApp(create_app(_center_config(root)), counter),
            host="127.0.0.1",
            port=port,
            log_level="error",
            access_log=False,
            lifespan="on",
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, name="r6-live-center", daemon=True)
        thread.start()
        deadline = time.monotonic() + 15
        while not server.started:
            if time.monotonic() > deadline:
                server.should_exit = True
                thread.join(timeout=5)
                raise AssertionError("live center 未在 15 秒内启动")
            time.sleep(0.02)
        return cls(
            base_url=f"http://127.0.0.1:{port}",
            forward_db=root / "forward.db",
            counter=counter,
            server=server,
            thread=thread,
        )

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)
        if self.thread.is_alive():
            self.server.force_exit = True
            self.thread.join(timeout=5)


@pytest.fixture
def live_center(tmp_path: Path) -> Iterator[_LiveCenter]:
    center = _LiveCenter.start(tmp_path)
    try:
        yield center
    finally:
        center.stop()


# ---------------------------------------------------------------- edge 夹具


def _insert_enroll_token(forward_db: Path, raw_token: str, *, max_uses: int = 10) -> None:
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        conn.execute(
            "INSERT INTO edge_enroll_token (enroll_id, token_hash, batch_label, enabled,"
            " max_uses, used_count, expires_at, created_at) VALUES (?, ?, ?, 1, ?, 0, NULL, ?)",
            (
                new_ulid(),
                fingerprint_secret(raw_token),
                "r6-identity",
                max_uses,
                utc_now_rfc3339(),
            ),
        )
    finally:
        conn.close()


def _edge_config_path(root: Path, base_url: str, *, tls: bool = False) -> Path:
    scheme = "https" if tls else "http"
    ws_scheme = "wss" if tls else "ws"
    host = base_url.split("://", 1)[1]
    config = EdgeConfig.model_validate(
        {
            "version": 1,
            "agent": {"name": "r6-edge", "state_dir": (root / "edge-state").as_posix()},
            "center": {
                "ws_url": f"{ws_scheme}://{host}{WS_EDGE_PATH}",
                "enroll_url": f"{scheme}://{host}{ENROLL_PATH}",
                "tls_verify": True,
            },
            "logging": {"level": "error", "dir": (root / "edge-log").as_posix()},
        }
    )
    path = root / "edge.yaml"
    path.write_text(
        yaml.safe_dump(config.model_dump(mode="json"), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path


def _edge_command(
    args: list[str], config: Path, *, extra_env: dict[str, str] | None = None
) -> list[str]:
    return [sys.executable, "-m", "coglink.edge", *args, "--config", str(config)]


def _edge_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(SOURCE_ENV)
    if extra:
        env.update(extra)
    return env


def _enroll(config: Path, token: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _edge_command(["enroll", "--token", token, "--json"], config),
        cwd=ROOT,
        env=_edge_env(),
        capture_output=True,
        text=True,
        timeout=60,
    )


def _device_file(config: Path) -> Path:
    raw = yaml.safe_load(config.read_text(encoding="utf-8"))
    return Path(str(raw["agent"]["state_dir"])) / "device.json"


def _device_identity(config: Path) -> tuple[str, str, str]:
    payload = json.loads(_device_file(config).read_text(encoding="utf-8"))
    return str(payload["device_id"]), str(payload["device_code"]), str(payload["device_secret"])


def _device_count(forward_db: Path) -> int:
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        row = conn.execute("SELECT COUNT(*) FROM principal WHERE role = 'edge'").fetchone()
        return int(row[0])
    finally:
        conn.close()


def _wait_for_ws(center: _LiveCenter, at_least: int, *, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if center.counter["ws"] >= at_least:
            return
        time.sleep(0.05)
    raise AssertionError(f"edge 未在 {timeout}s 内建立 WS 连接：{center.counter}")


def _start_edge_run(
    config: Path, *, extra_env: dict[str, str] | None = None
) -> subprocess.Popen[str]:
    return subprocess.Popen(
        _edge_command(["run"], config),
        cwd=ROOT,
        env=_edge_env(extra_env),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _stop_edge(process: subprocess.Popen[str]) -> tuple[str, str]:
    process.terminate()
    try:
        stdout, stderr = process.communicate(timeout=8)
    except subprocess.TimeoutExpired:
        process.kill()
        stdout, stderr = process.communicate(timeout=5)
    return stdout or "", stderr or ""


# ---------------------------------------------------------------- TOK-005


def test_tok_005(
    center: TestClient,
    enroll_batch: Callable[..., str],
    creds: dict[str, str],
) -> None:
    """TOK-005：注册令牌与它换来的设备口令都不能访问 `/api/v1/kb/*`。"""
    raw_token = "r6-register-token-no-kb"
    enroll_batch(raw_token=raw_token)

    denied: list[tuple[str, int]] = []
    for label, token in (("edge_token", raw_token),):
        response = center.get(KB_CURRENT_PATH, headers={"Authorization": f"Bearer {token}"})
        denied.append((label, response.status_code))
        assert response.status_code in (401, 403), response.text

    enrolled = center.post(
        ENROLL_PATH,
        json={
            "edge_token": raw_token,
            "install_id": "6f0f8f0c-3f6a-4e3b-9f2a-1b2c3d4e5f60",
            "client_version": "1.0.0",
            "rotate_identity": False,
        },
    )
    assert enrolled.status_code == 201, enrolled.text
    device_secret = str(enrolled.json()["device_secret"])
    response = center.get(KB_CURRENT_PATH, headers={"Authorization": f"Bearer {device_secret}"})
    denied.append(("device_secret", response.status_code))
    assert response.status_code in (401, 403), response.text

    # 正式 client_token 才是 200（若知识库尚无版本则是 404）；这里只证明「不是 401」。
    client_response = center.get(
        KB_CURRENT_PATH, headers={"Authorization": f"Bearer {creds['client_token']}"}
    )
    assert client_response.status_code not in (401, 403), client_response.text
    assert all(status in (401, 403) for _label, status in denied)


# ---------------------------------------------------------------- TOK-013 / 014


def test_tok_013(live_center: _LiveCenter, tmp_path: Path) -> None:
    """TOK-013：首次 enroll 一次；之后每次启动都不再发 enroll，身份三项完全一致。"""
    token = "r6-enroll-once-token"
    _insert_enroll_token(live_center.forward_db, token)
    config = _edge_config_path(tmp_path, live_center.base_url)

    first = _enroll(config, token)
    assert first.returncode == 0, first.stderr
    assert live_center.counter["enroll"] == 1
    identity = _device_identity(config)
    assert identity[0].startswith("dev-")
    assert identity[2]

    for round_number in (1, 2):
        before = live_center.counter["ws"]
        process = _start_edge_run(config)
        try:
            _wait_for_ws(live_center, before + 1)
        finally:
            stdout, stderr = _stop_edge(process)
        assert process.returncode is not None, (stdout, stderr)
        assert live_center.counter["enroll"] == 1, (
            f"第 {round_number} 次启动发了 enroll：{live_center.counter}"
        )
        assert _device_identity(config) == identity, "device_code / 连接密码必须与第一次一致"


def test_tok_014(live_center: _LiveCenter, tmp_path: Path) -> None:
    """TOK-014：重启后 device.json 未变、设备码不变、center 设备数不增加。"""
    token = "r6-enroll-stable-token"
    _insert_enroll_token(live_center.forward_db, token)
    config = _edge_config_path(tmp_path, live_center.base_url)

    first = _enroll(config, token)
    assert first.returncode == 0, first.stderr
    device_file = _device_file(config)
    before_bytes = device_file.read_bytes()
    before_mode = device_file.stat().st_mode & 0o777
    before_count = _device_count(live_center.forward_db)
    before_identity = _device_identity(config)

    for _ in range(2):
        ws_before = live_center.counter["ws"]
        process = _start_edge_run(config)
        try:
            _wait_for_ws(live_center, ws_before + 1)
        finally:
            _stop_edge(process)

        assert device_file.read_bytes() == before_bytes, "device.json 被重写了"
        assert device_file.stat().st_mode & 0o777 == before_mode == 0o600
        assert _device_identity(config) == before_identity
        assert _device_count(live_center.forward_db) == before_count, "center 设备数增加了"
        assert live_center.counter["enroll"] == 1


def test_tok_017(live_center: _LiveCenter, tmp_path: Path) -> None:
    """TOK-017：正常重启不重复 enroll；没有 device.json 时直接失败，绝不用内存值连 WS。"""
    token = "r6-enroll-no-memory-token"
    _insert_enroll_token(live_center.forward_db, token)
    config = _edge_config_path(tmp_path, live_center.base_url)

    first = _enroll(config, token)
    assert first.returncode == 0, first.stderr
    identity = _device_identity(config)

    # 正常重启：用 device.json 连 WS，enroll 计数不增加。
    ws_before = live_center.counter["ws"]
    process = _start_edge_run(config)
    try:
        _wait_for_ws(live_center, ws_before + 1)
    finally:
        _stop_edge(process)
    assert live_center.counter["enroll"] == 1

    # 删掉 device.json：即使环境变量里有完整身份，也必须在连 WS 之前失败。
    _device_file(config).unlink()
    ws_before = live_center.counter["ws"]
    completed = subprocess.run(
        _edge_command(["run"], config),
        cwd=ROOT,
        env=_edge_env(
            {
                "COGLINK_EDGE_SECRET": identity[2],
                "COGLINK_EDGE_ENTITY_ID": identity[0],
            }
        ),
        capture_output=True,
        text=True,
        timeout=30,
    )
    combined = completed.stdout + completed.stderr
    assert completed.returncode != 0, combined
    assert "device.json" in combined, combined
    assert live_center.counter["ws"] == ws_before, "没有 device.json 时不得发起 WS 连接"
    assert not _device_file(config).exists()


# ---------------------------------------------------------------- CFG-004


def _client_config(tmp_path: Path, *, client_id: str, node_id: str) -> Path:
    config = {
        "version": 1,
        "client": {"id": client_id, "name": "r6-client"},
        "center": {"ws_url": "ws://127.0.0.1:1/ws/v1/client", "api_url": "http://127.0.0.1:1"},
        "credentials": {"token_store": "inline", "token": "test-token"},
        "knowledge": {
            "node_id": node_id,
            "workspace": (tmp_path / "workspace").as_posix(),
            "state_dir": (tmp_path / "state").as_posix(),
        },
        "logging": {"level": "error", "file": (tmp_path / "log" / "client.log").as_posix()},
    }
    path = tmp_path / "client.yaml"
    path.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def test_cfg_004(tmp_path: Path) -> None:
    """CFG-004：`client.id` 与 `knowledge.node_id` 不一致时启动失败，并指出两者取值。"""
    config = _client_config(tmp_path, client_id="client-alpha", node_id="node-beta")

    completed = subprocess.run(
        [sys.executable, "-m", "coglink.client", "doctor", "--config", str(config)],
        cwd=ROOT,
        env=SOURCE_ENV,
        capture_output=True,
        text=True,
        timeout=30,
    )

    combined = completed.stdout + completed.stderr
    assert completed.returncode == 2, combined
    assert "client-alpha" in combined, combined
    assert "node-beta" in combined, combined
    assert "knowledge.node_id" in combined and "client.id" in combined, combined


# ---------------------------------------------------------------- SEC-005


@dataclass
class _TlsServer:
    port: int
    stop: threading.Event
    thread: threading.Thread
    listener: Any


def _start_self_signed(workdir: Path) -> _TlsServer:
    cert = workdir / "cert.pem"
    key = workdir / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-subj",
            "/CN=wrong.example",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile=cert, keyfile=key)

    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    listener.settimeout(0.2)
    port = int(listener.getsockname()[1])
    stop = threading.Event()

    def serve() -> None:
        while not stop.is_set():
            try:
                connection, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            try:
                with context.wrap_socket(connection, server_side=True) as tls:
                    tls.settimeout(0.2)
                    with suppress(OSError):
                        tls.recv(1024)
            except (ssl.SSLError, OSError):
                # 自签证书就是让客户端在握手阶段拒绝；服务端只需完成握手尝试。
                continue

    thread = threading.Thread(target=serve, name="r6-self-signed-tls", daemon=True)
    thread.start()
    return _TlsServer(port=port, stop=stop, thread=thread, listener=listener)


def _stop_tls(server: _TlsServer) -> None:
    server.stop.set()
    with suppress(OSError):
        server.listener.close()
    server.thread.join(timeout=5)


async def test_sec_005(tmp_path: Path) -> None:
    """SEC-005：`tls_verify: true` 时 client 与 edge 都拒绝自签证书。"""
    tls = _start_self_signed(tmp_path)
    try:
        client_config = ClientConfig.model_validate(
            {
                "version": 1,
                "client": {"id": "client-lab", "name": "lab"},
                "center": {
                    "ws_url": f"wss://127.0.0.1:{tls.port}/ws/v1/client",
                    "api_url": "http://127.0.0.1:1",
                    "tls_verify": True,
                    "connect_timeout_ms": 3000,
                },
                "credentials": {"token_store": "inline", "token": "test-token"},
                "knowledge": {
                    "node_id": "client-lab",
                    "workspace": (tmp_path / "workspace").as_posix(),
                    "state_dir": (tmp_path / "state").as_posix(),
                },
                "logging": {"level": "error", "file": (tmp_path / "log" / "c.log").as_posix()},
            }
        )
        with pytest.raises(ssl.SSLError) as info:
            await _open_socket(client_config)
        assert "CERTIFICATE_VERIFY_FAILED" in str(info.value) or "certificate verify failed" in str(
            info.value
        )

        edge_config = _edge_config_path(tmp_path, f"https://127.0.0.1:{tls.port}", tls=True)
        completed = _enroll(edge_config, "r6-tls-edge-token")
        combined = completed.stdout + completed.stderr
        assert completed.returncode == 1, combined
        assert "certificate" in combined.lower() or "ssl" in combined.lower(), combined
        assert not _device_file(edge_config).exists()
    finally:
        _stop_tls(tls)


__all__ = [
    "test_cfg_004",
    "test_sec_005",
    "test_tok_005",
    "test_tok_013",
    "test_tok_014",
    "test_tok_017",
]
