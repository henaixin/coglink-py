"""管理技能文档里的写请求最小 body 必须能通过线上 pydantic 模型。"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from coglink.center.admin.enroll_tokens import EnrollTokenCreateRequest
from coglink.common.limits import BUNDLED_TOKEN_MAX_USES
from coglink.protocol.admin import (
    ClientCreateRequest,
    ClientUpdateRequest,
    DeviceResetRequest,
    DraftFileDeleteRequest,
    DraftFilePutRequest,
    PurgeRequest,
    SubmissionReviewRequest,
)

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "ops" / "packaging" / "admin-skill" / "SKILL.md"
REFERENCE = ROOT / "ops" / "packaging" / "admin-skill" / "reference" / "api.md"


def test_minimal_draft_put_bodies_validate() -> None:
    plain = DraftFilePutRequest.model_validate({"content": "# hello\n", "expected_revision": 3})
    encoded = DraftFilePutRequest.model_validate(
        {"content_base64": "aGVsbG8=", "expected_revision": 1}
    )
    assert plain.content == "# hello\n"
    assert encoded.content_base64 == "aGVsbG8="


@pytest.mark.parametrize(
    "body",
    (
        {"expected_revision": 1},
        {"content": "x", "content_base64": "eA==", "expected_revision": 1},
        {"content": "x", "expected_revision": 0},
    ),
)
def test_draft_put_rejects_ambiguous_or_invalid_revision(body: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        DraftFilePutRequest.model_validate(body)


def test_minimal_draft_delete_body_validates() -> None:
    assert DraftFileDeleteRequest.model_validate({"expected_revision": 1}).expected_revision == 1
    with pytest.raises(ValidationError):
        DraftFileDeleteRequest.model_validate({"expected_revision": 0})


@pytest.mark.parametrize("status", ("accepted", "rejected"))
def test_minimal_review_bodies_validate(status: str) -> None:
    parsed = SubmissionReviewRequest.model_validate({"status": status})
    assert parsed.status == status
    assert parsed.comment is None

    with_comment = SubmissionReviewRequest.model_validate({"status": status, "comment": "已核对"})
    assert with_comment.comment == "已核对"


def test_review_rejects_unknown_status_or_overlong_comment() -> None:
    with pytest.raises(ValidationError):
        SubmissionReviewRequest.model_validate({"status": "approved"})
    with pytest.raises(ValidationError):
        SubmissionReviewRequest.model_validate({"status": "accepted", "comment": "x" * 2001})


def test_minimal_client_bodies_validate() -> None:
    created = ClientCreateRequest.model_validate({"name": "张三-笔记本"})
    assert created.ttl_hours == 24
    assert ClientCreateRequest.model_validate({"name": "x", "ttl_hours": 1}).ttl_hours == 1

    with pytest.raises(ValidationError):
        ClientCreateRequest.model_validate({"name": "x", "ttl_hours": 0})
    with pytest.raises(ValidationError):
        ClientCreateRequest.model_validate({"name": ""})

    assert ClientUpdateRequest.model_validate({"enabled": False}).enabled is False
    assert ClientUpdateRequest.model_validate({"name": "new"}).name == "new"
    with pytest.raises(ValidationError):
        ClientUpdateRequest.model_validate({})


def test_minimal_device_bodies_validate() -> None:
    reset = DeviceResetRequest.model_validate({"reason": "replace disk"})
    assert reset.reason == "replace disk"

    purge = PurgeRequest.model_validate({"older_than_days": 90, "reason": "clear stale devices"})
    assert purge.dry_run is True
    assert purge.state == ["active"]

    with pytest.raises(ValidationError):
        PurgeRequest.model_validate({"older_than_days": 0, "reason": "x"})
    with pytest.raises(ValidationError):
        PurgeRequest.model_validate({"older_than_days": 1})


def test_minimal_enroll_token_body_validates() -> None:
    parsed = EnrollTokenCreateRequest.model_validate({"batch": "site-a"})
    # R30：默认额度与内嵌登记令牌同源（`common/limits.py` 单点定义）。
    assert parsed.max_uses == BUNDLED_TOKEN_MAX_USES
    assert parsed.expires_days is None

    with pytest.raises(ValidationError):
        EnrollTokenCreateRequest.model_validate({"batch": "", "max_uses": 0})


def test_skill_documents_required_token_and_page_contracts() -> None:
    content = "\n".join(path.read_text(encoding="utf-8") for path in (SKILL, REFERENCE))
    for required in (
        "默认是 `viewer`",
        "90 天",
        "401 E_AUTH_UNAUTHORIZED",
        "DELETE /admin/tokens/{token_id}",
        "/admin/edge/enroll-tokens",
        "只出现一次",
        "timeout=30",
        "urllib.error.HTTPError",
    ):
        assert required in content
