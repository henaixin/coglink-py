"""Center release workflow contract."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "release-center.yml"


def _load_workflow() -> dict[str, Any]:
    loaded = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def test_release_center_workflow_inputs_and_job() -> None:
    workflow = _load_workflow()
    triggers = workflow.get("on", workflow.get(True))
    assert isinstance(triggers, dict)
    assert set(triggers) == {"workflow_dispatch"}

    inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"version", "arch", "public_url", "ca_cert_b64", "release_tag"}
    assert inputs["version"]["required"] is True
    assert inputs["arch"] == {
        "description": "Center image architecture",
        "required": True,
        "default": "amd64",
        "type": "choice",
        "options": ["amd64", "arm64"],
    }
    assert inputs["public_url"]["required"] is True
    assert inputs["ca_cert_b64"]["required"] is False
    assert inputs["release_tag"]["required"] is False

    assert workflow["permissions"] == {"contents": "write"}
    assert set(workflow["jobs"]) == {"release-center"}
    job = workflow["jobs"]["release-center"]
    assert job["runs-on"] == "ubuntu-latest"

    text = WORKFLOW.read_text(encoding="utf-8").lower()
    assert "tools/build_center_package.py" in text
    assert "softprops/action-gh-release" in text
    for forbidden in ("client", "admin", "edge"):
        assert forbidden not in text
