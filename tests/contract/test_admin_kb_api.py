"""P4-04：Admin KB API 的 19 条路由、角色矩阵与 ADMIN-003/004/012。

路由全集照 `04` §7.3 的 KB 段（`specs/R4-P4.md` 注 9）：

- 只读 12 条：releases / releases/{version} / releases/{version}/diff / documents /
  documents/{path} / search / draft / draft/files/{path} / submissions /
  submissions/{id} / nodes / nodes/{node_id}；
- 写 7 条：PUT|DELETE draft/files/{path}、POST releases、submissions/{id}/review、
  submissions/{id}/apply-to-draft、POST nodes、DELETE nodes/{node_id}。

角色口径（注 9）：viewer 只读且不可读草稿；operator 可读草稿、可审核、可 apply-to-draft，
**不可发布**、不可改草稿、不可管节点；admin 全权。所有写操作落审计。
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote

import pytest
from starlette.testclient import TestClient

from coglink.center.admin.audit import AdminAudit
from coglink.common.credentials import verify_secret
from coglink.kb.workspace import document_id

KB = "/api/v1/admin/kb"

#: 19 条路由的冻结全集（与 `protocol.routes` 的 `_ADMIN_KB_ROUTES` 一一对应）。
EXPECTED_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", f"{KB}/releases"),
        ("GET", f"{KB}/releases/{{version}}"),
        ("GET", f"{KB}/releases/{{version}}/diff"),
        ("GET", f"{KB}/documents"),
        ("GET", f"{KB}/documents/{{path:path}}"),
        ("GET", f"{KB}/search"),
        ("GET", f"{KB}/draft"),
        ("GET", f"{KB}/draft/files/{{path:path}}"),
        ("PUT", f"{KB}/draft/files/{{path:path}}"),
        ("DELETE", f"{KB}/draft/files/{{path:path}}"),
        ("POST", f"{KB}/releases"),
        ("GET", f"{KB}/submissions"),
        ("GET", f"{KB}/submissions/{{id}}"),
        ("POST", f"{KB}/submissions/{{id}}/review"),
        ("POST", f"{KB}/submissions/{{id}}/apply-to-draft"),
        ("GET", f"{KB}/nodes"),
        ("POST", f"{KB}/nodes"),
        ("GET", f"{KB}/nodes/{{node_id}}"),
        ("DELETE", f"{KB}/nodes/{{node_id}}"),
    }
)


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


def _put_file(
    client: TestClient,
    headers: dict[str, str],
    *,
    path: str,
    content: str,
    expected_revision: int,
) -> object:
    return client.put(
        f"{KB}/draft/files/{_url_path(path)}",
        headers=headers,
        json={"content": content, "expected_revision": expected_revision},
    )


def _publish(
    client: TestClient,
    headers: dict[str, str],
    *,
    summary: str = "发布",
    key: str | None = None,
) -> object:
    extra = {} if key is None else {"Idempotency-Key": key}
    return client.post(f"{KB}/releases", headers={**headers, **extra}, json={"summary": summary})


def _bootstrap(client: TestClient, headers: dict[str, str]) -> None:
    """建一个最小 V1.0，供后续发布/提交用例使用。"""
    response = _put_file(
        client,
        headers,
        path="docs/base.md",
        content="# base\n",
        expected_revision=1,
    )
    assert response.status_code == 200, response.text  # type: ignore[union-attr]
    created = _publish(client, headers, summary="bootstrap")
    assert created.status_code == 201, created.text  # type: ignore[union-attr]
    assert created.json()["version"] == "V1.0"  # type: ignore[union-attr]


def _create_node(client: TestClient, headers: dict[str, str], *, name: str = "node-a") -> dict:
    response = client.post(f"{KB}/nodes", headers=headers, json={"name": name})
    assert response.status_code == 201, response.text
    body = response.json()
    assert isinstance(body, dict)
    return body


def _submit(
    client: TestClient,
    *,
    node_id: str,
    token: str,
    path: str = "docs/new.md",
    content: str = "# new\n",
    base_version: str = "V1.0",
) -> dict:
    response = client.post(
        "/api/v1/kb/submissions",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "node_id": node_id,
            "base_version": base_version,
            "summary": "提交",
            "changes": [{"path": path, "action": "add", "content": content}],
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert isinstance(body, dict)
    return body


def _audit_rows(
    query_db: Callable[..., list[tuple[object, ...]]], admin_db: Path, *, action: str
) -> list[tuple[object, ...]]:
    return query_db(
        admin_db,
        "SELECT actor_type, actor_id, action, resource_type, resource_id, request_id, ip,"
        " result, error_code, detail_json FROM admin_audit WHERE action = ? ORDER BY rowid",
        (action,),
    )


# ------------------------------------------------------------------ 路由全集


def test_all_19_admin_kb_routes_are_mounted(center: TestClient) -> None:
    mounted = {
        (method, route.path)
        for route in _mounted_routes(center.app)
        for method in getattr(route, "methods", set())
    }
    missing = sorted(EXPECTED_ROUTES - mounted)
    assert missing == [], f"未挂载的 Admin KB 路由：{missing}"
    # 不允许出现冻结表之外的 Admin KB 路由。
    extra = sorted(
        (method, path)
        for method, path in mounted
        if path.startswith(f"{KB}/") and (method, path) not in EXPECTED_ROUTES
    )
    assert extra == []


# -------------------------------------------------- ADMIN-003：operator 不能发布


def test_admin_003_operator_cannot_publish(
    center: TestClient,
    admin_headers: dict[str, str],
    operator_headers: dict[str, str],
    admin_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
) -> None:
    """operator 发布 → 403 + `E_AUTH_FORBIDDEN`，且 403 落审计。"""
    assert (
        _put_file(
            center, admin_headers, path="docs/a.md", content="# a\n", expected_revision=1
        ).status_code
        == 200
    )

    response = _publish(center, operator_headers)
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "E_AUTH_FORBIDDEN"

    rows = _audit_rows(query_db, admin_db, action="admin.kb.release")
    denied = [row for row in rows if row[7] == "error"]
    assert denied, "operator 的 403 没有落审计"
    assert denied[-1][8] == "E_AUTH_FORBIDDEN"
    detail = json.loads(str(denied[-1][9]))
    assert detail["reason"] == "role_denied"
    assert detail["request_id"]
    assert detail["source_ip"] is not None


# --------------------------------------- ADMIN-004：admin 发布成功 + 审计完整


def test_admin_004_admin_publish_succeeds_and_audits(
    center: TestClient,
    admin_headers: dict[str, str],
    admin_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
) -> None:
    """admin 发布成功，审计记录操作者、request_id、目标与结果。"""
    assert (
        _put_file(
            center, admin_headers, path="docs/a.md", content="# a\n", expected_revision=1
        ).status_code
        == 200
    )

    response = _publish(center, admin_headers, summary="首个版本")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["version"] == "V1.0"
    assert body["file_count"] == 1

    rows = _audit_rows(query_db, admin_db, action="admin.kb.release")
    succeeded = [row for row in rows if row[7] == "ok"]
    assert succeeded, "发布成功没有落审计"
    (
        actor_type,
        _actor_id,
        _action,
        resource_type,
        resource_id,
        request_id,
        _ip,
        _result,
        _code,
        detail_json,
    ) = succeeded[-1]
    assert actor_type == "token"
    assert resource_type == "kb_release"
    assert resource_id == "V1.0"
    assert request_id == response.headers["X-Request-ID"]
    detail = json.loads(str(detail_json))
    assert detail["target"] == "V1.0"
    assert detail["reason"]
    assert detail["request_id"] == request_id
    assert "source_ip" in detail
    assert detail["version"] == "V1.0"


# ------------------------------ 注 10：审计写失败时单库业务写必须整体回滚


def test_publish_rolls_back_business_when_audit_fails(
    center: TestClient,
    admin_headers: dict[str, str],
    knowledge_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """审计插入失败时，发布事务整体回滚：不产生新版本，也不清空草稿。"""
    _bootstrap(center, admin_headers)
    added = _put_file(
        center,
        admin_headers,
        path="docs/rollback.md",
        content="# rollback\n",
        expected_revision=1,
    )
    assert added.status_code == 200, added.text

    async def fail_record(_self: AdminAudit, **_kwargs: object) -> None:
        raise RuntimeError("admin_audit unavailable")

    monkeypatch.setattr(AdminAudit, "record", fail_record)
    with pytest.raises(RuntimeError, match="admin_audit unavailable"):
        _publish(center, admin_headers, summary="audit down")

    versions = query_db(knowledge_db, "SELECT version FROM kb_release ORDER BY major, minor")
    assert [row[0] for row in versions] == ["V1.0"]
    draft_files = query_db(knowledge_db, "SELECT path FROM kb_draft_file ORDER BY path")
    assert draft_files == [("docs/rollback.md",)]


@pytest.mark.parametrize("failure", ["disk", "audit"])
def test_draft_put_rolls_back_original_and_audit(
    center: TestClient,
    admin_headers: dict[str, str],
    knowledge_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    path = "docs/a.md"
    original = knowledge_db.parent / "kb" / "originals" / document_id("center", path) / "a.md"
    added = _put_file(center, admin_headers, path=path, content="original", expected_revision=1)
    assert added.status_code == 200, added.text
    before = query_db(knowledge_db, "SELECT * FROM kb_draft_file")
    record = AdminAudit.record
    successful_audits = []

    async def check_audit(self: AdminAudit, **kwargs: object) -> None:
        if kwargs.get("result") == "ok":
            assert original.read_bytes() == b"update"
            successful_audits.append(kwargs)
            raise RuntimeError("injected audit error")
        await record(self, **kwargs)

    monkeypatch.setattr(AdminAudit, "record", check_audit)
    if failure == "disk":
        replace = os.replace

        def fail_replace(source: Path, target: Path) -> None:
            if target == original:
                raise OSError("injected install error")
            replace(source, target)

        monkeypatch.setattr(os, "replace", fail_replace)
        rejected = _put_file(
            center, admin_headers, path=path, content="update", expected_revision=2
        )
        assert rejected.status_code == 500, rejected.text
        assert successful_audits == []
    else:
        with pytest.raises(RuntimeError, match="injected audit error"):
            _put_file(center, admin_headers, path=path, content="update", expected_revision=2)
        assert len(successful_audits) == 1
    assert original.read_bytes() == b"original"
    assert query_db(knowledge_db, "SELECT * FROM kb_draft_file") == before


# ------------------------------------------ ADMIN-012：查询-审核-草稿-发布闭环


def test_admin_012_review_draft_publish_closed_loop(
    center: TestClient,
    admin_headers: dict[str, str],
    operator_headers: dict[str, str],
) -> None:
    """查询、审核、草稿、发布四段闭合；发布后客户端能看到新版本。"""
    _bootstrap(center, admin_headers)
    node = _create_node(center, admin_headers)
    submission = _submit(center, node_id=str(node["node_id"]), token=str(node["client_token"]))
    submission_id = str(submission["submission_id"])

    listed = center.get(f"{KB}/submissions", headers=operator_headers, params={"status": "pending"})
    assert listed.status_code == 200, listed.text
    assert submission_id in [item["submission_id"] for item in listed.json()["submissions"]]

    detail = center.get(f"{KB}/submissions/{submission_id}", headers=operator_headers)
    assert detail.status_code == 200, detail.text
    assert detail.json()["status"] == "pending"

    reviewed = center.post(
        f"{KB}/submissions/{submission_id}/review",
        headers=operator_headers,
        json={"status": "accepted", "comment": "可以"},
    )
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["status"] == "accepted"

    applied = center.post(
        f"{KB}/submissions/{submission_id}/apply-to-draft",
        headers=operator_headers,
        json={},
    )
    assert applied.status_code == 200, applied.text
    assert "docs/new.md" in [item["path"] for item in applied.json()["files"]]

    published = _publish(center, admin_headers, summary="纳入提交")
    assert published.status_code == 201, published.text
    assert published.json()["version"] == "V1.1"

    current = center.get(
        "/api/v1/kb/releases/current",
        headers={
            "Authorization": f"Bearer {node['client_token']}",
            "X-CogLink-Node-Id": str(node["node_id"]),
        },
    )
    assert current.status_code == 200, current.text
    assert current.json()["version"] == "V1.1"


# ---------------------------------------------------------- 角色矩阵（注 9）


def test_viewer_cannot_read_draft_or_write(
    center: TestClient,
    admin_headers: dict[str, str],
    viewer_headers: dict[str, str],
) -> None:
    _bootstrap(center, admin_headers)
    node = _create_node(center, admin_headers)

    assert center.get(f"{KB}/releases", headers=viewer_headers).status_code == 200
    assert center.get(f"{KB}/documents", headers=viewer_headers).status_code == 200
    assert center.get(f"{KB}/submissions", headers=viewer_headers).status_code == 200
    assert center.get(f"{KB}/nodes", headers=viewer_headers).status_code == 200

    assert center.get(f"{KB}/draft", headers=viewer_headers).status_code == 403
    assert center.get(f"{KB}/draft/files/docs/base.md", headers=viewer_headers).status_code == 403
    assert (
        _put_file(
            center, viewer_headers, path="docs/x.md", content="# x\n", expected_revision=1
        ).status_code
        == 403
    )
    assert (
        center.request(
            "DELETE",
            f"{KB}/draft/files/docs/x.md",
            headers=viewer_headers,
            json={"expected_revision": 1},
        ).status_code
        == 403
    )
    assert _publish(center, viewer_headers).status_code == 403
    assert center.post(f"{KB}/nodes", headers=viewer_headers, json={"name": "n"}).status_code == 403
    assert center.delete(f"{KB}/nodes/{node['node_id']}", headers=viewer_headers).status_code == 403


def test_operator_can_read_draft_and_review_but_not_edit_or_publish(
    center: TestClient,
    admin_headers: dict[str, str],
    operator_headers: dict[str, str],
) -> None:
    _bootstrap(center, admin_headers)
    node = _create_node(center, admin_headers)
    submission = _submit(center, node_id=str(node["node_id"]), token=str(node["client_token"]))
    submission_id = str(submission["submission_id"])

    assert center.get(f"{KB}/draft", headers=operator_headers).status_code == 200
    assert (
        _put_file(
            center, operator_headers, path="docs/x.md", content="# x\n", expected_revision=1
        ).status_code
        == 403
    )
    assert _publish(center, operator_headers).status_code == 403

    assert (
        center.post(
            f"{KB}/submissions/{submission_id}/review",
            headers=operator_headers,
            json={"status": "accepted"},
        ).status_code
        == 200
    )
    assert (
        center.post(
            f"{KB}/submissions/{submission_id}/apply-to-draft",
            headers=operator_headers,
            json={},
        ).status_code
        == 200
    )
    # 管节点仍属 admin。
    assert (
        center.post(f"{KB}/nodes", headers=operator_headers, json={"name": "n"}).status_code == 403
    )


# ------------------------------------------- 节点创建：双 id 一致 + token 一次性


def test_post_nodes_uses_one_id_for_both_databases_and_returns_token_once(
    center: TestClient,
    admin_headers: dict[str, str],
    forward_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
) -> None:
    """`client.id` 与 `knowledge.node_id` 必须同一个值；明文 token 只返回一次。"""
    body = _create_node(center, admin_headers, name="节点甲")
    node_id = str(body["node_id"])
    token = str(body["client_token"])
    assert node_id and token

    forward_rows = query_db(
        forward_db,
        "SELECT entity_id, secret_hash, enabled FROM principal"
        " WHERE role = 'client' AND entity_id = ?",
        (node_id,),
    )
    assert len(forward_rows) == 1
    entity_id, secret_hash, enabled = forward_rows[0]
    assert entity_id == node_id
    assert int(enabled) == 1
    assert secret_hash != token
    assert verify_secret(str(secret_hash), token)

    status = center.get(
        f"/api/v1/kb/nodes/{node_id}/status",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert status.status_code == 200, status.text
    assert status.json()["node_id"] == node_id

    listed = center.get(f"{KB}/nodes", headers=admin_headers)
    assert listed.status_code == 200, listed.text
    assert "client_token" not in listed.text
    assert token not in listed.text


def test_delete_node_disables_http_token(
    center: TestClient,
    admin_headers: dict[str, str],
    forward_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
) -> None:
    body = _create_node(center, admin_headers)
    node_id = str(body["node_id"])
    token = str(body["client_token"])

    deleted = center.delete(f"{KB}/nodes/{node_id}", headers=admin_headers)
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["enabled"] is False

    denied = center.get(
        f"/api/v1/kb/nodes/{node_id}/status",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert denied.status_code == 401

    rows = query_db(
        forward_db,
        "SELECT enabled FROM principal WHERE role = 'client' AND entity_id = ?",
        (node_id,),
    )
    assert rows == [(0,)]


# ------------------------------------------------------- 读接口的形状（抽样）


def test_release_document_and_search_reads(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    _bootstrap(center, admin_headers)
    second = _put_file(
        center,
        admin_headers,
        path="docs/b.md",
        content="# 板卡说明\n网络端口\n",
        expected_revision=1,
    )
    assert second.status_code == 200, second.text
    assert _publish(center, admin_headers, summary="V1.1").status_code == 201

    releases = center.get(f"{KB}/releases", headers=admin_headers)
    assert releases.status_code == 200, releases.text
    assert [item["version"] for item in releases.json()["releases"]] == ["V1.1", "V1.0"]
    assert releases.json()["total"] == 2

    detail = center.get(f"{KB}/releases/V1.1", headers=admin_headers)
    assert detail.status_code == 200, detail.text
    assert detail.json()["file_count"] == 2

    diff = center.get(f"{KB}/releases/V1.1/diff", headers=admin_headers, params={"from": "V1.0"})
    assert diff.status_code == 200, diff.text
    changes = diff.json()["changes"]
    assert [(item["path"], item["action"]) for item in changes] == [("docs/b.md", "add")]

    documents = center.get(f"{KB}/documents", headers=admin_headers, params={"version": "V1.1"})
    assert documents.status_code == 200, documents.text
    assert {item["path"] for item in documents.json()["documents"]} == {
        "docs/base.md",
        "docs/b.md",
    }

    document = center.get(
        f"{KB}/documents/docs/b.md", headers=admin_headers, params={"version": "V1.1"}
    )
    assert document.status_code == 200, document.text
    assert document.json()["content"] == "# 板卡说明\n网络端口\n"

    search = center.get(f"{KB}/search", headers=admin_headers, params={"q": "网络"})
    assert search.status_code == 200, search.text
    assert [hit["path"] for hit in search.json()["hits"]] == ["docs/b.md"]


def test_search_results_support_cursor_pagination(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    _bootstrap(center, admin_headers)
    _put_file(
        center,
        admin_headers,
        path="docs/a.md",
        content="# needle a\n",
        expected_revision=1,
    )
    _put_file(
        center,
        admin_headers,
        path="docs/b.md",
        content="# needle b\n",
        expected_revision=2,
    )
    assert _publish(center, admin_headers, summary="search pages").status_code == 201

    first = center.get(
        f"{KB}/search",
        headers=admin_headers,
        params={"q": "needle", "limit": 1},
    )
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["total"] == 2
    assert first_body["limit"] == 1
    assert len(first_body["hits"]) == 1
    assert first_body["next_cursor"]

    second = center.get(
        f"{KB}/search",
        headers=admin_headers,
        params={"q": "needle", "limit": 1, "cursor": first_body["next_cursor"]},
    )
    assert second.status_code == 200, second.text
    second_body = second.json()
    assert len(second_body["hits"]) == 1
    assert second_body["hits"][0]["path"] != first_body["hits"][0]["path"]
    assert second_body["next_cursor"] is None


def test_draft_file_roundtrip_and_publish_idempotency(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    put = _put_file(center, admin_headers, path="docs/c.md", content="# c\n", expected_revision=1)
    assert put.status_code == 200, put.text
    assert put.json()["revision"] == 2

    read = center.get(f"{KB}/draft/files/docs/c.md", headers=admin_headers)
    assert read.status_code == 200, read.text
    assert read.json()["content"] == "# c\n"

    published = _publish(center, admin_headers, key="publish-1")
    assert published.status_code == 201, published.text
    replay = _publish(center, admin_headers, key="publish-1")
    assert replay.status_code == 201, replay.text
    assert replay.json()["version"] == published.json()["version"]

    deleted = center.request(
        "DELETE",
        f"{KB}/draft/files/docs/missing.md",
        headers=admin_headers,
        json={"expected_revision": 1},
    )
    assert deleted.status_code == 404
    assert deleted.json()["error"]["code"] == "E_KB_PATH_MISSING"


def test_review_two_submissions_stage_then_publish_once(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """R22：审核多个提交进同一份待发布草稿，只有手动发布才产生新版本。"""
    _bootstrap(center, admin_headers)
    node = _create_node(center, admin_headers, name="node-stage")
    node_id = str(node["node_id"])
    token = str(node["client_token"])

    first = _submit(center, node_id=node_id, token=token, path="docs/a.md", content="# a\n")
    second = _submit(center, node_id=node_id, token=token, path="docs/b.md", content="# b\n")

    for submission in (first, second):
        reviewed = center.post(
            f"{KB}/submissions/{submission['submission_id']}/review",
            headers=admin_headers,
            json={"status": "accepted", "stage": True},
        )
        assert reviewed.status_code == 200, reviewed.text
        assert reviewed.json()["status"] == "accepted"
        assert reviewed.json()["staged_at"]
        assert reviewed.json()["published_version"] is None

    # 还没手动发布：最新版本仍是 V1.0，但待发布草稿里已经有两篇。
    current = center.get(f"{KB}/releases", headers=admin_headers)
    assert current.status_code == 200, current.text
    assert current.json()["latest_version"] == "V1.0"
    draft = center.get(f"{KB}/draft", headers=admin_headers)
    assert draft.status_code == 200, draft.text
    paths = {item["path"] for item in draft.json()["files"]}
    assert {"docs/a.md", "docs/b.md"} <= paths

    staged_list = center.get(
        f"{KB}/submissions", headers=admin_headers, params={"status": "accepted"}
    )
    assert staged_list.status_code == 200, staged_list.text
    staged = [
        item
        for item in staged_list.json()["submissions"]
        if item["submission_id"] in {first["submission_id"], second["submission_id"]}
    ]
    assert len(staged) == 2
    assert all(item["staged_at"] and item["published_version"] is None for item in staged)

    published = _publish(center, admin_headers, summary="一次发布两个提交")
    assert published.status_code == 201, published.text
    assert published.json()["version"] == "V1.1"

    for submission in (first, second):
        detail = center.get(
            f"{KB}/submissions/{submission['submission_id']}", headers=admin_headers
        )
        assert detail.status_code == 200, detail.text
        assert detail.json()["published_version"] == "V1.1"

    # 草稿已清空；再点发布不会产生 V1.2。
    empty = _publish(center, admin_headers, summary="重复发布")
    assert empty.status_code == 400, empty.text


def test_repeat_apply_is_idempotent_and_published_apply_rejected(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """R22：已暂存不重复回灌；已发布提交不能再次 apply。"""
    _bootstrap(center, admin_headers)
    node = _create_node(center, admin_headers, name="node-idempotent")
    submission = _submit(
        center,
        node_id=str(node["node_id"]),
        token=str(node["client_token"]),
        path="docs/idem.md",
        content="# idem\n",
    )
    submission_id = str(submission["submission_id"])
    first = center.post(
        f"{KB}/submissions/{submission_id}/review",
        headers=admin_headers,
        json={"status": "accepted", "stage": True},
    )
    assert first.status_code == 200, first.text
    assert first.json()["staged"] is True
    revision = first.json()["draft_revision"]

    again = center.post(
        f"{KB}/submissions/{submission_id}/apply-to-draft",
        headers=admin_headers,
        json={},
    )
    assert again.status_code == 200, again.text
    assert again.json()["revision"] == revision

    published = _publish(center, admin_headers, summary="发布 idem")
    assert published.status_code == 201, published.text

    after_publish = center.post(
        f"{KB}/submissions/{submission_id}/apply-to-draft",
        headers=admin_headers,
        json={},
    )
    assert after_publish.status_code == 409, after_publish.text
    assert after_publish.json()["error"]["code"] == "E_KB_SUBMISSION_STATE"


def test_stage_review_base_conflict_returns_200_with_stage_error(
    center: TestClient,
    admin_headers: dict[str, str],
    admin_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
) -> None:
    """R22：审核已接受但并入待发布失败时，HTTP 200 + staged=false + apply error 审计。"""
    _bootstrap(center, admin_headers)
    node = _create_node(center, admin_headers, name="node-stage-conflict")
    node_id = str(node["node_id"])
    token = str(node["client_token"])

    first = _submit(center, node_id=node_id, token=token, path="docs/first.md", content="# 1\n")
    staged = center.post(
        f"{KB}/submissions/{first['submission_id']}/review",
        headers=admin_headers,
        json={"status": "accepted", "stage": True},
    )
    assert staged.status_code == 200, staged.text
    assert staged.json()["staged"] is True
    assert _publish(center, admin_headers, summary="V1.1").status_code == 201

    # 这个提交仍以 V1.0 为基线；当前草稿基线已是 V1.1，apply 必然冲突。
    stale = _submit(center, node_id=node_id, token=token, path="docs/stale.md", content="# 2\n")
    stale_id = str(stale["submission_id"])
    reviewed = center.post(
        f"{KB}/submissions/{stale_id}/review",
        headers=admin_headers,
        json={"status": "accepted", "stage": True},
    )
    assert reviewed.status_code == 200, reviewed.text
    body = reviewed.json()
    assert body["status"] == "accepted"
    assert body["staged"] is False
    assert body["stage_error"]["code"] == "E_KB_BASE_VERSION_CONFLICT"

    review_rows = _audit_rows(query_db, admin_db, action="admin.kb.submission.review")
    assert all(row[7] == "ok" for row in review_rows if row[4] == stale_id)
    apply_rows = _audit_rows(query_db, admin_db, action="admin.kb.submission.apply")
    assert any(row[4] == stale_id and row[7] == "error" for row in apply_rows)


def test_documents_are_paginated_and_keep_historical_version(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    _put_file(center, admin_headers, path="docs/a.md", content="# a1\n", expected_revision=1)
    _put_file(center, admin_headers, path="docs/b.md", content="# b1\n", expected_revision=2)
    first = _publish(center, admin_headers, summary="v1")
    assert first.status_code == 201
    _put_file(center, admin_headers, path="docs/a.md", content="# a2\n", expected_revision=1)
    second = _publish(center, admin_headers, summary="v2")
    assert second.status_code == 201

    page = center.get(
        f"{KB}/documents", headers=admin_headers, params={"version": "V1.0", "limit": 1}
    )
    assert page.status_code == 200, page.text
    body = page.json()
    assert body["version"] == "V1.0"
    assert body["limit"] == 1
    assert body["total"] == 2
    assert body["next_cursor"]
    next_page = center.get(
        f"{KB}/documents",
        headers=admin_headers,
        params={"version": "V1.0", "limit": 1, "cursor": body["next_cursor"]},
    )
    assert next_page.status_code == 200
    assert next_page.json()["documents"][0]["path"] == "docs/b.md"
    historical = center.get(
        f"{KB}/documents/docs/a.md", headers=admin_headers, params={"version": "V1.0"}
    )
    assert historical.status_code == 200
    assert historical.json()["content"] == "# a1\n"


def test_document_pagination_rejects_invalid_limit_and_cursor(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    _bootstrap(center, admin_headers)
    invalid_limit = center.get(f"{KB}/documents", headers=admin_headers, params={"limit": 0})
    assert invalid_limit.status_code == 400
    assert invalid_limit.json()["error"]["code"] == "E_INVALID_PARAMS"
    invalid_cursor = center.get(
        f"{KB}/documents", headers=admin_headers, params={"cursor": "bad-cursor"}
    )
    assert invalid_cursor.status_code == 400
    assert invalid_cursor.json()["error"]["code"] == "E_INVALID_PARAMS"


def test_draft_search_includes_delete_and_viewer_is_denied(
    center: TestClient,
    admin_headers: dict[str, str],
    viewer_headers: dict[str, str],
) -> None:
    _bootstrap(center, admin_headers)
    deleted = center.request(
        "DELETE",
        f"{KB}/draft/files/docs/base.md",
        headers=admin_headers,
        json={"expected_revision": 1},
    )
    assert deleted.status_code == 200
    search = center.get(
        f"{KB}/search", headers=admin_headers, params={"q": "base", "scope": "draft"}
    )
    assert search.status_code == 200
    assert search.json()["hits"][0]["action"] == "delete"
    no_match = center.get(
        f"{KB}/search",
        headers=admin_headers,
        params={"q": "absolutely-no-such-text-xyz", "scope": "draft"},
    )
    assert no_match.status_code == 200
    assert no_match.json()["total"] == 0
    assert no_match.json()["hits"] == []
    denied = center.get(
        f"{KB}/search", headers=viewer_headers, params={"q": "base", "scope": "draft"}
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "E_AUTH_FORBIDDEN"


def test_publish_rechecks_confirmation_revision(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    _bootstrap(center, admin_headers)
    changed = _put_file(
        center,
        admin_headers,
        path="docs/confirm.md",
        content="# one\n",
        expected_revision=1,
    )
    assert changed.status_code == 200
    revision = center.get(f"{KB}/draft", headers=admin_headers).json()["revision"]
    _put_file(
        center,
        admin_headers,
        path="docs/other.md",
        content="# two\n",
        expected_revision=revision,
    )
    stale = center.post(
        f"{KB}/releases",
        headers=admin_headers,
        json={"summary": "stale", "expected_revision": revision},
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "E_KB_REVISION_CONFLICT"
