"""P3-04：`/api/v1/kb/*` 同步 API 的 HTTP 契约。

7 条路由的正常与错误路径；鉴权统一用 `client_token`（与 WS 注册同一个值）。
bundle 本批固定 full 模式（`specs/R3-P3.md` 的 P3-05 才做 delta 与降级）。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import sqlite3
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from coglink.center.app import create_app
from coglink.center.knowledge.draft import DraftService
from coglink.center.knowledge.release import ReleaseService
from coglink.common.config import CenterConfig, load_client_config
from coglink.common.credentials import hash_secret
from coglink.common.db import Database, SingleWriter, default_migrations_dir
from coglink.common.time import utc_now_rfc3339


async def _seed_knowledge(path: Path) -> None:
    database = Database(path=path, migrations_dir=default_migrations_dir("center_knowledge"))
    database.migrate()
    writer = SingleWriter(database, name="kb-api-seed")
    await writer.start()
    try:
        release = ReleaseService(writer)
        draft = DraftService(writer, release)
        await draft.put_file(
            path="知识库/网络/板卡.md",
            content=b"# board\n",
            expected_revision=1,
            updated_by="fixture-admin",
        )
        await draft.put_file(
            path="docs/a.md",
            content=b"# a\n",
            expected_revision=2,
            updated_by="fixture-admin",
        )
        await release.publish(summary="V1.0", created_by="fixture-admin")
    finally:
        await writer.close()


def _center_config(tmp_path: Path, *, compat_scan: bool = False) -> CenterConfig:
    secret_key = tmp_path / "etc" / "secret_key"
    secret_key.parent.mkdir(parents=True, exist_ok=True)
    secret_key.write_text("test-secret-key\n", encoding="utf-8")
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
            "security": {"secret_key_file": secret_key.as_posix()},
            "knowledge": {"compat_client_scan": compat_scan},
            "logging": {"dir": (tmp_path / "log").as_posix()},
        }
    )


@pytest.fixture
def seeded_knowledge(tmp_path: Path) -> Path:
    path = tmp_path / "knowledge.db"
    asyncio.run(_seed_knowledge(path))
    return path


@pytest.fixture
def kb_center(
    seeded_knowledge: Path,
    forward_db: Path,
    admin_db: Path,
    tmp_path: Path,
) -> Iterator[TestClient]:
    assert seeded_knowledge.exists()
    assert forward_db.exists()
    assert admin_db.exists()
    config: CenterConfig = _center_config(tmp_path)
    with TestClient(create_app(config)) as client:
        yield client


@pytest.fixture
def empty_kb_center(forward_db: Path, admin_db: Path, tmp_path: Path) -> Iterator[TestClient]:
    with TestClient(create_app(_center_config(tmp_path))) as client:
        yield client


@pytest.fixture
def compat_kb_center(
    seeded_knowledge: Path, forward_db: Path, admin_db: Path, tmp_path: Path
) -> Iterator[TestClient]:
    assert seeded_knowledge.exists()
    with TestClient(create_app(_center_config(tmp_path, compat_scan=True))) as client:
        yield client


@pytest.fixture
def client_headers(creds: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {creds['client_token']}"}


def _zip_entries(payload: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def test_current_returns_latest_release(
    kb_center: TestClient, client_headers: dict[str, str]
) -> None:
    response = kb_center.get("/api/v1/kb/releases/current", headers=client_headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["version"] == "V1.0"
    assert body["file_count"] == 2
    assert body["size"] == len(b"# board\n") + len(b"# a\n")
    assert body["min_client_major"] == 1
    assert body["manifest_md5"]
    assert body["published_at"]
    assert response.headers["X-Request-ID"]


def test_current_rejects_missing_or_wrong_credential(
    kb_center: TestClient, creds: dict[str, str]
) -> None:
    missing = kb_center.get("/api/v1/kb/releases/current")
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "E_AUTH_UNAUTHORIZED"

    wrong = kb_center.get(
        "/api/v1/kb/releases/current",
        headers={"Authorization": f"Bearer {creds['edge_token']}"},
    )
    assert wrong.status_code == 401
    assert wrong.json()["error"]["code"] == "E_AUTH_UNAUTHORIZED"


def test_manifest_full_delta_and_missing_version(
    kb_center: TestClient, client_headers: dict[str, str]
) -> None:
    full = kb_center.get("/api/v1/kb/releases/V1.0/manifest", headers=client_headers)
    assert full.status_code == 200, full.text
    body = full.json()
    assert body["mode"] == "full"
    assert body["version"] == "V1.0"
    assert [item["path"] for item in body["files"]] == ["docs/a.md", "知识库/网络/板卡.md"]
    assert body["file_count"] == 2

    delta = kb_center.get("/api/v1/kb/releases/V1.0/manifest?from=V1.0", headers=client_headers)
    assert delta.status_code == 200, delta.text
    payload = delta.json()
    assert payload["mode"] == "delta"
    assert payload["from_version"] == "V1.0"
    assert payload["to_version"] == "V1.0"
    assert payload["changes"] == []

    unavailable = kb_center.get(
        "/api/v1/kb/releases/V1.0/manifest?from=V9.9", headers=client_headers
    )
    assert unavailable.status_code == 200, unavailable.text
    fallback = unavailable.json()
    assert fallback["mode"] == "full"
    assert fallback["reason"] == "base_unavailable"
    assert fallback["file_count"] == 2

    missing = kb_center.get("/api/v1/kb/releases/V9.9/manifest", headers=client_headers)
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "E_KB_VERSION_NOT_FOUND"


def test_bundle_is_full_zip_and_applied_requires_matching_download(
    kb_center: TestClient, client_headers: dict[str, str], creds: dict[str, str]
) -> None:
    response = kb_center.get("/api/v1/kb/releases/V1.0/bundle", headers=client_headers)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/zip"

    entries = _zip_entries(response.content)
    assert set(entries) == {
        "manifest.json",
        "changes.json",
        "files/docs/a.md",
        "files/知识库/网络/板卡.md",
    }
    manifest = json.loads(entries["manifest.json"])
    assert manifest["version"] == "V1.0"
    assert manifest["manifest_md5"]
    changes = json.loads(entries["changes.json"])
    assert changes["mode"] == "full"
    assert changes["to_version"] == "V1.0"
    assert len(changes["changes"]) == 2
    assert entries["files/docs/a.md"] == b"# a\n"
    assert entries["files/知识库/网络/板卡.md"] == b"# board\n"

    before = kb_center.post(
        f"/api/v1/kb/nodes/{creds['client_id']}/applied",
        headers=client_headers,
        json={"version": "V9.9"},
    )
    assert before.status_code == 409
    assert before.json()["error"]["code"] == "E_CONFLICT"

    applied = kb_center.post(
        f"/api/v1/kb/nodes/{creds['client_id']}/applied",
        headers=client_headers,
        json={"version": "V1.0"},
    )
    assert applied.status_code == 200, applied.text
    body = applied.json()
    assert body["node_id"] == creds["client_id"]
    assert body["applied_version"] == "V1.0"
    assert body["last_sync_at"]

    # 重复上报同版本幂等：结果一致，不产生第二个 applied 版本。
    again = kb_center.post(
        f"/api/v1/kb/nodes/{creds['client_id']}/applied",
        headers=client_headers,
        json={"version": "V1.0"},
    )
    assert again.status_code == 200, again.text
    assert again.json()["applied_version"] == "V1.0"


def test_applied_without_download_record_is_rejected(
    kb_center: TestClient, client_headers: dict[str, str], creds: dict[str, str]
) -> None:
    response = kb_center.post(
        f"/api/v1/kb/nodes/{creds['client_id']}/applied",
        headers=client_headers,
        json={"version": "V1.0"},
    )
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "E_CONFLICT"
    assert error["details"]["reason"] == "no_download_record"


def test_applied_rejects_wrong_node_or_credential(
    kb_center: TestClient, client_headers: dict[str, str], creds: dict[str, str]
) -> None:
    no_token = kb_center.post(
        f"/api/v1/kb/nodes/{creds['client_id']}/applied", json={"version": "V1.0"}
    )
    assert no_token.status_code == 401

    wrong_node = kb_center.post(
        "/api/v1/kb/nodes/other-node/applied",
        headers=client_headers,
        json={"version": "V1.0"},
    )
    assert wrong_node.status_code == 401
    assert wrong_node.json()["error"]["code"] == "E_AUTH_UNAUTHORIZED"


def test_node_scoped_endpoints_accept_the_configured_client_identity(
    kb_center: TestClient, tmp_path: Path, creds: dict[str, str]
) -> None:
    """真配置 + 真 HTTP：同一 token 打所有 node-scoped 端点都必须成功。

    回归的是验收里那组「current/submissions 200，但 nodes/{id}/status、applied、
    POST submissions 全 401」：根因是 `knowledge.node_id` 与 `client.id` 不是同一个
    principal entity_id。这里从**真实 client.yaml** 读配置，node_id 只从
    `config.knowledge.node_id` 取，不手写常量，确保配置、WS 身份与 HTTP 作用域同源。
    """
    config_path = tmp_path / "client.yaml"
    config_path.write_text(
        "\n".join(
            [
                "version: 1",
                "client:",
                f'  id: "{creds["client_id"]}"',
                '  name: "contract-client"',
                "center:",
                '  ws_url: "ws://127.0.0.1:8080/ws/v1/client"',
                '  api_url: "http://127.0.0.1:8080"',
                "credentials:",
                '  token_store: "inline"',
                f'  token: "{creds["client_token"]}"',
                "knowledge:",
                f'  node_id: "{creds["client_id"]}"',
                f'  workspace: "{(tmp_path / "ws").as_posix()}"',
                f'  state_dir: "{(tmp_path / "state").as_posix()}"',
                "logging:",
                f'  file: "{(tmp_path / "client.log").as_posix()}"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    config = load_client_config(config_path)
    assert config.client.id == config.knowledge.node_id

    token = config.credentials.token
    assert token is not None
    headers = {"Authorization": f"Bearer {token.get_secret_value()}"}
    node_id = config.knowledge.node_id

    status = kb_center.get(f"/api/v1/kb/nodes/{node_id}/status", headers=headers)
    assert status.status_code == 200, status.text
    assert status.json()["node_id"] == node_id

    # applied 要求先有下载记录：同一 token 先取 bundle，再上报。
    bundle = kb_center.get("/api/v1/kb/releases/V1.0/bundle", headers=headers)
    assert bundle.status_code == 200, bundle.text
    applied = kb_center.post(
        f"/api/v1/kb/nodes/{node_id}/applied",
        headers=headers,
        json={"version": "V1.0"},
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["node_id"] == node_id

    created = kb_center.post(
        "/api/v1/kb/submissions",
        headers=headers,
        json={
            "node_id": node_id,
            "base_version": "V1.0",
            "summary": "node-scoped entry",
            "changes": [{"path": "docs/node-scoped.md", "action": "add", "content": "# scoped\n"}],
        },
    )
    assert created.status_code == 201, created.text
    submission_id = created.json()["submission_id"]

    listing = kb_center.get("/api/v1/kb/submissions", headers=headers)
    assert listing.status_code == 200, listing.text
    assert {item["submission_id"] for item in listing.json()["submissions"]} == {submission_id}

    detail = kb_center.get(f"/api/v1/kb/submissions/{submission_id}", headers=headers)
    assert detail.status_code == 200, detail.text
    assert detail.json()["submission_id"] == submission_id


def test_submit_receipt_duplicates_and_scoped_read(
    kb_center: TestClient, client_headers: dict[str, str], creds: dict[str, str]
) -> None:
    body = {
        "node_id": creds["client_id"],
        "base_version": "V1.0",
        "summary": "补充 N430",
        "changes": [
            {
                "path": "docs/n430.md",
                "action": "add",
                "content": "SECRET BODY",
                "md5": hashlib.md5(b"SECRET BODY").hexdigest(),
            }
        ],
    }

    first = kb_center.post("/api/v1/kb/submissions", headers=client_headers, json=body)
    assert first.status_code == 201, first.text
    receipt = first.json()
    assert receipt["status"] == "pending"
    assert receipt["node_id"] == creds["client_id"]
    assert receipt["base_version"] == "V1.0"
    assert receipt["file_count"] == 1
    assert receipt["duplicates"] == []
    assert "SECRET BODY" not in json.dumps(receipt, ensure_ascii=False)
    assert "content" not in json.dumps(receipt, ensure_ascii=False)
    assert receipt["files"] == [
        {
            "path": "docs/n430.md",
            "action": "add",
            "bytes": len(b"SECRET BODY"),
            "md5": hashlib.md5(b"SECRET BODY").hexdigest(),
            "dedupe_key": receipt["files"][0]["dedupe_key"],
        }
    ]

    second = kb_center.post("/api/v1/kb/submissions", headers=client_headers, json=body)
    assert second.status_code == 201, second.text
    assert second.json()["duplicates"] == [
        {"path": "docs/n430.md", "existing_submission_id": receipt["submission_id"]}
    ]

    listing = kb_center.get("/api/v1/kb/submissions", headers=client_headers)
    assert listing.status_code == 200, listing.text
    listed = listing.json()
    assert listed["next_cursor"] is None
    assert {item["submission_id"] for item in listed["submissions"]} == {
        receipt["submission_id"],
        second.json()["submission_id"],
    }

    detail = kb_center.get(
        f"/api/v1/kb/submissions/{receipt['submission_id']}", headers=client_headers
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["submission_id"] == receipt["submission_id"]
    assert "SECRET BODY" not in json.dumps(detail.json(), ensure_ascii=False)

    unknown = kb_center.get("/api/v1/kb/submissions/sub_missing", headers=client_headers)
    assert unknown.status_code == 403
    assert unknown.json()["error"]["code"] == "E_AUTH_FORBIDDEN"


def test_submit_error_paths(
    kb_center: TestClient, client_headers: dict[str, str], creds: dict[str, str]
) -> None:
    no_token = kb_center.post(
        "/api/v1/kb/submissions",
        json={"node_id": creds["client_id"], "base_version": "V1.0", "changes": []},
    )
    assert no_token.status_code == 401

    wrong_node = kb_center.post(
        "/api/v1/kb/submissions",
        headers=client_headers,
        json={
            "node_id": "other-node",
            "base_version": "V1.0",
            "changes": [{"path": "a.md", "action": "add", "content": "a"}],
        },
    )
    assert wrong_node.status_code == 401

    empty = kb_center.post(
        "/api/v1/kb/submissions",
        headers=client_headers,
        json={"node_id": creds["client_id"], "base_version": "V1.0", "changes": []},
    )
    assert empty.status_code == 400
    assert empty.json()["error"]["code"] == "E_INVALID_PARAMS"

    delete_missing = kb_center.post(
        "/api/v1/kb/submissions",
        headers=client_headers,
        json={
            "node_id": creds["client_id"],
            "base_version": "V1.0",
            "changes": [{"path": "docs/missing.md", "action": "delete"}],
        },
    )
    assert delete_missing.status_code == 404
    assert delete_missing.json()["error"]["code"] == "E_KB_PATH_MISSING"

    hash_mismatch = kb_center.post(
        "/api/v1/kb/submissions",
        headers=client_headers,
        json={
            "node_id": creds["client_id"],
            "base_version": "V1.0",
            "changes": [
                {"path": "docs/hash.md", "action": "add", "content": "abc", "md5": "0" * 32}
            ],
        },
    )
    assert hash_mismatch.status_code == 500
    assert hash_mismatch.json()["error"]["code"] == "E_KB_HASH_MISMATCH"


def test_empty_center_current_is_not_found(
    empty_kb_center: TestClient, client_headers: dict[str, str]
) -> None:
    response = empty_kb_center.get("/api/v1/kb/releases/current", headers=client_headers)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_KB_VERSION_NOT_FOUND"


def test_manifest_and_bundle_require_credential(kb_center: TestClient) -> None:
    manifest = kb_center.get("/api/v1/kb/releases/V1.0/manifest")
    assert manifest.status_code == 401
    bundle = kb_center.get("/api/v1/kb/releases/V1.0/bundle")
    assert bundle.status_code == 401


def test_submit_base64_and_encoding_errors(
    kb_center: TestClient, client_headers: dict[str, str], creds: dict[str, str]
) -> None:
    encoded = base64.b64encode("中文正文".encode()).decode()
    created = kb_center.post(
        "/api/v1/kb/submissions",
        headers=client_headers,
        json={
            "node_id": creds["client_id"],
            "base_version": "V1.0",
            "changes": [
                {
                    "path": "docs/b64.md",
                    "action": "add",
                    "content_base64": encoded,
                }
            ],
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["files"][0]["bytes"] == len("中文正文".encode())

    both = kb_center.post(
        "/api/v1/kb/submissions",
        headers=client_headers,
        json={
            "node_id": creds["client_id"],
            "base_version": "V1.0",
            "changes": [
                {"path": "docs/both.md", "action": "add", "content": "a", "content_base64": "YQ=="}
            ],
        },
    )
    assert both.status_code == 400
    assert both.json()["error"]["code"] == "E_INVALID_PARAMS"

    invalid = kb_center.post(
        "/api/v1/kb/submissions",
        headers=client_headers,
        json={
            "node_id": creds["client_id"],
            "base_version": "V1.0",
            "changes": [{"path": "docs/bad.md", "action": "add", "content_base64": "***"}],
        },
    )
    assert invalid.status_code == 400
    assert invalid.json()["error"]["code"] == "E_INVALID_PARAMS"

    no_content = kb_center.post(
        "/api/v1/kb/submissions",
        headers=client_headers,
        json={
            "node_id": creds["client_id"],
            "base_version": "V1.0",
            "changes": [{"path": "docs/none.md", "action": "add"}],
        },
    )
    assert no_content.status_code == 400
    assert no_content.json()["error"]["code"] == "E_INVALID_PARAMS"


def test_submission_list_query_validation(
    kb_center: TestClient, client_headers: dict[str, str]
) -> None:
    bad_limit = kb_center.get("/api/v1/kb/submissions?limit=0", headers=client_headers)
    assert bad_limit.status_code == 400
    assert bad_limit.json()["error"]["code"] == "E_INVALID_PARAMS"

    bad_status = kb_center.get("/api/v1/kb/submissions?status=merged", headers=client_headers)
    assert bad_status.status_code == 400
    assert bad_status.json()["error"]["code"] == "E_INVALID_PARAMS"

    bad_cursor = kb_center.get("/api/v1/kb/submissions?cursor=sub_missing", headers=client_headers)
    assert bad_cursor.status_code == 400
    assert bad_cursor.json()["error"]["code"] == "E_INVALID_PARAMS"


def test_applied_version_validation(
    kb_center: TestClient, client_headers: dict[str, str], creds: dict[str, str]
) -> None:
    invalid = kb_center.post(
        f"/api/v1/kb/nodes/{creds['client_id']}/applied",
        headers=client_headers,
        json={"version": "1.0"},
    )
    assert invalid.status_code == 400
    assert invalid.json()["error"]["code"] == "E_INVALID_PARAMS"

    missing = kb_center.post(
        f"/api/v1/kb/nodes/{creds['client_id']}/applied",
        headers=client_headers,
        json={},
    )
    assert missing.status_code == 400
    assert missing.json()["error"]["code"] == "E_INVALID_PARAMS"


def test_applied_accepts_applied_version_alias(
    kb_center: TestClient, client_headers: dict[str, str], creds: dict[str, str]
) -> None:
    bundle = kb_center.get("/api/v1/kb/releases/V1.0/bundle", headers=client_headers)
    assert bundle.status_code == 200

    response = kb_center.post(
        f"/api/v1/kb/nodes/{creds['client_id']}/applied",
        headers=client_headers,
        json={"applied_version": "V1.0"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["applied_version"] == "V1.0"


def test_exactly_eight_kb_routes_are_registered(kb_center: TestClient) -> None:
    """P3-06 起：7 条规格路由 + 补登记的 `GET submissions` 列表，共 8 条。"""
    routes: set[tuple[str, str]] = set()
    for wrapper in kb_center.app.routes:
        router = getattr(wrapper, "original_router", None)
        actual = list(getattr(router, "routes", [])) if router is not None else [wrapper]
        for route in actual:
            path = getattr(route, "path", "")
            if not path.startswith("/api/v1/kb/"):
                continue
            for method in route.methods or ():
                routes.add((method, path))
    assert routes == {
        ("GET", "/api/v1/kb/releases/current"),
        ("GET", "/api/v1/kb/releases/{version}/manifest"),
        ("GET", "/api/v1/kb/releases/{version}/bundle"),
        ("POST", "/api/v1/kb/submissions"),
        ("GET", "/api/v1/kb/submissions"),
        ("GET", "/api/v1/kb/submissions/{id}"),
        ("GET", "/api/v1/kb/nodes/{node_id}/status"),
        ("POST", "/api/v1/kb/nodes/{node_id}/applied"),
    }


def test_multi_client_requires_node_header(
    kb_center: TestClient,
    forward_db: Path,
    creds: dict[str, str],
    client_headers: dict[str, str],
) -> None:
    """R22：新客户端带 node_id 才能在多 client 下定位自己；旧客户端保留兼容路径。"""
    second_token = "client-token-second-4f2c"
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        conn.execute(
            "INSERT INTO principal (principal_id, role, entity_id, name, secret_hash,"
            " enabled, created_at) VALUES (?, 'client', ?, ?, ?, 1, ?)",
            (
                "01SECONDCLIENT0000000000000",
                "client-second",
                "第二台",
                hash_secret(second_token),
                utc_now_rfc3339(),
            ),
        )
    finally:
        conn.close()

    # 旧路径仍然只认字典序第一个启用 client；这里恰好就是夹具里的 client-lab。
    legacy_first = kb_center.get("/api/v1/kb/releases/current", headers=client_headers)
    assert legacy_first.status_code == 200, legacy_first.text

    # 第二个 client 不带 node_id 时无法被旧路径定位，仍会 401。
    legacy_second = kb_center.get(
        "/api/v1/kb/releases/current",
        headers={"Authorization": f"Bearer {second_token}"},
    )
    assert legacy_second.status_code == 401
    assert "X-CogLink-Node-Id" in legacy_second.json()["error"]["hint"]

    accepted = kb_center.get(
        "/api/v1/kb/releases/current",
        headers={
            "Authorization": f"Bearer {second_token}",
            "X-CogLink-Node-Id": "client-second",
        },
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["version"] == "V1.0"

    wrong_pair = kb_center.get(
        "/api/v1/kb/releases/current",
        headers={
            "Authorization": f"Bearer {creds['client_token']}",
            "X-CogLink-Node-Id": "client-second",
        },
    )
    assert wrong_pair.status_code == 401


def test_compat_scan_accepts_old_client_without_header(
    compat_kb_center: TestClient, forward_db: Path, creds: dict[str, str]
) -> None:
    second_token = "client-token-compat-8a1b"
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        conn.execute(
            "INSERT INTO principal (principal_id, role, entity_id, name, secret_hash,"
            " enabled, created_at) VALUES (?, 'client', ?, ?, ?, 1, ?)",
            (
                "01COMPATCLIENT00000000000000",
                "client-compat",
                "兼容终端",
                hash_secret(second_token),
                utc_now_rfc3339(),
            ),
        )
    finally:
        conn.close()

    # 过渡开关打开：旧客户端不带 node_id 也能被逐个比对命中。
    accepted = compat_kb_center.get(
        "/api/v1/kb/releases/current",
        headers={"Authorization": f"Bearer {second_token}"},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["version"] == "V1.0"

    wrong = compat_kb_center.get(
        "/api/v1/kb/releases/current",
        headers={"Authorization": "Bearer wrong-token"},
    )
    assert wrong.status_code == 401
