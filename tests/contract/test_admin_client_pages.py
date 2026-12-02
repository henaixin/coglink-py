"""R22：客户端管理页面（列表 / 新建激活码 / 详情 / 启停 / 删除）。"""

from __future__ import annotations

import re

from starlette.testclient import TestClient

PAGE_CLIENTS = "/admin/clients"


def _node_id_from_code(center: TestClient, code: str) -> str:
    enrolled = center.post("/api/v1/client/enroll", json={"code": code})
    assert enrolled.status_code == 201, enrolled.text
    return str(enrolled.json()["node_id"])


def test_clients_page_create_and_manage(center: TestClient, admin_headers: dict[str, str]) -> None:
    listing = center.get(PAGE_CLIENTS, headers=admin_headers)
    assert listing.status_code == 200, listing.text
    assert "新建客户端" in listing.text
    assert "客户端列表" in listing.text

    created = center.post(
        PAGE_CLIENTS,
        headers=admin_headers,
        data={"name": "页面-终端", "ttl_hours": "24"},
    )
    assert created.status_code == 200, created.text
    match = re.search(r"client_enroll-[0-9a-f]{32}", created.text)
    assert match is not None
    node_id = _node_id_from_code(center, match.group(0))

    detail = center.get(f"{PAGE_CLIENTS}/{node_id}", headers=admin_headers)
    assert detail.status_code == 200, detail.text
    assert "页面-终端" in detail.text

    renamed = center.post(
        f"{PAGE_CLIENTS}/{node_id}",
        headers=admin_headers,
        data={"name": "页面-终端-改名"},
        follow_redirects=False,
    )
    assert renamed.status_code == 303, renamed.text

    disabled = center.post(
        f"{PAGE_CLIENTS}/{node_id}",
        headers=admin_headers,
        data={"enabled": "false"},
        follow_redirects=False,
    )
    assert disabled.status_code == 303, disabled.text
    detail = center.get(f"{PAGE_CLIENTS}/{node_id}", headers=admin_headers)
    assert "已停用" in detail.text

    deleted = center.post(
        f"{PAGE_CLIENTS}/{node_id}/delete",
        headers=admin_headers,
        follow_redirects=False,
    )
    assert deleted.status_code == 303, deleted.text
    listing = center.get(PAGE_CLIENTS, headers=admin_headers)
    assert node_id not in listing.text
