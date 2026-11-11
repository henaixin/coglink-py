"""TOK-018a：`device_secret` 只允许在 enroll 201 响应里出现一次。

判据原文（`10` §9.1 TOK-018）：「只出现一次（enroll 201 响应），其余接口、审计、页面、
`status` 输出 0 命中」。按 `specs/R1-P0P1.md` §2 注（评审 R-1），本轮只判中心侧分句：
201 唯一出现 + 其余接口/审计 0 命中；页面与 `status` 输出属 R5，不在本轮。

「0 命中」是逐字节扫盘得出的，不是看代码猜的：`forward.db` 与其 WAL 都在扫描范围内。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable
from pathlib import Path

from starlette.testclient import TestClient

ENDPOINT = "/api/v1/edge/enroll"


def _files_containing(root: Path, needle: str) -> list[str]:
    """扫 `root` 下所有文件（含 `-wal`/`-shm`）的原始字节，返回命中路径。"""
    target = needle.encode("utf-8")
    hits: list[str] = []
    for path in sorted(root.rglob("*")):
        if path.is_file() and target in path.read_bytes():
            hits.append(str(path.name))
    return hits


def _payload(edge_token: str, *, install_id: str) -> dict[str, object]:
    return {
        "edge_token": edge_token,
        "install_id": install_id,
        "client_version": "1.0.0",
        "rotate_identity": False,
    }


def test_tok_018a(
    center: TestClient,
    creds: dict[str, str],
    enroll_batch: Callable[..., str],
    tmp_path: Path,
    forward_db: Path,
) -> None:
    enroll_batch(raw_token=creds["edge_token"])
    install_id = str(uuid.uuid4())

    created = center.post(ENDPOINT, json=_payload(creds["edge_token"], install_id=install_id))
    assert created.status_code == 201
    secret = str(created.json()["device_secret"])

    # 1) 201 响应体里出现且仅出现一次
    assert created.text.count(secret) == 1, "201 响应里必须恰好出现一次"
    # 2) 响应头 0 命中
    headers = json.dumps(dict(created.headers), ensure_ascii=False)
    assert secret not in headers
    # 3) 落盘 0 命中（主库 + WAL + SHM 全扫）
    assert _files_containing(tmp_path, secret) == [], "明文 device_secret 不得写进任何文件"

    # 4) 幂等重试：新密码同样只在该响应出现一次，旧密码仍 0 命中
    again = center.post(ENDPOINT, json=_payload(creds["edge_token"], install_id=install_id))
    assert again.status_code == 200
    rotated = str(again.json()["device_secret"])
    assert rotated != secret, "重试必须轮换密码，否则丢了响应的设备无法自愈"
    assert again.text.count(rotated) == 1
    assert secret not in again.text
    assert _files_containing(tmp_path, secret) == []
    assert _files_containing(tmp_path, rotated) == []

    # 5) 错误响应 0 命中
    rejected = center.post(ENDPOINT, json=_payload("wrong-token", install_id=str(uuid.uuid4())))
    assert rejected.status_code == 401
    assert secret not in rejected.text
    assert rotated not in rejected.text

    # 6) 审计表里只有哈希与设备码，没有密码
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        rows = conn.execute("SELECT * FROM edge_enroll_event").fetchall()
    finally:
        conn.close()
    assert rows, "enroll 必须留痕（`05` §3.1）"
    dumped = json.dumps([list(row) for row in rows], ensure_ascii=False, default=str)
    assert secret not in dumped
    assert rotated not in dumped
