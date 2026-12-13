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
    assert inputs["platforms"]["options"] == ["all", "linux", "windows"]
    assert inputs["environment"] == {
        "description": (
            "GitHub Environment with CENTER_INFO_PUBLIC_B64 and ADMIN_TOKEN "
            "(private Linux Admin export only)"
        ),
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
        "linux-export", "linux-arm-export", "build-putty", "windows-export",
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
    assert text.count("${{ secrets.CENTER_INFO_PUBLIC_B64 }}") == 3
    assert "CENTER_INFO_PUBLIC_B64 missing" in text
    assert "CENTER_INFO_B64" not in text
    assert text.count("${{ secrets.ADMIN_TOKEN }}") == 1
    assert "0o600" in text
    assert "chmod 600" in text

    lowered = text.lower()
    assert "set -x" not in lowered
    assert 'echo "$center_info_public_b64"' not in lowered
    assert "printf '%s' \"$center_info_public_b64\"" not in lowered
    assert "echo ${center_info_public_b64}" not in lowered

    for name in ("linux-export", "linux-arm-export", "windows-export"):
        job = _job(workflow, name)
        decode_steps = [
            step for step in _steps(job) if "decode center info" in str(step.get("name", ""))
        ]
        assert len(decode_steps) == 1
        env = decode_steps[0]["env"]
        assert env["CENTER_INFO_PUBLIC_B64"] == "${{ secrets.CENTER_INFO_PUBLIC_B64 }}"
        assert env["ENVIRONMENT_NAME"] == "${{ inputs.environment }}"


def test_linux_exports_only_linux_components_and_verifies_subset() -> None:
    workflow = _load_workflow()
    linux = _job(workflow, "linux-export")
    runs = _run_text(linux)

    assert "uv run --frozen --all-extras python tools/build.py --v2 --only client" in runs
    assert "tools/export_edge_v2.py" in runs
    assert "--binary dist/coglink-client" in runs
    assert "--platform linux-x86_64" in runs
    assert '--only edge' in runs
    # 2.1.0（CORE-59）：edge 二进制不内嵌配置，包内 `edge.yaml` 由导出器渲染。
    assert "--edge-config" not in runs
    assert "--edge-config-out" not in runs
    assert '--edge-name "$SITE"' in runs
    assert "tools/export_client_mcp_v2.py" in runs
    assert "--enrollment-template --require-token-free" in runs
    assert runs.count("--edge-token-placeholder --require-token-free") == 1
    assert '--client-name "$SITE"' not in runs
    assert "--step client-skill --require-token-free" in runs
    admin_step = next(
        step for step in _steps(linux) if step["name"] == "Export Linux Admin package"
    )
    assert linux["env"]["INCLUDE_ADMIN"] == "${{ github.event.repository.private }}"
    assert admin_step["if"] == "${{ env.INCLUDE_ADMIN == 'true' }}"
    assert admin_step["env"] == {"ADMIN_TOKEN": "${{ secrets.ADMIN_TOKEN }}"}
    assert '--admin-token-file "$token_file"' in admin_step["run"]
    assert "umask 077" in admin_step["run"]
    assert "tools/verify_v2_packages.py" in runs
    assert '--expect-center-id "$CENTER_ID"' in runs
    assert 'keep = ("client-mcp-linux", "client-skill", "edge-linux")' in runs
    assert 'if os.environ.get("INCLUDE_ADMIN") == "true":\n    keep += ("admin",)' in runs
    assert "dist/coglink-client.exe" not in runs
    assert "windows-x86_64" not in runs


def test_windows_builds_native_binaries_and_keeps_pyside6() -> None:
    workflow = _load_workflow()
    windows = _job(workflow, "windows-export")
    runs = _run_text(windows)

    assert '.venv/Scripts/python.exe' in runs
    assert 'uv pip install --python "$py" "PySide6>=6.6"' in runs
    assert "uv run --frozen --no-sync python tools/build.py --v2 --only client" in runs
    assert "dist/coglink-client.exe" in runs
    assert "--platform windows-x86_64" in runs
    assert "uv run --frozen --no-sync python tools/build.py" in runs
    assert "--only edge" in runs
    # 2.1.0（CORE-59）：同上，配置只进包，不进二进制。
    assert "--edge-config" not in runs
    assert "--edge-config-out" not in runs
    assert '--edge-name "$SITE"' in runs
    assert "dist/coglink-edge.exe" in runs
    assert "tools/export_client_mcp_v2.py" in runs
    assert "--enrollment-template --require-token-free" in runs
    assert runs.count("--edge-token-placeholder --require-token-free") == 1
    assert '--client-name "$SITE"' not in runs
    assert "tools/export_edge_v2.py" in runs
    assert 'keep = ("client-mcp-windows", "edge-windows")' in runs
    assert "tools/export_skills_v2.py" not in runs
    assert "tools/export_client_mcp_v2.py" in runs
    assert "tools/verify_v2_packages.py" in runs
    assert '.venv/Scripts/python.exe' in runs


def test_windows_putty_payload_is_required_in_ci() -> None:
    workflow = _load_workflow()
    putty = _job(workflow, "build-putty")
    windows = _job(workflow, "windows-export")
    assert putty["runs-on"] == "ubuntu-latest"
    assert putty["if"] == windows["if"]
    assert windows["needs"] == "build-putty"
    assert "gcc-mingw-w64-x86-64" in _run_text(putty)
    assert "python3 tools/build_putty.py" in _run_text(putty)
    save = _step_using(putty, "actions/cache/save")
    restore = _step_using(windows, "actions/cache/restore")
    assert (save["name"], save["uses"]) == ("Save Windows PuTTY", "actions/cache/save@v4")
    assert (restore["name"], restore["uses"]) == (
        "Restore Windows PuTTY", "actions/cache/restore@v4",
    )
    assert save["with"] == {
        "path": "build/putty/win64",
        "key": "coglink-putty-${{ github.run_id }}-${{ github.run_attempt }}",
        "enableCrossOsArchive": True,
    }
    assert restore["with"] == {**save["with"], "fail-on-cache-miss": True}
    windows_steps = [step["name"] for step in _steps(windows)]
    assert windows_steps.index(restore["name"]) < windows_steps.index(
        "Check Windows PuTTY payload"
    )
    runs = _run_text(windows)
    assert "tools/fetch_openssh.py" not in runs
    assert "--ssh-dir" not in runs
    assert "--putty-dir build/putty/win64" in runs
    assert runs.index("--putty-dir") < runs.index("archive.namelist()")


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


def test_publish_requires_selected_success_and_creates_release() -> None:
    workflow = _load_workflow()
    publish = _job(workflow, "publish")
    assert publish["needs"] == [
        "linux-export", "windows-export", "linux-arm-export",
    ]
    assert publish["permissions"] == {"contents": "write"}
    assert publish["env"]["INCLUDE_ADMIN"] == "${{ github.event.repository.private }}"

    condition = str(publish["if"])
    assert "always()" in condition
    assert "needs.linux-arm-export" not in condition
    for job in ("linux-export", "windows-export"):
        assert f"needs.{job}.result == 'success'" in condition
        assert f"needs.{job}.result == 'skipped'" in condition

    restores = [step for step in _steps(publish) if step.get("uses") == "actions/cache/restore@v4"]
    assert len(restores) == 3
    for job, platform, bundle in (
        ("linux-export", "linux", "Linux bundles"),
        ("linux-arm-export", "linux-arm64", "Linux ARM64 bundle"),
        ("windows-export", "windows", "Windows bundles"),
    ):
        save = _step_using(_job(workflow, job), "actions/cache/save")
        assert (save["name"], save["uses"]) == (f"Save {bundle}", "actions/cache/save@v4")
        expected = {
            "path": f"downloaded-center-bundles/{platform}",
            "key": "center-bundles-${{ github.run_id }}-${{ github.run_attempt }}-" + platform,
        }
        if platform == "windows":
            expected["enableCrossOsArchive"] = True
        assert save["with"] == expected
        restore = next(step for step in restores if step["name"] == f"Restore {bundle}")
        assert restore["if"] == "${{ needs." + job + ".result == 'success' }}"
        assert restore["with"] == {**expected, "fail-on-cache-miss": True}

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
        ("windows", False),
    ],
)
@pytest.mark.parametrize("private", [False, True], ids=["public", "private"])
def test_publish_collects_and_hashes_expected_archives(
    tmp_path: Path, platforms: str, with_arm: bool, private: bool
) -> None:
    publish = _job(_load_workflow(), "publish")
    scripts = {step["name"]: step["run"] for step in _steps(publish) if "run" in step}
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    bundle_names = {}
    admin_archive = "CogLink-Admin-1.0.zip"
    if platforms in {"all", "linux"}:
        bundle_names["linux"] = [
            "CogLink-Client-MCP-1.0-linux-x86_64.zip", "CogLink-Client-Skill-1.0.zip",
            "CogLink-Edge-1.0-linux-x86_64.zip",
        ]
        if private:
            bundle_names["linux"].append(admin_archive)
    if platforms in {"all", "windows"}:
        bundle_names["windows"] = [
            "CogLink-Client-MCP-1.0-windows-x86_64.zip", "CogLink-Edge-1.0-windows-x86_64.zip",
        ]
    if with_arm:
        bundle_names["linux-arm64"] = ["CogLink-Edge-1.0-linux-arm64.zip"]
    for platform, names in bundle_names.items():
        restored = tmp_path / "downloaded-center-bundles" / platform
        restored.mkdir(parents=True)
        for name in names:
            (restored / name).write_bytes(b"test archive")

    subprocess.run(
        ["bash", "-c", scripts["Move restored bundles to the download directory"]],
        env={"RUNNER_TEMP": str(runner_temp)}, cwd=tmp_path, check=True,
    )

    env = {
        "DOWNLOADS": str(runner_temp / "downloaded-center-bundles"),
        "PLATFORMS": platforms, "VERSION": "1.0",
        "INCLUDE_ADMIN": str(private).lower(),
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
    expected_names = sorted(name for names in bundle_names.values() for name in names)
    assert [line.split()[1] for line in sums] == [*expected_names, "BUILD-REPORT.md"]

    if not private:
        restored = Path(env["DOWNLOADS"]) / next(iter(bundle_names))
        (restored / admin_archive).write_bytes(b"unexpected archive")
        collect = subprocess.run(
            ["bash", "-c", scripts["Collect and validate release archives"]],
            env=env, cwd=tmp_path, check=False, capture_output=True, text=True,
        )
        assert collect.returncode == 1
        assert "Unexpected release assets" in collect.stderr


def test_export_workflow_does_not_gate_on_repository_visibility() -> None:
    workflow = _load_workflow()
    for name in ("linux-export", "linux-arm-export", "windows-export"):
        runs = _run_text(_job(workflow, name)).lower()
        assert "private repository" not in runs
        assert "requires a private repository" not in runs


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
        "gh workflow run client.yml",
        "gh workflow run edge-linux.yml",
        "gh workflow run edge-windows.yml",
        '-f center_version="$CENTER_VERSION"',
        "自 2026-12-11 起弃用",
        "gh release download",
        "sha256sum -c SHA256SUMS",
        "private",
        "轮换",
        "client-skill",
        "Windows x86_64",
        "manylinux_2_28",
        "create-client-enrollment",
        "通用",
        "client-v<version>",
        "edge-linux-v<version>",
        "edge-windows-v<version>",
    ):
        assert needle in text


def test_release_naming_doc_defines_site_first_scheme() -> None:
    text = NAMING_DOC.read_text(encoding="utf-8")
    for needle in (
        "site-b-center-v<version>",
        "site-b-clients-v<version>-<center_id>",
        "test-v<version>-<arch>",
        "CogLink Test Center v<version> — linux-<arch>",
        "包的归属",
        "私有 Release 规则",
        "迁移说明",
    ):
        assert needle in text
