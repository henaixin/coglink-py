"""R3 §4.3 承接项：用真 HTTP 复跑三组判据（判据沿用 `specs/R3-P3.md` §2 原文）。

R3 把三组判据登记为「HTTP 契约面留 P4」：

1. PUB-001~003、SUB-004~007、KB-001/002/004/005 的 HTTP 契约面；
2. SUB-008 后半句（发布只能经 `POST /api/v1/admin/kb/releases`）；
3. P3-06 的 HTTP 面（`GET /api/v1/admin/kb/nodes`）。

本文件只通过 `/api/v1/admin/kb/*` 与 `/api/v1/kb/*` 判定；需要造「旧基线 / 旧 revision」
时直接改 `knowledge.db` 的草稿行，那是夹具动作，不是被判定面。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import cast
from urllib.parse import quote

from starlette.testclient import TestClient

from coglink.common.config import CenterConfig

KB = "/api/v1/admin/kb"


def _mounted_routes(app: object) -> list[object]:
    """本版 FastAPI 的 `include_router` 是惰性的：展开 `_IncludedRouter` 才能看到真实路由。"""
    flattened: list[object] = []
    for route in getattr(app, "routes", []):
        original = getattr(route, "original_router", None)
        if original is None:
            flattened.append(route)
        else:
            flattened.extend(getattr(original, "routes", []))
    return flattened


def _url_path(path: str) -> str:
    return quote(path, safe="/")


def _put(
    center: TestClient,
    headers: dict[str, str],
    *,
    path: str,
    content: str,
    revision: int,
) -> object:
    return center.put(
        f"{KB}/draft/files/{_url_path(path)}",
        headers=headers,
        json={"content": content, "expected_revision": revision},
    )


def _publish(center: TestClient, headers: dict[str, str], *, summary: str = "发布") -> object:
    return center.post(f"{KB}/releases", headers=headers, json={"summary": summary})


def _bootstrap(center: TestClient, headers: dict[str, str]) -> None:
    response = _put(
        center,
        headers,
        path="docs/base.md",
        content="# base\n",
        revision=1,
    )
    assert response.status_code == 200, response.text  # type: ignore[union-attr]
    created = _publish(center, headers, summary="bootstrap")
    assert created.status_code == 201, created.text  # type: ignore[union-attr]
    assert created.json()["version"] == "V1.0"  # type: ignore[union-attr]


def _submit(center: TestClient, creds: dict[str, str]) -> str:
    response = center.post(
        "/api/v1/kb/submissions",
        headers={"Authorization": f"Bearer {creds['client_token']}"},
        json={
            "node_id": creds["client_id"],
            "base_version": "V1.0",
            "summary": "R3 复跑提交",
            "changes": [{"path": "docs/new.md", "action": "add", "content": "# new\n"}],
        },
    )
    assert response.status_code == 201, response.text
    return str(response.json()["submission_id"])


def _versions(center: TestClient, headers: dict[str, str]) -> list[str]:
    response = center.get(f"{KB}/releases", headers=headers)
    assert response.status_code == 200, response.text
    return [str(item["version"]) for item in response.json()["releases"]]


def _draft_meta(path: Path) -> tuple[str | None, int, int]:
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        row = conn.execute(
            "SELECT base_version, revision FROM kb_draft WHERE draft_id = 1"
        ).fetchone()
        count = conn.execute("SELECT COUNT(*) FROM kb_draft_file").fetchone()[0]
    finally:
        conn.close()
    if row is None:
        return None, 0, count
    return cast(str | None, row[0]), int(row[1]), int(count)


# --------------------------------------------------------- KB-001/002/004/005


def test_kb_001_http_first_release_has_complete_manifest(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    content = b"# board\n"
    assert (
        _put(
            center, admin_headers, path="docs/board.md", content=content.decode(), revision=1
        ).status_code
        == 200
    )
    created = _publish(center, admin_headers)
    assert created.status_code == 201, created.text
    assert created.json()["version"] == "V1.0"

    detail = center.get(f"{KB}/releases/V1.0", headers=admin_headers)
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["version"] == "V1.0"
    assert body["manifest_md5"]
    assert body["file_count"] == 1
    assert body["size"] == len(content)
    assert body["files"] == [
        {
            "path": "docs/board.md",
            "md5": hashlib.md5(content).hexdigest(),
            "size": len(content),
        }
    ]


def test_kb_002_http_continuous_releases_do_not_skip_or_reuse(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    _bootstrap(center, admin_headers)
    assert (
        _put(center, admin_headers, path="docs/r2.md", content="# r2\n", revision=1).status_code
        == 200
    )
    assert _publish(center, admin_headers).json()["version"] == "V1.1"
    assert (
        _put(center, admin_headers, path="docs/r3.md", content="# r3\n", revision=1).status_code
        == 200
    )
    assert _publish(center, admin_headers).json()["version"] == "V1.2"

    assert _versions(center, admin_headers) == ["V1.2", "V1.1", "V1.0"]


def test_kb_004_and_pub_002_http_failed_release_leaves_no_partial_version(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """空草稿非首发 → 400；不产生 V1.1，也不留下半个 release。"""
    _bootstrap(center, admin_headers)

    failed = _publish(center, admin_headers)
    assert failed.status_code == 400, failed.text
    assert failed.json()["error"]["code"] == "E_INVALID_PARAMS"
    assert failed.json()["error"]["details"]["reason"] == "empty_draft"

    assert _versions(center, admin_headers) == ["V1.0"]
    missing = center.get(f"{KB}/releases/V1.1", headers=admin_headers)
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "E_KB_VERSION_NOT_FOUND"


def test_kb_005_http_base_conflict(
    center: TestClient,
    admin_headers: dict[str, str],
    center_config_model: CenterConfig,
) -> None:
    """一方已成功发布 V1.0；另一方基于旧基线发布 → `E_KB_BASE_VERSION_CONFLICT`。"""
    _bootstrap(center, admin_headers)
    assert (
        _put(center, admin_headers, path="docs/late.md", content="# late\n", revision=1).status_code
        == 200
    )

    # 夹具把草稿基线改旧，模拟另一个发布者手里的旧快照。
    db_path = Path(center_config_model.storage.knowledge_db)
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.execute("UPDATE kb_draft SET base_version = 'V0.9' WHERE draft_id = 1")
    finally:
        conn.close()

    conflict = _publish(center, admin_headers)
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"]["code"] == "E_KB_BASE_VERSION_CONFLICT"
    assert _versions(center, admin_headers) == ["V1.0"]


# ---------------------------------------------------------------- PUB-001~003


def test_pub_001_http_publish_creates_version_and_clears_draft(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    _bootstrap(center, admin_headers)
    first = center.get(f"{KB}/releases/V1.0", headers=admin_headers).json()
    old_md5 = first["manifest_md5"]

    assert (
        _put(
            center, admin_headers, path="docs/base.md", content="# base v2\n", revision=1
        ).status_code
        == 200
    )
    assert _publish(center, admin_headers).json()["version"] == "V1.1"

    unchanged = center.get(f"{KB}/releases/V1.0", headers=admin_headers)
    assert unchanged.status_code == 200
    assert unchanged.json()["manifest_md5"] == old_md5

    draft = center.get(f"{KB}/draft", headers=admin_headers)
    assert draft.status_code == 200, draft.text
    assert draft.json()["files"] == []
    assert draft.json()["base_version"] == "V1.1"


def test_pub_003_http_publish_is_a_consistent_snapshot(
    center: TestClient, admin_headers: dict[str, str], center_config_model: CenterConfig
) -> None:
    assert (
        _put(center, admin_headers, path="docs/a.md", content="# a\n", revision=1).status_code
        == 200
    )
    assert (
        _put(center, admin_headers, path="docs/b.md", content="# b\n", revision=2).status_code
        == 200
    )
    created = _publish(center, admin_headers)
    assert created.status_code == 201, created.text

    detail = center.get(f"{KB}/releases/V1.0", headers=admin_headers).json()
    expected = [
        {"path": "docs/a.md", "md5": hashlib.md5(b"# a\n").hexdigest(), "size": 4},
        {"path": "docs/b.md", "md5": hashlib.md5(b"# b\n").hexdigest(), "size": 4},
    ]
    assert detail["files"] == expected

    base, revision, draft_files = _draft_meta(Path(center_config_model.storage.knowledge_db))
    assert base == "V1.0"
    assert revision == 1
    assert draft_files == 0


# ---------------------------------------------------------------- SUB-004~007


def test_sub_004_http_pending_cannot_be_applied(
    center: TestClient, admin_headers: dict[str, str], creds: dict[str, str]
) -> None:
    _bootstrap(center, admin_headers)
    submission_id = _submit(center, creds)

    response = center.post(
        f"{KB}/submissions/{submission_id}/apply-to-draft",
        headers=admin_headers,
        json={},
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "E_KB_SUBMISSION_STATE"


def test_sub_005_http_accepted_cannot_be_rejected(
    center: TestClient, admin_headers: dict[str, str], creds: dict[str, str]
) -> None:
    _bootstrap(center, admin_headers)
    submission_id = _submit(center, creds)

    accepted = center.post(
        f"{KB}/submissions/{submission_id}/review",
        headers=admin_headers,
        json={"status": "accepted"},
    )
    assert accepted.status_code == 200, accepted.text

    rejected = center.post(
        f"{KB}/submissions/{submission_id}/review",
        headers=admin_headers,
        json={"status": "rejected"},
    )
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["error"]["code"] == "E_KB_SUBMISSION_STATE"

    detail = center.get(f"{KB}/submissions/{submission_id}", headers=admin_headers)
    assert detail.json()["status"] == "accepted"


def test_sub_006_http_overlong_review_comment_is_rejected(
    center: TestClient, admin_headers: dict[str, str], creds: dict[str, str]
) -> None:
    _bootstrap(center, admin_headers)
    submission_id = _submit(center, creds)

    response = center.post(
        f"{KB}/submissions/{submission_id}/review",
        headers=admin_headers,
        json={"status": "accepted", "comment": "x" * 2001},
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "E_INVALID_PARAMS"

    detail = center.get(f"{KB}/submissions/{submission_id}", headers=admin_headers)
    assert detail.json()["status"] == "pending"


def test_sub_007_http_stale_draft_revision_conflicts(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    _bootstrap(center, admin_headers)

    response = _put(center, admin_headers, path="docs/stale.md", content="# stale\n", revision=999)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "E_KB_REVISION_CONFLICT"


# ------------------------------------------------------------------ SUB-008


def test_sub_008_publish_only_via_admin_release(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """发布入口只有 `POST /api/v1/admin/kb/releases`；不存在 `sync_publish` 或 KB 侧发布路由。"""
    mounted = {
        (method, route.path)
        for route in _mounted_routes(center.app)
        for method in getattr(route, "methods", set())
    }
    assert ("POST", f"{KB}/releases") in mounted
    publish_paths = [
        (method, path)
        for method, path in mounted
        if "publish" in path.lower() and (method, path) != ("POST", f"{KB}/releases")
    ]
    assert publish_paths == []
    assert ("POST", "/api/v1/kb/publish") not in mounted

    _bootstrap(center, admin_headers)
    assert _versions(center, admin_headers) == ["V1.0"]


# ------------------------------------------------------------------ P3-06


def test_p3_06_admin_nodes_http_face(center: TestClient, admin_headers: dict[str, str]) -> None:
    """节点分发状态通过 Admin HTTP 面可读，且与真实下载/applied 一致。"""
    _bootstrap(center, admin_headers)
    created = center.post(f"{KB}/nodes", headers=admin_headers, json={"name": "node-1"})
    assert created.status_code == 201, created.text
    node = created.json()
    node_id = str(node["node_id"])
    token = str(node["client_token"])
    headers = {
        "Authorization": f"Bearer {token}",
        "X-CogLink-Node-Id": node_id,
    }

    current = center.get("/api/v1/kb/releases/current", headers=headers)
    assert current.status_code == 200, current.text
    bundle = center.get("/api/v1/kb/releases/V1.0/bundle", headers=headers)
    assert bundle.status_code == 200, bundle.text

    applied = center.post(
        f"/api/v1/kb/nodes/{node_id}/applied", headers=headers, json={"version": "V1.0"}
    )
    assert applied.status_code == 200, applied.text

    listed = center.get(f"{KB}/nodes", headers=admin_headers)
    assert listed.status_code == 200, listed.text
    items = {item["node_id"]: item for item in listed.json()["nodes"]}
    assert node_id in items
    assert items[node_id]["applied_version"] == "V1.0"
    assert items[node_id]["latest_version"] == "V1.0"
    assert items[node_id]["update_available"] is False

    detail = center.get(f"{KB}/nodes/{node_id}", headers=admin_headers)
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["status"]["applied_version"] == "V1.0"
    kinds = [event["kind"] for event in body["events"]]
    assert "download" in kinds


def test_p3_06_admin_nodes_hides_token(center: TestClient, admin_headers: dict[str, str]) -> None:
    created = center.post(f"{KB}/nodes", headers=admin_headers, json={"name": "node-2"})
    assert created.status_code == 201, created.text
    token = str(created.json()["client_token"])
    node_id = str(created.json()["node_id"])

    detail = center.get(f"{KB}/nodes/{node_id}", headers=admin_headers)
    assert detail.status_code == 200, detail.text
    assert token not in detail.text
    assert "client_token" not in json.dumps(detail.json(), ensure_ascii=False)
