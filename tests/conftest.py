"""共享测试夹具。

`center` 是一个**真实**的 FastAPI app：库是真迁移的、身份是真 argon2id 哈希、HTTP/WS
都走真实协议栈。contract 与 integration 两个目录共用这里，避免各写一份建库逻辑。
"""

from __future__ import annotations

import hashlib
import json
import signal
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import timedelta
from functools import lru_cache
from pathlib import Path

import pytest
from starlette.testclient import TestClient, WebSocketTestSession

from coglink.center.app import create_app
from coglink.common.config import CenterConfig
from coglink.common.credentials import Secret, fingerprint_secret, hash_secret
from coglink.common.db import Database, default_migrations_dir
from coglink.common.ids import new_conn_id, new_request_id, new_ulid
from coglink.common.time import to_rfc3339, utc_now, utc_now_rfc3339

#: 夹具里的三类凭据。`BUILTIN_EDGE_TOKEN` 刻意只存在于测试中：它不是任何 principal 的
#: secret，用来验 TOK-003「内置 edge_token 不能注册 WS」与 TOK-004「client_token 不能 enroll」。
CLIENT_ID = "client-lab"
EDGE_ID = "dev-1"
CLIENT_TOKEN = "client-token-9f3c1d2e"
DEVICE_SECRET = "device-secret-71ab54cd"
BUILTIN_EDGE_TOKEN = "edge-token-builtin-batch-01"

#: P1-04c 的三个 admin 凭据。P4-01 起 token 只存加盐哈希 + prefix；
#: 夹具必须与生产口径一致，否则测的不是真实查询。
ADMIN_TOKEN = "admin-token-4c1f7a2b"
OPERATOR_TOKEN = "operator-token-9d3e5b80"
VIEWER_TOKEN = "viewer-token-2a6c4f13"

#: P4-01 的登录夹具。密码只用于测试；生产由 `coglink-center create-admin` 交互输入。
ADMIN_USERNAME = "root"
ADMIN_PASSWORD = "correct-horse-battery-staple"


@dataclass(frozen=True, slots=True)
class SeededDevice:
    """`seed_devices` 造出来的一台设备的三个标识（顺序与库里的三列一致）。"""

    device_id: str
    device_code: str
    install_id: str | None


@pytest.fixture(scope="session")
def repo_root() -> Path:
    """仓库根目录（`tests/conftest.py` 的上一级）。"""
    return Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _ws_receive_deadline(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """给 `WebSocketTestSession.receive_json` 加 8 秒硬超时。

    R2 的集成测试常要「先让测试红、再实现到绿」；实现前中心端还没下发某帧，
    `receive_json()` 会无限阻塞，把整轮 pytest 拖到被 SIGTERM（默认 /tmp 之外也一样）。
    用 `SIGALRM` 把它变成一条带路径的 `AssertionError`，红得可复现、也保护 CI。
    """
    original = WebSocketTestSession.receive_json

    def _on_alarm(signum: int, frame: object) -> None:
        raise AssertionError("等待 WS 帧超时（3s）：中心端尚未实现该下发路径")

    def wrapped(self: WebSocketTestSession, *args: object, **kwargs: object) -> object:
        previous = signal.signal(signal.SIGALRM, _on_alarm)
        signal.setitimer(signal.ITIMER_REAL, 3.0)
        try:
            return original(self, *args, **kwargs)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)

    monkeypatch.setattr(WebSocketTestSession, "receive_json", wrapped)
    yield


@lru_cache(maxsize=8)
def _hash(value: str) -> str:
    """argon2id 哈希一次即可复用：同进程内多个用例共享同一份哈希，省掉重复计算。"""
    return hash_secret(Secret(value))


def _insert_principal(database: Database, *, role: str, entity_id: str, secret: str) -> None:
    conn = database.connect()
    try:
        conn.execute(
            "INSERT INTO principal (principal_id, role, entity_id, secret_hash, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (new_ulid(), role, entity_id, _hash(secret), utc_now_rfc3339()),
        )
    finally:
        conn.close()


