"""R15 P5：crip_call 回读语义、主键回落、服务端覆盖与业务码回归测试。"""

from __future__ import annotations

import pytest

from coglink.actions import crip_call
from coglink.protocol.errors import ErrorCode


def test_action_write_has_no_readback_semantics() -> None:
    verdict = crip_call._verify_verdict(
        "/vam/stream/job/run",
        "/vam/stream/jobs",
        "job_id",
        "j1",
        {"job_id": "j1"},
        "api",
        {},
        {"job_id": "j1"},
    )
    assert verdict["verified"] is None
    assert verdict["verify_reason"] == "no_readback_semantics"


def test_unrecorded_config_write_requires_manual_verify() -> None:
    verdict = crip_call._verify_verdict(
        "/vam/stream/job/combination/caisa_v4/configs",
        "",
        None,
        None,
        None,
        "unavailable",
        {},
        {"threshold_v4": "x"},
    )
    assert verdict["verified"] is None
    assert verdict["verify_reason"] == "no_readback_path"
    assert "人工" in str(verdict["verify_hint"])


def test_add_primary_key_prefers_body_then_response() -> None:
    assert crip_call._primary_key(
        {"camera_id": "body"}, {"camera_id": "resp"}, "camera_id"
    ) == "body"
    assert crip_call._primary_key({}, {"camera_id": "bb535eab"}, "camera_id") == "bb535eab"
    assert crip_call._primary_key({}, {"data": {"camera_id": "nested"}}, "camera_id") == "nested"


def test_add_without_any_primary_key_reports_no_primary_key() -> None:
    verdict = crip_call._verify_verdict(
        "/usm/camera/add",
        "/usm/camera/list",
        "camera_id",
        None,
        None,
        "unavailable",
        {"reason": "no_primary_key"},
        {},
    )
    assert verdict["verified"] is None
    assert verdict["verify_reason"] == "no_primary_key"
    assert "二次确认" in str(verdict["verify_hint"])


def test_server_override_field_is_not_compared() -> None:
    body = {"name": "cam-1", "push_alarm_video_clip": False}
    after = {"name": "cam-1", "push_alarm_video_clip": True}
    assert crip_call._verify(after, body) is True
    verdict = crip_call._verify_verdict(
        "/urp/callback/map_job",
        "/urp/callback/map_job",
        None,
        None,
        after,
        "api",
        {},
        body,
    )
    assert verdict["verified"] is True
    assert verdict["server_overridden"] == ["push_alarm_video_clip"]


@pytest.mark.parametrize(
    ("code", "expected", "message"),
    [
        (210050004, ErrorCode.E_NOT_FOUND, "节点不存在"),
        (210014004, ErrorCode.E_INVALID_PARAMS, "参数错误"),
    ],
)
def test_new_business_codes_map_to_readable_messages(
    code: int, expected: ErrorCode, message: str
) -> None:
    assert crip_call._BODY_CODE_MAP[code] is expected
    assert crip_call._BODY_CODE_MESSAGES[code] == message


def test_existing_business_codes_remain() -> None:
    assert crip_call._BODY_CODE_MAP[210050021] is ErrorCode.E_INTERNAL
    assert crip_call._BODY_CODE_MAP[210032010] is ErrorCode.E_CONFLICT


def test_login_business_failure_marks_unauthenticated() -> None:
    assert crip_call._business_error({"errorCode": 210020034}) is True
    data = crip_call._unauthenticated_data("login")
    assert data["authenticated"] is False
