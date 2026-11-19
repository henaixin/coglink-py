"""P5-R15：`coglink-center create-client-token` / `create-enroll-token`。

判据（`08` §四、§六）：

- 明文只打印一次，库里只存哈希；
- `create-client-token` 同时写 `forward.principal(role=client)` 与
  `knowledge.kb_node`，两处 id 相同；
- `create-enroll-token` 的 `token_hash` 能被 `verify_secret` 校验；
- 每跑一次生成一套新的，不覆盖已有行；
- client 库文件不存在时明确提示先跑 `init-config`。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import pytest
import yaml

from coglink.center.__main__ import main
from coglink.common.credentials import verify_secret
from coglink.common.db import Database, default_migrations_dir


def _write_config(tmp_path: Path) -> Path:
    """先生成完整模板，再把三个库指到临时目录（避免碰 /var/lib）。"""
    path = tmp_path / "center.yaml"
    assert main(["init-config", "--out", str(path), "--public-url", "http://127.0.0.1:8080"]) == 0
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    data = tmp_path / "data"
    raw["storage"].update(
        {
            "admin_db": str(data / "admin.db"),
            "forward_db": str(data / "forward.db"),
            "knowledge_db": str(data / "knowledge.db"),
            "blob_dir": str(data / "blobs"),
        }
    )
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return path


def _migrate(tmp_path: Path, name: str, filename: str) -> Path:
    path = tmp_path / "data" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    Database(path=path, migrations_dir=default_migrations_dir(name)).migrate()  # type: ignore[arg-type]
    return path


def _rows(path: Path, sql: str) -> list[sqlite3.Row]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_create_client_token_writes_principal_and_kb_node(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _write_config(tmp_path)
    forward = _migrate(tmp_path, "center_forward", "forward.db")
    knowledge = _migrate(tmp_path, "center_knowledge", "knowledge.db")
    capsys.readouterr()

    assert (
        main(
            [
                "create-client-token",
                "--config",
                str(config),
                "--node-name",
                "门店 A",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    token = payload["client_token"]
    assert len(token) == 43
    assert set(payload) == {"client_token", "principal_id", "node_id"}
    assert payload["principal_id"] == payload["node_id"]

    principals = _rows(forward, "SELECT * FROM principal")
    assert len(principals) == 1
    principal = principals[0]
    assert principal["role"] == "client"
    assert principal["enabled"] == 1
    assert principal["entity_id"] == payload["principal_id"]
    assert principal["name"] == "门店 A"
    assert verify_secret(principal["secret_hash"], token) is True

    nodes = _rows(knowledge, "SELECT * FROM kb_node")
    assert len(nodes) == 1
    assert nodes[0]["node_id"] == payload["node_id"]
    assert nodes[0]["name"] == "门店 A"
    assert nodes[0]["enabled"] == 1


def test_create_enroll_token_writes_verifiable_row(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _write_config(tmp_path)
    forward = _migrate(tmp_path, "center_forward", "forward.db")
    capsys.readouterr()
    expires = (date.today() + timedelta(days=7)).isoformat()

    assert (
        main(
            [
                "create-enroll-token",
                "--config",
                str(config),
                "--batch",
                "bundled",
                "--max-uses",
                "5",
                "--expires",
                expires,
                "--json",
            ]
        )
        == 0
    )
    out = capsys.readouterr()
    payload = json.loads(out.out)
    token = payload["edge_enroll_token"]
    assert token.startswith("edge_enroll-")
    assert len(token) == len("edge_enroll-") + 32

    rows = _rows(forward, "SELECT * FROM edge_enroll_token")
    assert len(rows) == 1
    row = rows[0]
    assert row["enroll_id"] == payload["enroll_id"]
    assert row["batch_label"] == "bundled"
    assert row["enabled"] == 1
    assert row["max_uses"] == 5
    assert row["used_count"] == 0
    assert row["expires_at"].startswith(expires)
    assert verify_secret(row["token_hash"], token) is True


def test_tokens_are_new_each_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = _write_config(tmp_path)
    forward = _migrate(tmp_path, "center_forward", "forward.db")
    _migrate(tmp_path, "center_knowledge", "knowledge.db")
    capsys.readouterr()

    tokens: list[str] = []
    for _ in range(2):
        assert main(["create-client-token", "--config", str(config), "--json"]) == 0
        tokens.append(json.loads(capsys.readouterr().out)["client_token"])

    assert tokens[0] != tokens[1]
    assert len(_rows(forward, "SELECT * FROM principal")) == 2

    enroll_tokens: list[str] = []
    expires = (date.today() + timedelta(days=1)).isoformat()
    for _ in range(2):
        assert (
            main(
                [
                    "create-enroll-token",
                    "--config",
                    str(config),
                    "--batch",
                    "b",
                    "--max-uses",
                    "1",
                    "--expires",
                    expires,
                    "--json",
                ]
            )
            == 0
        )
        enroll_tokens.append(json.loads(capsys.readouterr().out)["edge_enroll_token"])
    assert enroll_tokens[0] != enroll_tokens[1]
    assert len(_rows(forward, "SELECT * FROM edge_enroll_token")) == 2


def test_missing_databases_are_reported(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = _write_config(tmp_path)

    assert main(["create-client-token", "--config", str(config)]) == 2
    assert "init-config" in capsys.readouterr().err