def center_config(
    tmp_path: Path,
    *,
    max_devices: int = 0,
    eviction: str = "evict_oldest",
    max_body_mb: int = 32,
) -> CenterConfig:
    """按 `11` §2.2 的最小必填项造配置；路径全落在 `tmp_path` 下。

    `max_devices=0` 是 `11` §2.2 的默认值（不限），配额用例传 100 才让淘汰分支可达。
    `secret_key` 是 P4-08 的启动前置条件：测试与生产一样必须显式存在，不能静默生成。
    """
    etc_dir = tmp_path / "etc"
    etc_dir.mkdir(parents=True, exist_ok=True)
    secret_key = etc_dir / "secret_key"
    if not secret_key.exists():
        secret_key.write_text("test-secret-key-4c1f7a2b\n", encoding="utf-8")
    return CenterConfig.model_validate(
        {
            "version": 1,
            "server": {"public_url": "https://coglink.test", "max_body_mb": max_body_mb},
            "storage": {
                "admin_db": (tmp_path / "admin.db").as_posix(),
                "forward_db": (tmp_path / "forward.db").as_posix(),
                "knowledge_db": (tmp_path / "knowledge.db").as_posix(),
                "blob_dir": (tmp_path / "blobs").as_posix(),
            },
            "security": {"secret_key_file": secret_key.as_posix()},
            "edge": {"max_devices": max_devices, "eviction": eviction},
            "logging": {"dir": (tmp_path / "log").as_posix()},
        }
    )


