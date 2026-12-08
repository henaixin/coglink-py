"""Per-center bundle export workflow contract."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "export-center-bundles.yml"
DOC = ROOT / "docs" / "deployment" / "CI-CD-per-center.md"
NAMING_DOC = ROOT / "docs" / "delivery" / "发布命名规范.md"


def _load_workflow() -> dict[str, Any]:
    loaded = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def _triggers(workflow: dict[str, Any]) -> dict[str, Any]:
    triggers = workflow.get("on", workflow.get(True))
    assert isinstance(triggers, dict)
    return triggers


def _job(workflow: dict[str, Any], name: str) -> dict[str, Any]:
    job = workflow["jobs"][name]
    assert isinstance(job, dict)
    return job


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    steps = job["steps"]
    assert isinstance(steps, list)
    return steps


def _run_text(job: dict[str, Any]) -> str:
    return "\n".join(str(step.get("run", "")) for step in _steps(job))


def _step_using(job: dict[str, Any], action: str) -> dict[str, Any]:
    matches = [step for step in _steps(job) if action in str(step.get("uses", ""))]
    assert len(matches) == 1
    return matches[0]


def test_workflow_dispatch_inputs_and_permissions() -> None:
    workflow = _load_workflow()
    triggers = _triggers(workflow)
    assert set(triggers) == {"workflow_dispatch"}

    inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(inputs) == {
        "version",
        "center_id",
        "site",
        "platforms",
        "environment",
        "release_tag",
    }
    assert inputs["version"]["required"] is True
    assert inputs["version"]["type"] == "string"
    assert inputs["center_id"]["required"] is True
    assert inputs["center_id"]["type"] == "string"
    assert inputs["site"]["required"] is True
    assert inputs["site"]["type"] == "string"
    assert inputs["platforms"]["required"] is True
    assert inputs["platforms"]["type"] == "choice"
    assert inputs["platforms"]["default"] == "all"
    assert inputs["platforms"]["options"] == ["all", "linux", "windows", "macos"]
    assert inputs["environment"] == {
        "description": "GitHub Environment that holds CENTER_INFO_B64",
        "required": True,
        "default": "center-delivery",
        "type": "string",
    }
    assert inputs["release_tag"]["required"] is False
    assert inputs["release_tag"]["type"] == "string"
    assert "<site>-clients-v<version>-<center_id>" in inputs["release_tag"]["description"]

    assert workflow["permissions"] == {"contents": "read"}


def test_build_jobs_use_environment_and_expected_runners() -> None:
    workflow = _load_workflow()
    assert set(workflow["jobs"]) == {
        "linux-export", "linux-arm-export", "build-askpass", "windows-export", "macos-export",
        "publish",
    }

    linux = _job(workflow, "linux-export")
    assert linux["runs-on"] == "ubuntu-latest"
    assert linux["if"] == "${{ inputs.platforms == 'all' || inputs.platforms == 'linux' }}"
    assert linux["environment"] == "${{ inputs.environment }}"

    arm = _job(workflow, "linux-arm-export")
    assert arm["runs-on"] == "ubuntu-24.04-arm"
    assert arm["if"] == "${{ inputs.platforms == 'all' || inputs.platforms == 'linux' }}"
    assert arm["environment"] == "${{ inputs.environment }}"

    windows = _job(workflow, "windows-export")
    assert windows["runs-on"] == "windows-2022"
    assert windows["if"] == "${{ inputs.platforms == 'all' || inputs.platforms == 'windows' }}"
    assert windows["environment"] == "${{ inputs.environment }}"
    assert windows["defaults"] == {"run": {"shell": "bash"}}


def test_secret_is_read_from_environment_and_never_echoed() -> None:
    workflow = _load_workflow()
    text = WORKFLOW.read_text(encoding="utf-8")
    assert text.count("${{ secrets.CENTER_INFO_B64 }}") == 4
    assert "CENTER_INFO_B64 missing" in text
    assert "CENTER_INFO_B64" in text
    assert "0o600" in text
    assert "chmod 600" in text

    lowered = text.lower()
    assert "set -x" not in lowered
    assert 'echo "$center_info_b64"' not in lowered
    assert "printf '%s' \"$center_info_b64\"" not in lowered
    assert "echo ${center_info_b64}" not in lowered

    for name in ("linux-export", "linux-arm-export", "windows-export", "macos-export"):
        job = _job(workflow, name)
        decode_steps = [
            step for step in _steps(job) if "decode center info" in str(step.get("name", ""))
        ]
        assert len(decode_steps) == 1
        env = decode_steps[0]["env"]
        assert env["CENTER_INFO_B64"] == "${{ secrets.CENTER_INFO_B64 }}"
        assert env["ENVIRONMENT_NAME"] == "${{ inputs.environment }}"


def test_linux_exports_only_linux_components_and_verifies_subset() -> None:
    workflow = _load_workflow()
    linux = _job(workflow, "linux-export")
    runs = _run_text(linux)

    assert "uv run --frozen --all-extras python tools/build.py --only client" in runs
    assert "tools/export_edge_v2.py" in runs
    assert "--binary dist/coglink-client" in runs
    assert '--edge-config-out "$EXPORT_DIR/edge.yaml"' in runs
    assert '--out "$EXPORT_DIR/edge-config-only"' in runs
    assert "--platform linux-x86_64" in runs
    assert '--only edge' in runs
    assert '--edge-config "$EXPORT_DIR/edge.yaml"' in runs
    assert "tools/export_client_mcp_v2.py" in runs
    assert "--enrollment-template" in runs
    assert '--client-name "$SITE"' not in runs
    assert "tools/export_skills_v2.py" in runs
    assert "tools/verify_v2_packages.py" in runs
    assert '--expect-center-id "$CENTER_ID"' in runs
    assert 'keep = ("client-mcp-linux", "client-skill", "admin", "edge-linux")' in runs
    assert "dist/coglink-client.exe" not in runs
    assert "windows-x86_64" not in runs

    upload = _step_using(linux, "actions/upload-artifact")
    assert upload["with"]["name"] == "center-bundles-linux"
    assert "*.zip" in upload["with"]["path"]
    assert "BUILD-REPORT.md" in upload["with"]["path"]
    assert "SHA256SUMS" in upload["with"]["path"]


def test_windows_builds_native_binaries_and_keeps_pyside6() -> None:
    workflow = _load_workflow()
    windows = _job(workflow, "windows-export")
    runs = _run_text(windows)

    assert '.venv/Scripts/python.exe' in runs
    assert 'uv pip install --python "$py" "PySide6>=6.6"' in runs
    assert "uv run --frozen --no-sync python tools/build.py --only client" in runs
    assert "dist/coglink-client.exe" in runs
    assert "--platform windows-x86_64" in runs
    assert '--edge-config-out "$EXPORT_DIR/edge.yaml"' in runs
    assert "uv run --frozen --no-sync python tools/build.py" in runs
    assert "--only edge" in runs
    assert '--edge-config "$EXPORT_DIR/edge.yaml"' in runs
    assert "dist/coglink-edge.exe" in runs
    assert "tools/export_client_mcp_v2.py" in runs
    assert "--enrollment-template" in runs
    assert '--client-name "$SITE"' not in runs
    assert "tools/export_edge_v2.py" in runs
    assert 'keep = ("client-mcp-windows", "edge-windows")' in runs
    assert "tools/export_skills_v2.py" not in runs
    assert "tools/export_client_mcp_v2.py" in runs
    assert "tools/verify_v2_packages.py" in runs
    assert '.venv/Scripts/python.exe' in runs

    upload = _step_using(windows, "actions/upload-artifact")
    assert upload["with"]["name"] == "center-bundles-windows"
    assert "*.zip" in upload["with"]["path"]
    assert "BUILD-REPORT.md" in upload["with"]["path"]
    assert "SHA256SUMS" in upload["with"]["path"]


def test_windows_ssh_payload_is_required_in_ci() -> None:
    workflow = _load_workflow()
    askpass = _job(workflow, "build-askpass")
    windows = _job(workflow, "windows-export")
    assert askpass["runs-on"] == "ubuntu-latest"
    assert askpass["if"] == windows["if"]
    assert windows["needs"] == "build-askpass"
    assert "apt-get install -y gcc-mingw-w64-x86-64" in _run_text(askpass)
    assert "python tools/build_askpass.py" in _run_text(askpass)
    upload = _step_using(askpass, "actions/upload-artifact")["with"]
    download = _step_using(windows, "actions/download-artifact")["with"]
    assert upload["name"] == download["name"] == "coglink-askpass-win64"
    assert upload["path"] == f"{download['path']}/coglink-askpass.exe"
    runs = _run_text(windows)
    assert "python tools/fetch_openssh.py --check" in runs
    assert "--ssh-dir build/openssh/win64" in runs
    assert runs.index("cp build/askpass/win64/") < runs.index("--ssh-dir")
    assert runs.index("--ssh-dir") < runs.index("archive.namelist()")


def test_linux_arm64_builds_and_verifies_only_edge() -> None:
    arm = _job(_load_workflow(), "linux-arm-export")
    runs = _run_text(arm)
    assert "--only edge" in runs
    assert "--only client" not in runs
    assert "dist/coglink-client" not in runs
    assert "tools/export_client_mcp_v2.py" not in runs
    assert "tools/export_skills_v2.py" not in runs
    assert "--platform linux-arm64" in runs
    assert "--binary dist/coglink-edge" in runs
    assert 'keep = ("edge-linux-arm64",)' in runs
    assert "tools/verify_v2_packages.py" in runs
    assert '"CogLink-Edge-${VERSION}-linux-arm64.zip"' in runs
    upload = _step_using(arm, "actions/upload-artifact")
    assert upload["with"]["name"] == "center-bundles-linux-arm64"


def test_macos_builds_and_verifies_native_packages() -> None:
    job = _job(_load_workflow(), "macos-export")
    assert job["runs-on"] == "macos-14"
    assert job["timeout-minutes"] == 90
    assert job["if"] == "${{ inputs.platforms == 'all' || inputs.platforms == 'macos' }}"
    assert job["environment"] == "${{ inputs.environment }}"
    text = _run_text(job)
    for required in (
        "MACOSX_DEPLOYMENT_TARGET=13.0", "--only client", "--only edge",
        '--edge-config-out "$EXPORT_DIR/edge.yaml"', "--platform macos-arm64",
        'keep = ("client-mcp-macos", "edge-macos")', "tools/verify_v2_packages.py",
        'for name in "$client" "$edge"', 'test "$(lipo -archs "$name")" = arm64',
        'codesign -dv --verbose=4 "$name"', 'codesign --verify --strict "$name"',
        'plutil -lint "$app/Contents/Info.plist"',
        'plutil -extract CFBundleExecutable raw "$app/Contents/Info.plist"',
        'test -x "$app/Contents/MacOS/launch"', 'sh -n "$app/Contents/MacOS/launch"',
        'test -x "$app/Contents/MacOS/../../../coglink-edge"',
    ):
        assert required in text
    notary = next(step for step in _steps(job) if "notarytool submit" in step.get("run", ""))
    assert all('"$app"' not in line and "--deep" not in line
               for line in text.splitlines() if "/codesign" not in line and "codesign " in line)
    assert 'for name in "$client" "$package/coglink-edge"' in notary["run"]
    assert 'ditto "$package" "$work/payload/edge"' in notary["run"]
    assert 'cp "$client" "$work/payload/coglink-client"' in notary["run"]
    assert "env.MACOS_SIGNING_IDENTITY != ''" in notary["if"]
    assert _step_using(job, "actions/upload-artifact")["with"]["name"] == "center-bundles-macos"


def test_publish_requires_selected_success_and_creates_private_release() -> None:
    workflow = _load_workflow()
    publish = _job(workflow, "publish")
    assert publish["needs"] == [
        "linux-export", "windows-export", "linux-arm-export", "macos-export",
    ]
    assert publish["permissions"] == {"contents": "write"}

    condition = str(publish["if"])
    assert "always()" in condition
    assert "needs.linux-arm-export" not in condition
    for job in ("linux-export", "windows-export", "macos-export"):
        assert f"needs.{job}.result == 'success'" in condition
        assert f"needs.{job}.result == 'skipped'" in condition

    download = _step_using(publish, "actions/download-artifact")
    assert "path" in download["with"]

    release = _step_using(publish, "softprops/action-gh-release")
    with_ = release["with"]
    assert with_["token"] == "${{ secrets.GITHUB_TOKEN }}"
    assert with_["tag_name"] == "${{ steps.release-tag.outputs.tag }}"
    assert with_["name"] == (
        "CogLink Clients v${{ inputs.version }} — "
        "${{ inputs.site }} — ${{ inputs.center_id }}"
    )
    assert with_["draft"] is False
    assert with_["prerelease"] is False
    assert with_["fail_on_unmatched_files"] is True
    assert "release/*.zip" in with_["files"]
    assert "release/SHA256SUMS" in with_["files"]
    assert "release/BUILD-REPORT.md" in with_["files"]
    assert "private" in with_["body"].lower()

    tag_steps = [step for step in _steps(publish) if step.get("id") == "release-tag"]
    assert len(tag_steps) == 1
    assert tag_steps[0]["env"]["DEFAULT_RELEASE_TAG"] == (
        "${{ inputs.site }}-clients-v${{ inputs.version }}-${{ inputs.center_id }}"
    )
    runs = _run_text(publish)
    assert "git check-ref-format" in runs
    assert "sha256sum -c SHA256SUMS" in runs


@pytest.mark.parametrize(
    ("platforms", "with_arm"),
    [
        ("all", True), ("all", False), ("linux", True), ("linux", False),
        ("windows", False), ("macos", False),
    ],
)
def test_publish_collects_and_hashes_optional_arm_archive(
    tmp_path: Path, platforms: str, with_arm: bool
) -> None:
    publish = _job(_load_workflow(), "publish")
    scripts = {step["name"]: step["run"] for step in _steps(publish) if "run" in step}
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    names = []
    if platforms in {"all", "linux"}:
        names.extend([
            "CogLink-Client-MCP-1.0-linux-x86_64.zip", "CogLink-Client-Skill-1.0.zip",
            "CogLink-Admin-1.0.zip", "CogLink-Edge-1.0-linux-x86_64.zip",
        ])
    if platforms in {"all", "windows"}:
        names.extend([
            "CogLink-Client-MCP-1.0-windows-x86_64.zip", "CogLink-Edge-1.0-windows-x86_64.zip",
        ])
    if platforms in {"all", "macos"}:
        names.extend([
            "CogLink-Client-MCP-1.0-macos-arm64.zip", "CogLink-Edge-1.0-macos-arm64.zip",
        ])
    if with_arm:
        names.append("CogLink-Edge-1.0-linux-arm64.zip")
    for name in names:
        (downloads / name).write_bytes(b"test archive")

    env = {
        "DOWNLOADS": str(downloads), "PLATFORMS": platforms, "VERSION": "1.0",
        "CENTER_ID": "test", "SITE": "test", "RELEASE_TAG_VALUE": "test",
        "GITHUB_SHA": "test", "GITHUB_REPOSITORY": "test", "GITHUB_RUN_ID": "test",
    }
    collect = subprocess.run(
        ["bash", "-c", scripts["Collect and validate release archives"]],
        env=env, cwd=tmp_path, check=True, capture_output=True, text=True,
    )
    assert ("::warning" in collect.stdout) == (platforms in {"all", "linux"} and not with_arm)
    subprocess.run(
        ["bash", "-c", scripts["Write aggregate report and checksums"]],
        env=env, cwd=tmp_path, check=True, capture_output=True, text=True,
    )
    sums = (tmp_path / "release" / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    assert [line.split()[1] for line in sums] == [*sorted(names), "BUILD-REPORT.md"]


def test_public_repository_is_rejected_before_export() -> None:
    workflow = _load_workflow()
    for name in ("linux-export", "linux-arm-export", "windows-export", "macos-export"):
        runs = _run_text(_job(workflow, name))
        assert "private repository required" in runs.lower()
        assert "::error" in runs


def test_embedded_bash_blocks_parse() -> None:
    workflow = _load_workflow()
    for job in workflow["jobs"].values():
        for index, step in enumerate(job["steps"]):
            if "run" not in step:
                continue
            result = subprocess.run(
                ["bash", "-n"],
                input=str(step["run"]),
                text=True,
                capture_output=True,
                check=False,
            )
            assert result.returncode == 0, f"{job['name']} step {index}: {result.stderr}"


def test_delivery_doc_covers_setup_dispatch_and_rotation() -> None:
    text = DOC.read_text(encoding="utf-8")
    for needle in (
        "CENTER_INFO_B64",
        "gh secret set CENTER_INFO_B64 --env center-delivery",
        "gh workflow run export-center-bundles.yml",
        "gh release download",
        "sha256sum -c SHA256SUMS",
        "private",
        "轮换",
        "client-skill",
        "windows-2022",
        "--no-sync",
        "--enrollment-template",
        "create-client-enrollment",
        "通用",
        "<site>-clients-v<version>-<center_id>",
    ):
        assert needle in text


def test_release_naming_doc_defines_site_first_scheme() -> None:
    text = NAMING_DOC.read_text(encoding="utf-8")
    for needle in (
        "<site>-center-v<version>",
        "<site>-clients-v<version>-<center_id>",
        "test-v<version>-<arch>",
        "CogLink Test Center v<version> — linux-<arch>",
        "站点隔离边界",
        "私有 Release 规则",
        "迁移说明",
    ):
        assert needle in text
