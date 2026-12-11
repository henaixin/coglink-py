"""Center release workflow contract."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "release-center.yml"
DOC = ROOT / "docs" / "deployment" / "CI-CD-center.md"


def _load_workflow() -> dict[str, Any]:
    loaded = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def _job(workflow: dict[str, Any]) -> dict[str, Any]:
    job = workflow["jobs"]["release-center"]
    assert isinstance(job, dict)
    return job


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    steps = job["steps"]
    assert isinstance(steps, list)
    return steps


def _step_named(job: dict[str, Any], name: str) -> dict[str, Any]:
    matches = [step for step in _steps(job) if step.get("name") == name]
    assert len(matches) == 1
    return matches[0]


def _step_using(job: dict[str, Any], action: str) -> dict[str, Any]:
    matches = [step for step in _steps(job) if action in str(step.get("uses", ""))]
    assert len(matches) == 1
    return matches[0]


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
    assert set(workflow["jobs"]) == {"release-center", "build-skills"}
    job = _job(workflow)
    assert job["runs-on"] == "ubuntu-latest"

    text = WORKFLOW.read_text(encoding="utf-8").lower()
    assert "tools/build_center_package.py" in text
    assert "softprops/action-gh-release" in text
    admin = workflow["jobs"]["build-skills"]
    assert admin["if"] == "inputs.arch == 'amd64'"
    assert admin["name"].endswith("(amd64)")
    assert admin["environment"] == "center-delivery"
    assert job["needs"] == "build-skills"
    assert "needs.build-skills.result == 'success'" in job["if"]
    assert "inputs.arch == 'arm64' && needs.build-skills.result == 'skipped'" in job["if"]
    assert _step_named(admin, "Export and verify admin skill")["env"]["CENTER_INFO_B64"] == (
        "${{ secrets.CENTER_INFO_B64 }}"
    )
    assert "--only admin" in _step_named(admin, "Export and verify admin skill")["run"]
    assert _step_named(job, "Download admin skill")["if"] == "inputs.arch == 'amd64'"


def test_release_action_uploads_only_the_new_zip() -> None:
    release = _step_using(_job(_load_workflow()), "softprops/action-gh-release")
    with_ = release["with"]
    files = str(with_["files"]).strip().splitlines()

    assert files == [
        "dist/${{ inputs.version }}/"
        "CogLink-Center-${{ inputs.version }}-linux-${{ inputs.arch }}.zip"
    ]
    assert "SHA256SUMS" not in with_["files"]
    assert "BUILD-REPORT.md" not in with_["files"]
    assert with_["token"] == "${{ secrets.GITHUB_TOKEN }}"
    assert with_["tag_name"] == "${{ steps.release-tag.outputs.tag }}"
    assert with_["fail_on_unmatched_files"] is True
    assert with_["overwrite_files"] is True
    assert with_["draft"] is False
    assert with_["prerelease"] is False
    assert "private" in with_["body"].lower()


def test_aggregation_downloads_and_combines_all_center_zips() -> None:
    run = str(
        _step_named(_job(_load_workflow()), "Aggregate release checksums and build report")["run"]
    )

    assert 'gh release download "$RELEASE_TAG_VALUE"' in run
    assert "--pattern 'CogLink-Center-*.zip'" in run
    assert "--pattern 'CogLink-Admin-*.zip'" in run
    assert "mapfile -d '' -t zips" in run
    assert 'current_zip="CogLink-Center-${VERSION}-linux-${ARCH}.zip"' in run
    assert 'sha256sum "$release_dir/$name"' in run
    assert 'sha256sum "${zips[@]}" BUILD-REPORT.md | LC_ALL=C sort -k2,2 > SHA256SUMS' in run
    assert "sha256sum -c SHA256SUMS" in run

    for field in ("version:", "release_tag:", "public_url:", "commit:", "platforms:", "SHA-256"):
        assert field in run

    assert 'gh release upload "$RELEASE_TAG_VALUE"' in run
    assert '"$release_dir/SHA256SUMS"' in run
    assert '"$release_dir/BUILD-REPORT.md"' in run
    assert "--clobber" in run
    assert "gh release delete" not in run
    assert "--public" not in run


@pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="aggregation shell uses Linux sha256sum/find behavior",
)
@pytest.mark.parametrize(
    ("arch", "has_admin"), [("arm64", False), ("arm64", True), ("amd64", True)]
)
def test_aggregation_shell_builds_combined_manifests(
    tmp_path: Path, arch: str, has_admin: bool
) -> None:
    run = str(
        _step_named(_job(_load_workflow()), "Aggregate release checksums and build report")["run"]
    )

    assets = tmp_path / "assets"
    assets.mkdir()
    amd64_name = "CogLink-Center-1.4.0-linux-amd64.zip"
    arm64_name = "CogLink-Center-1.4.0-linux-arm64.zip"
    admin_name = "CogLink-Admin-1.4.0.zip"
    payloads = {
        amd64_name: b"amd64 package payload\n",
        arm64_name: b"arm64 package payload\n",
    }
    if has_admin:
        payloads[admin_name] = b"admin package payload\n"
    for name, payload in payloads.items():
        if arch == "amd64" and name == admin_name:
            admin_delivery = tmp_path / "admin-delivery"
            admin_delivery.mkdir()
            (admin_delivery / name).write_bytes(payload)
        else:
            (assets / name).write_bytes(payload)

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_gh = fake_bin / "gh"
    fake_gh.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
test "${1:-}" = "release"
shift
action="${1:-}"
shift
case "$action" in
  download)
    tag="$1"
    shift
    out=""
    while (($#)); do
      case "$1" in
        --repo|--pattern)
          shift 2
          ;;
        --dir)
          out="$2"
          shift 2
          ;;
        *)
          echo "unexpected download argument: $1" >&2
          exit 2
          ;;
      esac
    done
    test -n "$out"
    cp "$FAKE_RELEASE_ASSETS"/*.zip "$out"/
    printf 'download %s\\n' "$tag" >> "$FAKE_GH_LOG"
    ;;
  upload)
    tag="$1"
    shift
    clobber=0
    files=()
    while (($#)); do
      case "$1" in
        --repo)
          shift 2
          ;;
        --clobber)
          clobber=1
          shift
          ;;
        *)
          if [[ "$1" == *.zip ]]; then
            cp "$1" "$FAKE_RELEASE_ASSETS"/
          else
            cp "$1" "$FAKE_UPLOAD_DIR"/
          fi
          files+=("$(basename "$1")")
          shift
          ;;
      esac
    done
    printf 'upload %s clobber=%s files=%s\\n' \
      "$tag" "$clobber" "${files[*]}" >> "$FAKE_GH_LOG"
    ;;
  *)
    echo "unexpected gh release command: $action" >&2
    exit 2
    ;;
esac
""",
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)

    uploads = tmp_path / "uploads"
    uploads.mkdir()
    log = tmp_path / "gh.log"
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
            "RUNNER_TEMP": str(runner_temp),
            "VERSION": "1.4.0",
            "ARCH": arch,
            "PUBLIC_URL": "https://center.example.com:10443",
            "RELEASE_TAG_VALUE": "v1.4.0",
            "GITHUB_SHA": "a" * 40,
            "GITHUB_REPOSITORY": "example/coglink",
            "GITHUB_RUN_ID": "12345",
            "FAKE_RELEASE_ASSETS": str(assets),
            "FAKE_UPLOAD_DIR": str(uploads),
            "FAKE_GH_LOG": str(log),
        }
    )

    result = subprocess.run(
        ["bash", "-c", run],
        text=True,
        capture_output=True,
        check=False,
        env=env,
        cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr

    assert {path.name for path in uploads.iterdir()} == {"SHA256SUMS", "BUILD-REPORT.md"}
    sums = (uploads / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    assert [line.split("  ", 1)[1] for line in sums] == [
        "BUILD-REPORT.md",
        *([admin_name] if has_admin else []),
        amd64_name,
        arm64_name,
    ]
    hashes = {name: digest for digest, name in (line.split("  ", 1) for line in sums)}
    if has_admin:
        assert hashes[admin_name] == hashlib.sha256(payloads[admin_name]).hexdigest()
    else:
        assert admin_name not in hashes
    assert hashes[amd64_name] == hashlib.sha256(payloads[amd64_name]).hexdigest()
    assert hashes[arm64_name] == hashlib.sha256(payloads[arm64_name]).hexdigest()
    assert (
        hashes["BUILD-REPORT.md"]
        == hashlib.sha256((uploads / "BUILD-REPORT.md").read_bytes()).hexdigest()
    )

    report = (uploads / "BUILD-REPORT.md").read_text(encoding="utf-8")
    assert "- version: `1.4.0`" in report
    assert "- release_tag: `v1.4.0`" in report
    assert "- public_url: `https://center.example.com:10443`" in report
    assert f"- commit: `{'a' * 40}`" in report
    assert "- platforms: `linux-amd64, linux-arm64`" in report
    assert f"| `linux-amd64` | `{amd64_name}` | `{hashes[amd64_name]}` |" in report
    assert f"| `linux-arm64` | `{arm64_name}` | `{hashes[arm64_name]}` |" in report
    assert "CA certificate and all token material are intentionally omitted." in report
    assert "ca_cert_b64" not in report.lower()

    gh_log = log.read_text(encoding="utf-8")
    assert (f"upload v1.4.0 clobber=1 files={admin_name}" in gh_log) == (arch == "amd64")
    assert "download v1.4.0" in gh_log
    assert "upload v1.4.0 clobber=1 files=SHA256SUMS BUILD-REPORT.md" in gh_log


def test_workflow_does_not_echo_secret_material() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    lowered = text.lower()
    aggregation = str(
        _step_named(_job(_load_workflow()), "Aggregate release checksums and build report")["run"]
    ).lower()

    assert "set -x" not in lowered
    assert 'echo "$ca_cert_b64"' not in lowered
    assert 'echo "${ca_cert_b64}"' not in lowered
    assert "ca_source" not in lowered
    assert "ca_cert_b64" not in aggregation
    assert "ca_file" not in aggregation
    assert "secrets." not in aggregation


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


def test_delivery_doc_covers_combined_download_and_verification() -> None:
    text = DOC.read_text(encoding="utf-8")
    for needle in (
        "先跑 amd64",
        "再跑 arm64",
        "全部 `CogLink-Center-*.zip`",
        "--clobber",
        "gh release download",
        "--pattern 'CogLink-Center-*.zip'",
        "sha256sum -c SHA256SUMS",
        "BUILD-REPORT.md",
    ):
        assert needle in text