def query(forward_db: Path, sql: str, params: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
    """只读查询（测试断言用）：独立连接、不经过服务层。"""
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        return [tuple(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def execute(forward_db: Path, sql: str, params: tuple[object, ...] = ()) -> int:
    """直接改库（夹具造状态用，例如吊销批次、作废 secret）。"""
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        return conn.execute(sql, params).rowcount
    finally:
        conn.close()


@pytest.fixture
def forward_db(tmp_path: Path) -> Path:
    """建好 forward 库并落两条身份：一个控制端、一个已登记的 edge。"""
    path = tmp_path / "forward.db"
    database = Database(path=path, migrations_dir=default_migrations_dir("center_forward"))
    database.migrate()
    _insert_principal(database, role="client", entity_id=CLIENT_ID, secret=CLIENT_TOKEN)
    _insert_principal(database, role="edge", entity_id=EDGE_ID, secret=DEVICE_SECRET)
    return path


@pytest.fixture
def admin_db(tmp_path: Path) -> Path:
    """建好 admin 库并落三个 admin 凭据（admin / operator / viewer 各一枚）与登录用户。

    `admin_token.token_hash` 是 argon2id 加盐哈希，另存 `prefix`（前 8 字符）；
    校验时先按 prefix 取候选，再逐条恒定时间比对（`specs/R4-P4.md` 注 5）。
    """
    path = tmp_path / "admin.db"
    database = Database(path=path, migrations_dir=default_migrations_dir("center_admin"))
    database.migrate()
    conn = database.connect()
    try:
        conn.execute(
            "INSERT INTO admin_user (user_id, username, password_hash, role, enabled, created_at)"
            " VALUES (?, ?, ?, 'admin', 1, ?)",
            (new_ulid(), ADMIN_USERNAME, _hash(ADMIN_PASSWORD), utc_now_rfc3339()),
        )
        for name, raw, role in (
            ("fixture-admin", ADMIN_TOKEN, "admin"),
            ("fixture-operator", OPERATOR_TOKEN, "operator"),
            ("fixture-viewer", VIEWER_TOKEN, "viewer"),
        ):
            conn.execute(
                "INSERT INTO admin_token (token_id, name, token_hash, role, enabled,"
                " created_at, prefix, expires_at)"
                " VALUES (?, ?, ?, ?, 1, ?, ?, ?)",
                (
                    new_ulid(),
                    name,
                    _hash(raw),
                    role,
                    utc_now_rfc3339(),
                    raw[:8],
                    "2099-01-01T00:00:00.000Z",
                ),
            )
    finally:
        conn.close()
    return path


@pytest.fixture
def knowledge_db(tmp_path: Path) -> Path:
    """`center` 夹具使用的 knowledge 库路径。

    只返回路径、不建库：库由 `center` 的 lifespan 迁移并打开；
    需要造分发状态的用例在 app 启动后直接写这个文件。
    """
    return tmp_path / "knowledge.db"


@pytest.fixture
def admin_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {ADMIN_TOKEN}"}


@pytest.fixture
def operator_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {OPERATOR_TOKEN}"}


@pytest.fixture
def viewer_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {VIEWER_TOKEN}"}


@pytest.fixture
def center(forward_db: Path, admin_db: Path, tmp_path: Path) -> Iterator[TestClient]:
    """起一个真实 app（含 lifespan：迁移 + 单写者），用完关闭。"""
    assert forward_db.exists()
    assert admin_db.exists()
    with TestClient(create_app(center_config(tmp_path))) as client:
        yield client


@pytest.fixture
def small_body_center(forward_db: Path, admin_db: Path, tmp_path: Path) -> Iterator[TestClient]:
    """`server.max_body_mb=1` 的 app：SEC-009 不需要真的造 32MB 请求。"""
    with TestClient(create_app(center_config(tmp_path, max_body_mb=1))) as client:
        yield client


@pytest.fixture
def center_config_model(tmp_path: Path) -> CenterConfig:
    """`center_config()` 的夹具形态（供需要写 YAML 或起 https TestClient 的用例）。"""
    return center_config(tmp_path)


@pytest.fixture
def https_center(
    forward_db: Path, admin_db: Path, center_config_model: CenterConfig
) -> Iterator[TestClient]:
    """https 基址的真实 app：`Secure` cookie 在 http 基址下不会被 httpx 回传。"""
    assert forward_db.exists()
    assert admin_db.exists()
    with TestClient(create_app(center_config_model), base_url="https://coglink.test") as client:
        yield client


@pytest.fixture
def quota_center(forward_db: Path, admin_db: Path, tmp_path: Path) -> Iterator[TestClient]:
    """`edge.max_devices=100` 的 app：TOK-022/023/024a 的配额分支只在非 0 时可达。"""
    with TestClient(create_app(center_config(tmp_path, max_devices=100))) as client:
        yield client


@pytest.fixture
def https_quota_center(forward_db: Path, admin_db: Path, tmp_path: Path) -> Iterator[TestClient]:
    """`max_devices=2` 的 https app：设备页配额水位用 cookie 会话验收。"""
    with TestClient(
        create_app(center_config(tmp_path, max_devices=2)),
        base_url="https://coglink.test",
    ) as client:
        yield client


@pytest.fixture
def strict_quota_center(forward_db: Path, admin_db: Path, tmp_path: Path) -> Iterator[TestClient]:
    """`edge.eviction=reject` 的 app：配额满了就直接拒，不做淘汰（`11` §2.2 的另一个取值）。"""
    with TestClient(
        create_app(center_config(tmp_path, max_devices=100, eviction="reject"))
    ) as client:
        yield client


@pytest.fixture
def seed_devices(forward_db: Path) -> Callable[..., list[SeededDevice]]:
    """批量造已登记设备（绕过 enroll，直接落库）。

    `last_seen_days_ago=None` 表示「从未连过」——TOK-022 要用这个形状验
    `IFNULL(last_seen_at, created_at)` 排序：从未连过的僵尸必须排在真正的新机器前面。
    所有设备共用 `DEVICE_SECRET` 的 argon2id 哈希（`_hash` 有缓存），既能注册成功，
    也不会让 500 台的夹具把测试拖到分钟级。
    """

    def create(
        *,
        count: int,
        prefix: str = "seed",
        created_days_ago: float = 0,
        last_seen_days_ago: float | None = None,
        with_install_id: bool = False,
        enabled: int = 1,
    ) -> list[SeededDevice]:
        now = utc_now()
        created_at = to_rfc3339(now - timedelta(days=created_days_ago))
        last_seen = (
            None
            if last_seen_days_ago is None
            else to_rfc3339(now - timedelta(days=last_seen_days_ago))
        )
        sealed = _hash(DEVICE_SECRET)
        devices: list[SeededDevice] = []
        conn = sqlite3.connect(forward_db, isolation_level=None)
        try:
            for _ in range(count):
                device_id = f"dev-{uuid.uuid4().hex}"
                device_code = f"{prefix}-{new_ulid()[:12]}"
                install_id = str(uuid.uuid4()) if with_install_id else None
                conn.execute(
                    "INSERT INTO principal (principal_id, role, entity_id, device_code, install_id,"
                    " secret_hash, enabled, created_at, last_seen_at)"
                    " VALUES (?, 'edge', ?, ?, ?, ?, ?, ?, ?)",
                    (
                        new_ulid(),
                        device_id,
                        device_code,
                        install_id,
                        sealed,
                        enabled,
                        created_at,
                        last_seen,
                    ),
                )
                devices.append(SeededDevice(device_id, device_code, install_id))
        finally:
            conn.close()
        return devices

    return create


@pytest.fixture
def query_db() -> Callable[..., list[tuple[object, ...]]]:
    """只读查询任意库：独立连接、不经过服务层，断言的是库里的真实状态。"""

    def read(path: Path, sql: str, params: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            return [tuple(row) for row in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    return read


@pytest.fixture
def creds() -> dict[str, str]:
    """三类凭据与两个 entity_id 的字符串常量（夹具唯一的来源）。"""
    return {
        "client_id": CLIENT_ID,
        "edge_id": EDGE_ID,
        "client_token": CLIENT_TOKEN,
        "device_secret": DEVICE_SECRET,
        "edge_token": BUILTIN_EDGE_TOKEN,
        "admin_token": ADMIN_TOKEN,
    }


@pytest.fixture
def enroll_batch(forward_db: Path) -> Callable[..., str]:
    """往 `edge_enroll_token` 里插一批内置登记令牌，返回 `enroll_id`。

    `token_hash` 用生产同一个函数（`fingerprint_secret`）算：查询路径要求哈希可检索，
    夹具必须与生产口径一致，否则测的就不是真实查询。
    """

    def create(
        *,
        raw_token: str,
        max_uses: int | None = None,
        expires_at: str | None = None,
        enabled: int = 1,
        batch_label: str = "test-batch",
    ) -> str:
        enroll_id = new_ulid()
        execute(
            forward_db,
            "INSERT INTO edge_enroll_token (enroll_id, token_hash, batch_label, enabled,"
            " max_uses, used_count, expires_at, created_at) VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
            (
                enroll_id,
                fingerprint_secret(raw_token),
                batch_label,
                enabled,
                max_uses,
                expires_at,
                utc_now_rfc3339(),
            ),
        )
        return enroll_id

    return create


@pytest.fixture
def fast_secret_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    """把 enroll 里的 argon2id 换成「同样不可逆、但便宜得多」的加盐 SHA-256。

    只用于需要上百次/数十并发的用例：argon2id 在本机约 95 ms 一次、64 MiB 内存，
    50 并发会到 3 GB 峰值，跑不动也测不出这些用例真正要验的东西（限流、撞码重试）。
    被它写进 `principal.secret_hash` 的值不会被任何用例拿去 `verify_secret`。
    """

    def cheap(secret: Secret | str) -> str:
        raw = secret.reveal() if isinstance(secret, Secret) else secret
        salt = new_ulid()
        return f"cheap${salt}${hashlib.sha256(f'{salt}{raw}'.encode()).hexdigest()}"

    monkeypatch.setattr("coglink.center.forward.enroll.hash_secret", cheap)


# ------------------------------------------------------------------ P2 共用夹具

#: edge 注册时自报的能力（`11` §3.2 `capabilities_json`）。`os` / `arch` / `agent_version`
#: 按 §5 第 2 条投影进这一列，`ljb_devices` 从快照里读，不新增列、不新增协议字段。
EDGE_CAPABILITIES: tuple[str, ...] = (
    "tcp_probe",
    "os=linux",
    "arch=x86_64",
    "agent_version=1.0.0",
)


@pytest.fixture
def ws_frame() -> Callable[..., dict[str, object]]:
    """integration 用的 register 帧构造器（contract 目录另有 `register_frame`）。"""

    def build(
        *,
        role: str,
        entity_id: str,
        secret: str,
        capabilities: list[str] | None = None,
        **overrides: object,
    ) -> dict[str, object]:
        frame: dict[str, object] = {
            "type": "register",
            "request_id": new_request_id(),
            "role": role,
            "entity_id": entity_id,
            "secret": secret,
            "protocol": 1,
            "capabilities": capabilities if capabilities is not None else ["tcp_probe"],
            "client_version": "1.0.0",
        }
        frame.update(overrides)
        return frame

    return build


@pytest.fixture
def second_client(forward_db: Path) -> str:
    """TASK-011「被占用」用：第二条 `role=client` 身份，与默认控制端共享同一口令。"""
    entity_id = "client-second"
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        conn.execute(
            "INSERT INTO principal (principal_id, role, entity_id, secret_hash, created_at)"
            " VALUES (?, 'client', ?, ?, ?)",
            (new_ulid(), entity_id, _hash(CLIENT_TOKEN), utc_now_rfc3339()),
        )
    finally:
        conn.close()
    return entity_id


@pytest.fixture
def seed_edges(forward_db: Path) -> Callable[..., list[str]]:
    """额外造带 `capabilities_json` 的 edge 身份，返回 device_id 列表。

    与 `seed_devices` 的区别：这里把 `os=linux` 等自报能力写进库，供 `peers` 快照
    与 `ljb_devices` 投影（`§5` 第 2 条），且默认 `enabled=1` / `purged_at IS NULL`。
    """

    def create(*, count: int, capabilities: tuple[str, ...] = EDGE_CAPABILITIES) -> list[str]:
        device_ids: list[str] = []
        sealed = _hash(DEVICE_SECRET)
        conn = sqlite3.connect(forward_db, isolation_level=None)
        try:
            for index in range(count):
                device_id = f"dev-{uuid.uuid4().hex}"
                conn.execute(
                    "INSERT INTO principal (principal_id, role, entity_id, name, secret_hash,"
                    " enabled, capabilities_json, created_at, last_seen_at)"
                    " VALUES (?, 'edge', ?, ?, ?, 1, ?, ?, ?)",
                    (
                        new_ulid(),
                        device_id,
                        f"edge-{index}",
                        sealed,
                        json.dumps(list(capabilities)),
                        to_rfc3339(utc_now() - timedelta(days=1)),
                        utc_now_rfc3339(),
                    ),
                )
                device_ids.append(device_id)
        finally:
            conn.close()
        return device_ids

    return create


@pytest.fixture
def live_pair(
    center: TestClient,
    ws_frame: Callable[..., dict[str, object]],
    creds: dict[str, str],
) -> Iterator[tuple[WebSocketTestSession, WebSocketTestSession]]:
    """真实 client + edge 各一条连接，但**不**建立 `conn_id` 会话。

    给「会话不存在」「设备离线」这两类下发前失败用：`connected_session` 那种
    「已建好会话」的形状覆盖不到它们。
    """
    with ExitStack() as stack:
        cws = stack.enter_context(center.websocket_connect("/ws/v1/client"))
        cws.send_json(
            ws_frame(role="client", entity_id=creds["client_id"], secret=creds["client_token"])
        )
        assert cws.receive_json()["type"] == "registered"
        assert cws.receive_json()["type"] == "peers"

        ews = stack.enter_context(center.websocket_connect("/ws/v1/edge"))
        ews.send_json(
            ws_frame(role="edge", entity_id=creds["edge_id"], secret=creds["device_secret"])
        )
        assert ews.receive_json()["type"] == "registered"
        assert cws.receive_json()["type"] == "peers_update"
        yield cws, ews


@pytest.fixture
def connected_session(
    center: TestClient,
    ws_frame: Callable[..., dict[str, object]],
    creds: dict[str, str],
) -> Iterator[tuple[WebSocketTestSession, WebSocketTestSession, str]]:
    """P2-02 起：真实 client + edge 各一条连接、并已建立 `conn_id` 会话。

    返回 `(cws, ews, conn_id)`。所有中间帧（`peers` / `peers_update` /
    `connect_request` / `connect_response`）都在这里读掉并断言，测试体只需关心任务帧。
    """
    with ExitStack() as stack:
        cws = stack.enter_context(center.websocket_connect("/ws/v1/client"))
        cws.send_json(
            ws_frame(role="client", entity_id=creds["client_id"], secret=creds["client_token"])
        )
        assert cws.receive_json()["type"] == "registered"
        assert cws.receive_json()["type"] == "peers"

        ews = stack.enter_context(center.websocket_connect("/ws/v1/edge"))
        ews.send_json(
            ws_frame(role="edge", entity_id=creds["edge_id"], secret=creds["device_secret"])
        )
        assert ews.receive_json()["type"] == "registered"
        assert cws.receive_json()["type"] == "peers_update"

        conn_id = new_conn_id()
        request_id = new_request_id()
        cws.send_json(
            {
                "type": "connect_request",
                "request_id": request_id,
                "conn_id": conn_id,
                "device_id": creds["edge_id"],
                "password": creds["device_secret"],
                "purpose": "P2-02 测试",
            }
        )
        assert ews.receive_json()["type"] == "connect_request"
        ews.send_json(
            {
                "type": "connect_response",
                "request_id": request_id,
                "conn_id": conn_id,
                "ok": True,
            }
        )
        assert cws.receive_json()["ok"] is True
        yield cws, ews, conn_id
