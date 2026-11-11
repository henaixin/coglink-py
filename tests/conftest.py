"""共享测试夹具。

`center` 是一个**真实**的 FastAPI app：库是真迁移的、身份是真 argon2id 哈希、HTTP/WS
都走真实协议栈。contract 与 integration 两个目录共用这里，避免各写一份建库逻辑。
"""

from __future__ import annotations

import hashlib
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import timedelta
from functools import lru_cache
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from coglink.center.app import create_app
from coglink.common.config import CenterConfig
from coglink.common.credentials import Secret, fingerprint_secret, hash_secret
from coglink.common.db import Database, default_migrations_dir
from coglink.common.ids import new_ulid
from coglink.common.time import to_rfc3339, utc_now, utc_now_rfc3339

#: 夹具里的三类凭据。`BUILTIN_EDGE_TOKEN` 刻意只存在于测试中：它不是任何 principal 的
#: secret，用来验 TOK-003「内置 edge_token 不能注册 WS」与 TOK-004「client_token 不能 enroll」。
CLIENT_ID = "client-lab"
EDGE_ID = "dev-1"
CLIENT_TOKEN = "client-token-9f3c1d2e"
DEVICE_SECRET = "device-secret-71ab54cd"
BUILTIN_EDGE_TOKEN = "edge-token-builtin-batch-01"

#: P1-04c 的三个 admin 凭据。签发链路属 R4，本轮按 `specs/R1-P0P1.md` §1 的口径
#: 「测试用夹具直接落库造 admin token」，只验「读 admin_token 校验角色」这一层。
ADMIN_TOKEN = "admin-token-4c1f7a2b"
OPERATOR_TOKEN = "operator-token-9d3e5b80"
VIEWER_TOKEN = "viewer-token-2a6c4f13"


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
    tmp_path: Path, *, max_devices: int = 0, eviction: str = "evict_oldest"
) -> CenterConfig:
    """按 `11` §2.2 的最小必填项造配置；路径全落在 `tmp_path` 下。

    `max_devices=0` 是 `11` §2.2 的默认值（不限），配额用例传 100 才让淘汰分支可达。
    """
    return CenterConfig.model_validate(
        {
            "version": 1,
            "server": {"public_url": "https://coglink.test"},
            "storage": {
                "admin_db": (tmp_path / "admin.db").as_posix(),
                "forward_db": (tmp_path / "forward.db").as_posix(),
                "knowledge_db": (tmp_path / "knowledge.db").as_posix(),
                "blob_dir": (tmp_path / "blobs").as_posix(),
            },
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
    """建好 admin 库并落三个 admin 凭据（admin / operator / viewer 各一枚）。

    `admin_token.token_hash` 与 enroll 批次同口径：无盐 SHA-256（`fingerprint_secret`），
    因为校验时必须按值查得到；不可逆性由 token 本身 32 字节随机保证。
    """
    path = tmp_path / "admin.db"
    database = Database(path=path, migrations_dir=default_migrations_dir("center_admin"))
    database.migrate()
    conn = database.connect()
    try:
        for name, raw, role in (
            ("fixture-admin", ADMIN_TOKEN, "admin"),
            ("fixture-operator", OPERATOR_TOKEN, "operator"),
            ("fixture-viewer", VIEWER_TOKEN, "viewer"),
        ):
            conn.execute(
                "INSERT INTO admin_token (token_id, name, token_hash, role, enabled, created_at)"
                " VALUES (?, ?, ?, ?, 1, ?)",
                (new_ulid(), name, fingerprint_secret(raw), role, utc_now_rfc3339()),
            )
    finally:
        conn.close()
    return path


@pytest.fixture
def admin_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {ADMIN_TOKEN}"}


@pytest.fixture
def operator_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {OPERATOR_TOKEN}"}


@pytest.fixture
def center(forward_db: Path, admin_db: Path, tmp_path: Path) -> Iterator[TestClient]:
    """起一个真实 app（含 lifespan：迁移 + 单写者），用完关闭。"""
    assert forward_db.exists()
    assert admin_db.exists()
    with TestClient(create_app(center_config(tmp_path))) as client:
        yield client


@pytest.fixture
def quota_center(forward_db: Path, admin_db: Path, tmp_path: Path) -> Iterator[TestClient]:
    """`edge.max_devices=100` 的 app：TOK-022/023/024a 的配额分支只在非 0 时可达。"""
    with TestClient(create_app(center_config(tmp_path, max_devices=100))) as client:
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
