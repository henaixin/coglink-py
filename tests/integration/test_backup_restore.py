"""P4-08 备份恢复验收：DB-004 / DB-007 / DB-008（`specs/R4-P4.md` §2 注 11/12）。

所有用例都走真实三库、真实 CLI 与真实 ASGI/WS 栈：
- DB-004 从备份恢复后逐值比对任务、版本、审计；
- DB-007 旧机备份 → 新机恢复 → 迁移 → 测试内 WS edge 客户端用 `device_secret`
  直接注册，证明设备身份在库里、无需重新 enroll；
- DB-008 只搬三个 `.db`、新机生成自己的 `secret_key`，服务能起、设备能连，
  但旧浏览器会话因签名密钥不同而失效。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
import yaml
from starlette.testclient import TestClient

from coglink.center.__main__ import main
from coglink.center.admin.sessions import COOKIE_NAME, SESSION_SIGNATURE_COOKIE
from coglink.center.app import create_app
from coglink.common.config import CenterConfig
from coglink.common.credentials import Secret, hash_secret
from coglink.common.db import Database, default_migrations_dir
from coglink.common.ids import new_request_id, new_ulid
from coglink.common.secret_key import SecretKeyError
from coglink.common.time import utc_now_rfc3339

CLIENT_ID = "client-lab"
EDGE_ID = "dev-restore-1"
CLIENT_TOKEN = "client-token-restore-9f3c1d2e"
DEVICE_SECRET = "device-secret-restore-71ab54cd"
ADMIN_USERNAME = "root"
ADMIN_PASSWORD = "restore-password"

OLD_SECRET_KEY = "old-machine-secret-key-4c1f7a2b\n"
NEW_SECRET_KEY = "new-machine-secret-key-2a6c4f13\n"

TASK_ID = "task-restore-0001"
RELEASE_ID = "release-restore-0001"
AUDIT_ID = "audit-restore-0001"


def _make_config(root: Path, *, secret: str) -> tuple[CenterConfig, Path]:
    root.mkdir(parents=True, exist_ok=True)
    etc = root / "etc"
    etc.mkdir(parents=True, exist_ok=True)
    secret_key = etc / "secret_key"
    secret_key.write_text(secret, encoding="utf-8")
    config = CenterConfig.model_validate(
        {
            "version": 1,
            "server": {"public_url": "https://coglink.test"},
            "storage": {
                "admin_db": (root / "admin.db").as_posix(),
                "forward_db": (root / "forward.db").as_posix(),
                "knowledge_db": (root / "knowledge.db").as_posix(),
                "blob_dir": (root / "blobs").as_posix(),
            },
            "security": {"secret_key_file": secret_key.as_posix()},
            "logging": {"dir": (root / "log").as_posix()},
        }
    )
    return config, etc


def _write_yaml(config: CenterConfig, path: Path) -> Path:
    path.write_text(
        yaml.safe_dump(config.model_dump(mode="json"), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def _migrate(config: CenterConfig) -> None:
    for field, name in (
        ("admin_db", "center_admin"),
        ("forward_db", "center_forward"),
        ("knowledge_db", "center_knowledge"),
    ):
        Database(
            path=Path(getattr(config.storage, field)),
            migrations_dir=default_migrations_dir(name),  # type: ignore[arg-type]
        ).migrate()


def _seed(config: CenterConfig) -> None:
    """三个库各落一条可逐值比对的数据：任务 / 版本 / 审计。"""
    _migrate(config)
    now = utc_now_rfc3339()
    conn = _connect(Path(config.storage.forward_db))
    try:
        conn.execute(
            "INSERT INTO principal (principal_id, role, entity_id, secret_hash, created_at)"
            " VALUES (?, 'client', ?, ?, ?)",
            (new_ulid(), CLIENT_ID, hash_secret(Secret(CLIENT_TOKEN)), now),
        )
        conn.execute(
            "INSERT INTO principal (principal_id, role, entity_id, device_code, secret_hash,"
            " enabled, created_at, last_seen_at) VALUES (?, 'edge', ?, ?, ?, 1, ?, ?)",
            (
                new_ulid(),
                EDGE_ID,
                "edge-code-restore",
                hash_secret(Secret(DEVICE_SECRET)),
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO task (task_id, request_id, client_id, device_id, conn_id, action,"
            " params_redacted_json, params_md5, status, outcome, created_at, expires_at)"
            " VALUES (?, 'req-restore-1', ?, ?, 'conn-restore-1', 'tcp_probe', '{}',"
            " '0' * 32, 'succeeded', 'succeeded', ?, ?)",
            (TASK_ID, CLIENT_ID, EDGE_ID, now, now),
        )
    finally:
        conn.close()

    conn = _connect(Path(config.storage.admin_db))
    try:
        conn.execute(
            "INSERT INTO admin_user (user_id, username, password_hash, role, enabled, created_at)"
            " VALUES (?, ?, ?, 'admin', 1, ?)",
            (new_ulid(), ADMIN_USERNAME, hash_secret(Secret(ADMIN_PASSWORD)), now),
        )
        conn.execute(
            "INSERT INTO admin_audit (audit_id, actor_type, actor_id, action, resource_type,"
            " resource_id, request_id, ip, result, detail_json, created_at)"
            " VALUES (?, 'user', ?, 'admin.kb.release', 'kb_release', ?, 'req-restore-2',"
            " '127.0.0.1', 'ok', '{\"reason\":\"restore-test\"}', ?)",
            (AUDIT_ID, ADMIN_USERNAME, RELEASE_ID, now),
        )
    finally:
        conn.close()

    conn = _connect(Path(config.storage.knowledge_db))
    try:
        conn.execute(
            "INSERT INTO kb_release (release_id, major, minor, version, base_version, summary,"
            " manifest_md5, created_by, created_at) VALUES (?, 1, 0, 'V1.0', NULL,"
            " 'restore', 'd41d8cd98f00b204e9800998ecf8427e', ?, ?)",
            (RELEASE_ID, ADMIN_USERNAME, now),
        )
    finally:
        conn.close()


def _rows(path: Path, sql: str, params: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        return [tuple(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _schema_version(path: Path) -> int:
    return int(str(_rows(path, "SELECT value FROM schema_meta WHERE key='schema_version'")[0][0]))


def _backup(config: CenterConfig, etc: Path, out: Path, config_path: Path) -> Path:
    _write_yaml(config, config_path)
    assert main(["backup", str(out), "--config", str(config_path), "--etc-dir", str(etc)]) == 0, (
        "backup CLI 失败"
    )
    archives = sorted(out.glob("*.tar.gz"))
    assert len(archives) == 1, archives
    return archives[0]


# ------------------------------------------------------------------ DB-004


def test_db_004(tmp_path: Path) -> None:
    """从备份恢复：三库可打开，任务、版本、审计逐值一致。"""
    old, old_etc = _make_config(tmp_path / "old", secret=OLD_SECRET_KEY)
    _seed(old)
    archive = _backup(old, old_etc, tmp_path / "backups", tmp_path / "old.yaml")

    new, new_etc = _make_config(tmp_path / "new", secret=NEW_SECRET_KEY)
    new_yaml = _write_yaml(new, tmp_path / "new.yaml")
    assert (
        main(["restore", str(archive), "--config", str(new_yaml), "--etc-dir", str(new_etc)]) == 0
    ), "restore CLI 失败"

    # 迁移是幂等的；恢复后版本必须与备份一致。
    _migrate(new)
    for old_field, new_field in (
        ("admin_db", "admin_db"),
        ("forward_db", "forward_db"),
        ("knowledge_db", "knowledge_db"),
    ):
        old_path = Path(getattr(old.storage, old_field))
        new_path = Path(getattr(new.storage, new_field))
        assert _schema_version(new_path) == _schema_version(old_path)
        # 三库都能真实打开并读到表。
        assert _rows(new_path, "SELECT COUNT(*) FROM schema_meta")[0][0] == 1

    assert _rows(
        Path(new.storage.forward_db),
        "SELECT task_id, status, outcome, device_id FROM task WHERE task_id = ?",
        (TASK_ID,),
    ) == [(TASK_ID, "succeeded", "succeeded", EDGE_ID)]
    assert _rows(
        Path(new.storage.knowledge_db),
        "SELECT release_id, version, summary FROM kb_release WHERE release_id = ?",
        (RELEASE_ID,),
    ) == [(RELEASE_ID, "V1.0", "restore")]
    assert _rows(
        Path(new.storage.admin_db),
        "SELECT audit_id, action, result FROM admin_audit WHERE audit_id = ?",
        (AUDIT_ID,),
    ) == [(AUDIT_ID, "admin.kb.release", "ok")]

    # `/etc/coglink` 随归档回来：旧 secret_key 被恢复到新目录。
    assert (new_etc / "secret_key").read_text(encoding="utf-8") == OLD_SECRET_KEY


def test_restore_rejects_corrupt_archive_and_keeps_old_db(tmp_path: Path) -> None:
    """校验失败时旧库仍在：归档里的库被截断，restore 必须整体拒绝。"""
    config, etc = _make_config(tmp_path / "live", secret=OLD_SECRET_KEY)
    _seed(config)
    archive = _backup(config, etc, tmp_path / "backups", tmp_path / "config.yaml")

    # 篡改归档里的 forward.db，同时保留原清单版本。
    import tarfile

    broken = tmp_path / "broken.tar.gz"
    with tarfile.open(archive, "r:gz") as src, tarfile.open(broken, "w:gz") as dst:
        for member in src.getmembers():
            extracted = src.extractfile(member)
            if member.name.endswith("databases/forward.db"):
                assert extracted is not None
                data = extracted.read()
                new_member = tarfile.TarInfo(member.name)
                new_member.size = 16
                import io

                dst.addfile(new_member, io.BytesIO(data[:16]))
            else:
                dst.addfile(member, extracted)

    before = _rows(
        Path(config.storage.forward_db), "SELECT COUNT(*) FROM task WHERE task_id = ?", (TASK_ID,)
    )
    assert main(["restore", str(broken), "--config", str(tmp_path / "config.yaml")]) == 1
    after = _rows(
        Path(config.storage.forward_db), "SELECT COUNT(*) FROM task WHERE task_id = ?", (TASK_ID,)
    )
    assert before == after == [(1,)]


# ------------------------------------------------------------------ DB-007


def test_db_007(tmp_path: Path) -> None:
    """旧机备份 → 新机恢复并迁移：设备用原 `device_secret` 直接连上，无需 enroll。"""
    old, old_etc = _make_config(tmp_path / "old", secret=OLD_SECRET_KEY)
    _seed(old)
    archive = _backup(old, old_etc, tmp_path / "backups", tmp_path / "old.yaml")

    new, new_etc = _make_config(tmp_path / "new", secret=NEW_SECRET_KEY)
    new_yaml = _write_yaml(new, tmp_path / "new.yaml")
    assert (
        main(["restore", str(archive), "--config", str(new_yaml), "--etc-dir", str(new_etc)]) == 0
    )
    _migrate(new)

    # 测试内 WS edge 客户端：`device_secret` 认证已落地，不等 R5 打包产物（注 12）。
    with TestClient(create_app(new)) as client:
        with client.websocket_connect("/ws/v1/edge") as edge:
            edge.send_json(
                {
                    "type": "register",
                    "request_id": new_request_id(),
                    "role": "edge",
                    "entity_id": EDGE_ID,
                    "secret": DEVICE_SECRET,
                    "protocol": 1,
                    "capabilities": ["tcp_probe"],
                    "client_version": "1.0.0",
                }
            )
            registered = edge.receive_json()
            assert registered["type"] == "registered"
            assert registered["ok"] is True

        # `client_token` 照常有效。
        with client.websocket_connect("/ws/v1/client") as control:
            control.send_json(
                {
                    "type": "register",
                    "request_id": new_request_id(),
                    "role": "client",
                    "entity_id": CLIENT_ID,
                    "secret": CLIENT_TOKEN,
                    "protocol": 1,
                    "capabilities": ["exec"],
                    "client_version": "1.0.0",
                }
            )
            assert control.receive_json()["type"] == "registered"
            assert control.receive_json()["type"] == "peers"

    for field in ("admin_db", "forward_db", "knowledge_db"):
        assert _schema_version(Path(getattr(new.storage, field))) == _schema_version(
            Path(getattr(old.storage, field))
        )


# ------------------------------------------------------------------ DB-008


def _copy_db(source: Path, destination: Path) -> None:
    """模拟「只搬三个 `.db`」：用 SQLite backup 得到一个自洽的库文件。"""
    destination.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(source, isolation_level=None)
    dst = sqlite3.connect(destination, isolation_level=None)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def test_db_008(tmp_path: Path) -> None:
    """只搬三个 `.db`：服务能起、设备能连，旧浏览器会话因新 secret_key 失效。"""
    old, _old_etc = _make_config(tmp_path / "old", secret=OLD_SECRET_KEY)
    _seed(old)

    with TestClient(create_app(old), base_url="https://coglink.test") as old_client:
        login = old_client.post(
            "/api/v1/admin/session",
            json={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD},
        )
        assert login.status_code == 200, login.text
        old_session = old_client.cookies.get(COOKIE_NAME)
        old_signature = old_client.cookies.get(SESSION_SIGNATURE_COOKIE)
        assert old_session and old_signature

    # 新机：只搬三个库，`/etc/coglink` 用自己的新密钥（不是旧机的）。
    new, _new_etc = _make_config(tmp_path / "new", secret=NEW_SECRET_KEY)
    for field in ("admin_db", "forward_db", "knowledge_db"):
        _copy_db(Path(getattr(old.storage, field)), Path(getattr(new.storage, field)))

    with TestClient(create_app(new), base_url="https://coglink.test") as new_client:
        new_client.cookies.set(COOKIE_NAME, old_session, domain="coglink.test", path="/")
        new_client.cookies.set(
            SESSION_SIGNATURE_COOKIE, old_signature, domain="coglink.test", path="/"
        )
        session_check = new_client.get("/api/v1/admin/me")
        assert session_check.status_code == 401, "旧浏览器会话必须因签名密钥不同而失效"

        with new_client.websocket_connect("/ws/v1/edge") as edge:
            edge.send_json(
                {
                    "type": "register",
                    "request_id": new_request_id(),
                    "role": "edge",
                    "entity_id": EDGE_ID,
                    "secret": DEVICE_SECRET,
                    "protocol": 1,
                    "capabilities": ["tcp_probe"],
                    "client_version": "1.0.0",
                }
            )
            registered = edge.receive_json()
            assert registered["type"] == "registered"
            assert registered["ok"] is True, "设备身份在 forward.db 里，换机不应要求重新 enroll"


# ------------------------------------------------------- 启动前置条件（注 11）


def test_missing_secret_key_fails_startup_with_clear_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _ = _make_config(tmp_path, secret=OLD_SECRET_KEY)
    Path(config.security.secret_key_file).unlink()

    with pytest.raises(SecretKeyError) as exc:
        create_app(config)
    message = str(exc.value)
    assert "secret_key" in message
    assert "文件不存在" in message
    assert "不会自动生成新密钥" in message

    config_path = _write_yaml(config, tmp_path / "missing-key.yaml")
    assert main(["serve", "--config", str(config_path)]) == 2
    captured = capsys.readouterr()
    assert "secret_key" in captured.err
    assert "不会自动生成新密钥" in captured.err
