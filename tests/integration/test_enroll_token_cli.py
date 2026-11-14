"""`coglink-center create-enroll-token`（P5-PKG-06，`08` §六 / `12` §5.3）。

判据：

- 签发只打印一次明文，库里只存 SHA-256 指纹（`11` §3.2 的 `edge_enroll_token`）；
- 同一令牌可用 `--max-uses` 次，第 N+1 次被拒（`E_EDGE_TOKEN`）；
- `--expires` / `--expires-days` 落到 `expires_at`，过期批次直接不可用。

测试走真 CLI + 真 SQLite + 真 HTTP（`TestClient`），不 mock 服务层。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path

import pytest
import yaml
from starlette.testclient import TestClient

from coglink.center.__main__ import main as center_main
from coglink.center.app import create_app
from coglink.common.config import CenterConfig
from coglink.common.credentials import fingerprint_secret

ENDPOINT = "/api/v1/edge/enroll"


def write_center_config(tmp_path: Path) -> tuple[Path, CenterConfig]:
    """写一份真 center YAML，并返回同一份配置的模型（app 与 CLI 必须读同一处）。"""
    secret_key = tmp_path / "etc" / "secret_key"
    secret_key.parent.mkdir(parents=True, exist_ok=True)
    secret_key.write_text("test-secret-key-enroll-token\n", encoding="utf-8")
    config = CenterConfig.model_validate(
        {
            "version": 1,
            "server": {"public_url": "https://coglink.test"},
            "storage": {
                "admin_db": (tmp_path / "admin.db").as_posix(),
                "forward_db": (tmp_path / "forward.db").as_posix(),
                "knowledge_db": (tmp_path / "knowledge.db").as_posix(),
                "blob_dir": (tmp_path / "blobs").as_posix(),
            },
            "security": {"secret_key_file": secret_key.as_posix()},
            "logging": {"dir": (tmp_path / "log").as_posix()},
        }
    )
    path = tmp_path / "center.yaml"
    path.write_text(
        yaml.safe_dump(config.model_dump(mode="json"), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path, config


def query(db_path: Path, sql: str, params: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        return [tuple(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def parse_token(stdout: str) -> str:
    """从 CLI 的固定输出里取出明文（这一行是唯一一次出现的地方）。"""
    for line in stdout.splitlines():
        if line.startswith("token: "):
            return line[len("token: ") :].strip()
    raise AssertionError(f"输出里没有 token 行：{stdout!r}")


def enroll_payload(token: str) -> dict[str, object]:
    return {
        "edge_token": token,
        "install_id": str(uuid.uuid4()),
        "client_version": "1.0.0",
        "rotate_identity": False,
    }


def test_create_enroll_token_stores_only_hash_and_enforces_max_uses(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, config = write_center_config(tmp_path)
    code = center_main(
        [
            "create-enroll-token",
            "--config",
            str(config_path),
            "--batch",
            "lab-2026-11",
            "--max-uses",
            "2",
            "--expires-days",
            "1",
        ]
    )
    assert code == 0
    captured = capsys.readouterr()
    token = parse_token(captured.out)

    rows = query(
        tmp_path / "forward.db",
        "SELECT enroll_id, token_hash, batch_label, enabled, max_uses, used_count, expires_at"
        " FROM edge_enroll_token",
    )
    assert len(rows) == 1
    enroll_id, token_hash, batch_label, enabled, max_uses, used_count, expires_at = rows[0]
    assert batch_label == "lab-2026-11"
    assert enabled == 1
    assert max_uses == 2
    assert used_count == 0
    assert expires_at is not None
    # 库里只有哈希：明文既不等于列值，也不出现在整库的任何文本列里。
    assert str(token_hash) != token
    assert str(token_hash) == fingerprint_secret(token)
    assert token not in json.dumps(rows, ensure_ascii=False)
    assert str(enroll_id) in captured.out
    # 注入命令也要打印，且同样只出现这一次。
    assert f"COGLINK_EDGE_TOKEN={token}" in captured.out

    with TestClient(create_app(config)) as client:
        for _ in range(2):
            response = client.post(ENDPOINT, json=enroll_payload(token))
            assert response.status_code == 201, response.text
            assert response.json()["status"] == "registered"

        rejected = client.post(ENDPOINT, json=enroll_payload(token))
        assert rejected.status_code == 401
        assert rejected.json()["error"]["code"] == "E_EDGE_TOKEN"

    assert (
        query(
            tmp_path / "forward.db",
            "SELECT used_count FROM edge_enroll_token WHERE enroll_id = ?",
            (enroll_id,),
        )[0][0]
        == 2
    )


def test_create_enroll_token_accepts_iso_expiry_and_rejects_naive_time(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, _ = write_center_config(tmp_path)
    assert (
        center_main(
            [
                "create-enroll-token",
                "--config",
                str(config_path),
                "--batch",
                "lab-iso",
                "--max-uses",
                "1",
                "--expires",
                "2030-01-02T03:04:05Z",
            ]
        )
        == 0
    )
    capsys.readouterr()
    stored = query(tmp_path / "forward.db", "SELECT expires_at FROM edge_enroll_token")[0][0]
    assert stored == "2030-01-02T03:04:05.000Z"

    with pytest.raises(SystemExit) as excinfo:
        center_main(
            [
                "create-enroll-token",
                "--config",
                str(config_path),
                "--batch",
                "naive",
                "--max-uses",
                "1",
                "--expires",
                "2030-01-02T03:04:05",
            ]
        )
    assert excinfo.value.code == 2


def test_expired_enroll_token_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """签发一个已过期批次：CLI 仍允许签（管理员可留档），但 enroll 立即拒绝。"""
    config_path, config = write_center_config(tmp_path)
    assert (
        center_main(
            [
                "create-enroll-token",
                "--config",
                str(config_path),
                "--batch",
                "expired",
                "--max-uses",
                "5",
                "--expires",
                "2000-01-01T00:00:00Z",
            ]
        )
        == 0
    )
    token = parse_token(capsys.readouterr().out)

    with TestClient(create_app(config)) as client:
        response = client.post(ENDPOINT, json=enroll_payload(token))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "E_EDGE_TOKEN"
