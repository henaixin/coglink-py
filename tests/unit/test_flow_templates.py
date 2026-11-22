"""R18：CRIP flow 模板静态校验（`tools/validate_flows.py`）。

模板是 Agent 侧数据，不参与运行时；这里只钉住结构、占位符与上限，防止
「未解析的 ${params...} 被当成正文发出去」「把循环塞进 flow」这类错误。
"""

from __future__ import annotations

import json
from pathlib import Path

from tools import validate_flows

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "ops" / "packaging" / "skills" / "crip" / "flows" / "_template.json"


def _valid_flow() -> dict[str, object]:
    return {
        "schema": "coglink.crip.flow/v1",
        "name": "demo-flow",
        "title": "演示",
        "description": "读 → 写 → 回读",
        "risk": "R2",
        "preconditions": ["已读 fields.md"],
        "params": {
            "job_id": {"type": "string", "required": True, "description": "任务 id"},
            "job": {"type": "string", "required": True, "description": "任务 id"},
        },
        "steps": [
            {
                "method": "GET",
                "path": "/vam/stream/jobs",
                "query": {"job_id": "${params.job_id}"},
            },
            {
                "method": "POST",
                "path": "/vam/stream/job/stop/${params.job}",
                "body": {"job_id": "${params.job_id}"},
            },
            {
                "method": "GET",
                "path": "/vam/stream/jobs",
                "query": {"job_id": "${params.job_id}"},
            },
        ],
        "verify": ["回读任务状态"],
        "rollback": "人工复核",
    }


def test_shipped_template_is_valid() -> None:
    data = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    assert validate_flows.validate_flow(data, "_template.json", allow_underscore=True) == []


def test_valid_flow_passes() -> None:
    assert validate_flows.validate_flow(_valid_flow(), "demo-flow.json") == []


def test_more_than_eight_steps_is_rejected() -> None:
    flow = _valid_flow()
    flow["steps"] = [{"method": "GET", "path": "/vam/stream/jobs"}] * 9
    errors = validate_flows.validate_flow(flow, "demo-flow.json")
    assert any("最多 8 步" in error for error in errors)


def test_forward_step_reference_is_rejected() -> None:
    flow = _valid_flow()
    steps = flow["steps"]
    assert isinstance(steps, list)
    steps[0]["body"] = {"id": "${step2.data.job_id}"}
    errors = validate_flows.validate_flow(flow, "demo-flow.json")
    assert any("只能引用前序步骤" in error for error in errors)


def test_unknown_param_is_rejected() -> None:
    flow = _valid_flow()
    steps = flow["steps"]
    assert isinstance(steps, list)
    steps[0]["query"] = {"job_id": "${params.nope}"}
    errors = validate_flows.validate_flow(flow, "demo-flow.json")
    assert any("未声明的参数" in error for error in errors)


def test_secret_key_is_rejected() -> None:
    flow = _valid_flow()
    steps = flow["steps"]
    assert isinstance(steps, list)
    steps[1]["body"] = {"password": "x"}
    errors = validate_flows.validate_flow(flow, "demo-flow.json")
    assert any("敏感键" in error for error in errors)


def test_step_placeholder_in_query_is_rejected() -> None:
    flow = _valid_flow()
    steps = flow["steps"]
    assert isinstance(steps, list)
    steps[2]["query"] = {"job_id": "${step1.data.job_id}"}
    errors = validate_flows.validate_flow(flow, "demo-flow.json")
    assert any("query 不支持" in error for error in errors)


def test_step_target_is_rejected() -> None:
    flow = _valid_flow()
    steps = flow["steps"]
    assert isinstance(steps, list)
    steps[0]["target"] = "edge"
    errors = validate_flows.validate_flow(flow, "demo-flow.json")
    assert any("不允许 target" in error for error in errors)


def test_filename_must_match_name() -> None:
    errors = validate_flows.validate_flow(_valid_flow(), "other.json")
    assert any("文件名必须与 name 一致" in error for error in errors)
