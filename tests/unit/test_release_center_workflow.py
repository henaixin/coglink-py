"""Center release workflow contract."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml
from tools.build_center_package import build_center_package
from tools.verify_v2_packages import DEFAULT_RELEASE, load_release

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


def test_release_center_workflow_inputs_and_job() -> None:
    workflow = _load_workflow()
    triggers = workflow.get("on", workflow.get(True))
    assert isinstance(triggers, dict)
    assert set(triggers) == {"workflow_dispatch", "push", "pull_request"}

    inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(inputs) == {
        "version",
        "arch",
        "public_url",
        "base_image",
        "ca_sha256",
        "validate_template_only",
        "release_tag",
        "center_id",
        "center_version",
        "environment",
    }
    assert inputs["version"]["required"] is True
    assert inputs["arch"] == {
        "description": "Center image architecture or admin export",
        "required": True,
        "default": "amd64",
        "type": "choice",
        "options": ["amd64", "arm64", "admin"],
    }
    assert inputs["public_url"] == {
        "description": "Center URL embedded in the package (defaults to the local listener)",
        "required": False,
        "default": "https://127.0.0.1:8080",
        "type": "string",
    }
    assert inputs["base_image"] == {
        "description": "Optional Docker base image override for Center builds",
        "required": False,
        "default": "python:3.12-slim",
        "type": "string",
    }
    assert inputs["release_tag"]["required"] is False

    assert workflow["permissions"] == {"contents": "read"}
    job = _job(workflow)
    assert job["runs-on"] == "ubuntu-latest"
    validate = workflow["jobs"]["validate-site-template"]
    for release_job, step_name in [
        (job, "Build center package"),
        (validate, "Validate release inputs"),
    ]:
        assert release_job["environment"] == "${{ inputs.environment || 'site-b' }}"
        step = _step_named(release_job, step_name)
        if release_job is validate:
            assert "CONFIG" in step["env"]
        assert "--center-info" not in step["run"]
    assert "--base-image \"$BASE_IMAGE\"" in _step_named(job, "Build center package")["run"]

    assert "needs" not in job
    assert "CA_CRT" not in str(job)
    assert "CA_SHA256" not in str(job)
    assert "--expect-ca-sha256" not in str(job)
    assert "inputs.arch == 'admin'" in workflow["jobs"]["preflight"]["if"]
    assert job["permissions"] == {"contents": "write"}
    text = str(job).lower()
    assert "tools/build_center_package.py" in text
    assert "gh release upload" in text
    assert "tools/export_skills_v2.py" not in text
    assert "--step admin" in str(workflow["jobs"]["build-admin"])
    assert "CONFIG.center_id" in str(validate["steps"])
    assert "CA_CRT" in str(validate["steps"])


@pytest.mark.parametrize("case", ["ok", "wrong-url", "no-url"])
def test_validate_center_dispatch_inputs(tmp_path, case):
    workflow = _load_workflow()
    step = _step_named(workflow["jobs"]["validate-site-template"], "Validate release inputs")
    result = subprocess.run(
        ["bash", "-c", 'uv() { "$TEST_PYTHON" "${@:4}"; }\n' + step["run"]],
        cwd=ROOT,
        env={
            **os.environ,
            "ARCH": "amd64",
            "CA_CRT": "",
            "CA_SHA256": "",
            "PUBLIC_URL": (
                "http://example.com"
                if case == "wrong-url"
                else "https://127.0.0.1:8080" if case == "no-url" else "https://example.com"
            ),
            "TEST_PYTHON": sys.executable,
            "VERSION": load_release(DEFAULT_RELEASE).group_version("center"),
        },
        text=True,
        capture_output=True,
        check=False,
        timeout=20,
    )
    assert (result.returncode == 0) == (case in {"ok", "no-url"}), result.stderr
    assert "BEGIN CERTIFICATE" not in result.stdout + result.stderr
    assert not list(tmp_path.iterdir())


def test_release_uploads_only_the_new_zip_and_waits_for_both_arches() -> None:
    job = _job(_load_workflow())
    upload_step = _step_named(job, "Upload center ZIP to Release")
    upload = upload_step["run"]
    assert 'gh release create "$RELEASE_TAG" --draft --target "$GITHUB_SHA"' in upload
    assert upload_step["env"]["PACKAGE"] == (
        "dist/${{ inputs.version }}/"
        "CogLink-Center-${{ inputs.version }}-linux-${{ inputs.arch }}.zip"
    )
    assert 'gh release upload "$RELEASE_TAG" "$PACKAGE"' in upload
    assert "--clobber" not in upload
    publish = _step_named(job, "Publish complete center release")["run"]
    assert "for arch in amd64 arm64" in publish
    assert 'gh release edit "$RELEASE_TAG" --draft=false' in publish


def test_aggregation_downloads_and_combines_all_center_zips() -> None:
    run = str(
        _step_named(_job(_load_workflow()), "Aggregate release checksums and build report")[
            "run"
        ]
    )

    assert 'gh release download "$RELEASE_TAG_VALUE"' in run
    assert "--pattern 'CogLink-Center-*.zip'" in run
    assert "find \"$release_dir\" -maxdepth 1 -type f -name 'CogLink-Center-*.zip'" in run
    assert "mapfile -d '' -t zips" in run
    assert 'current_zip="CogLink-Center-${VERSION}-linux-${ARCH}.zip"' in run
    assert 'sha256sum "$release_dir/$name"' in run
    assert 'sha256sum "${zips[@]}" BUILD-REPORT.md | LC_ALL=C sort -k2,2 > SHA256SUMS' in run
    assert 'sha256sum -c SHA256SUMS' in run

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
def test_aggregation_shell_builds_combined_manifests(tmp_path: Path) -> None:
    run = str(
        _step_named(_job(_load_workflow()), "Aggregate release checksums and build report")[
            "run"
        ]
    )

    assets = tmp_path / "assets"
    assets.mkdir()
    amd64_name = "CogLink-Center-1.4.0-linux-amd64.zip"
    arm64_name = "CogLink-Center-1.4.0-linux-arm64.zip"
    payloads = {
        amd64_name: b"amd64 package payload\n",
        arm64_name: b"arm64 package payload\n",
    }
    for name, payload in payloads.items():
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
          cp "$1" "$FAKE_UPLOAD_DIR"/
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

    build_dir = tmp_path / "dist" / "1.4.0"
    build_dir.mkdir(parents=True)
    (build_dir / arm64_name).write_bytes(payloads[arm64_name])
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
            "ARCH": "arm64",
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
        cwd=tmp_path,
        env=env,
    )
    assert result.returncode == 0, result.stderr

    assert {path.name for path in uploads.iterdir()} == {"SHA256SUMS", "BUILD-REPORT.md"}
    sums = (uploads / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    assert [line.split("  ", 1)[1] for line in sums] == [
        "BUILD-REPORT.md",
        amd64_name,
        arm64_name,
    ]
    hashes = {name: digest for digest, name in (line.split("  ", 1) for line in sums)}
    assert hashes[amd64_name] == hashlib.sha256(payloads[amd64_name]).hexdigest()
    assert hashes[arm64_name] == hashlib.sha256(payloads[arm64_name]).hexdigest()
    assert hashes["BUILD-REPORT.md"] == hashlib.sha256(
        (uploads / "BUILD-REPORT.md").read_bytes()
    ).hexdigest()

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
    assert "download v1.4.0" in gh_log
    assert "upload v1.4.0 clobber=1 files=SHA256SUMS BUILD-REPORT.md" in gh_log


def test_workflow_does_not_echo_secret_material() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    lowered = text.lower()
    aggregation = str(
        _step_named(_job(_load_workflow()), "Aggregate release checksums and build report")[
            "run"
        ]
    ).lower()

    assert "set -x" not in lowered
    for secret in ("config", "ca_crt"):
        assert f'echo "${secret}"' not in lowered
        assert f'echo "${{{secret}}}"' not in lowered
    assert "ca_source" not in lowered
    assert "ca_cert_b64" not in aggregation
    assert "ca_file" not in aggregation
    assert "secrets." not in aggregation


def test_embedded_bash_blocks_parse() -> None:
    workflow = _load_workflow()
    for job_id, job in workflow["jobs"].items():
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
            assert result.returncode == 0, f"{job_id} step {index}: {result.stderr}"


@pytest.mark.parametrize("suffix", ["", "-manual"])
def test_admin_dispatch_derives_center_metadata_from_environment(
    tmp_path: Path, suffix: str
) -> None:
    workflow = _load_workflow()
    step = next(
        step
        for step in workflow["jobs"]["prepare-admin"]["steps"]
        if step.get("name") == "Validate dispatch inputs"
    )
    assert "PRIVATE_REPO" not in step["env"]
    version = load_release(DEFAULT_RELEASE).group_version("center")
    center_id = "01M8BRG6CXZ1GEE5CCFVXZQ3V8"
    base_tag = f"center-v{version}-admin-{center_id}"
    result = subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=ROOT,
        env={
            **os.environ,
            "CA_SHA256": "",
            "VERSION": version,
            "CENTER_ID_INPUT": "",
            "CONFIG": f"center_id: {center_id}\n",
            "ENVIRONMENT": "site-c",
            "CA_CRT": (ROOT / "ops/packaging/certs/coglink-center-ca.crt").read_text(),
            "RELEASE_TAG": base_tag + suffix if suffix else "",
            "GITHUB_OUTPUT": str(tmp_path / "github-output"),
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    output = (tmp_path / "github-output").read_text()
    assert f"tag={base_tag}{suffix or '-site-c'}" in output.splitlines()
    assert f"center_id={center_id}" in output
    assert "ca_sha256=" in output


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


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="requires Linux release shell")
@pytest.mark.parametrize(
    "scenario", ["new", "matching", "different", "missing digest", "published"]
)
def test_center_upload_reuses_only_matching_digest(tmp_path: Path, scenario: str) -> None:
    upload = _step_named(_job(_load_workflow()), "Upload center ZIP to Release")["run"]
    package = tmp_path / "CogLink-Center-2.1.0-linux-amd64.zip"
    package.write_bytes(b"test package")
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    existing = {
        "new": "",
        "published": "",
        "matching": f"sha256:{digest}",
        "different": f"sha256:{'0' * 64}",
        "missing digest": "missing digest",
    }[scenario]
    marker = tmp_path / "uploaded"
    fake_gh = r'''
gh() {
  case "$2:${5:-}" in
    view:tagName) ;;
    view:isDraft) printf '%s\n' "$DRAFT" ;;
    view:assets) printf '%s\n' "$EXISTING_DIGEST" ;;
    upload:*) touch "$UPLOAD_MARKER" ;;
    *) return 2 ;;
  esac
}
'''
    result = subprocess.run(
        ["bash", "-c", fake_gh + upload],
        env={
            **os.environ,
            "RELEASE_TAG": "center-v2.1.0",
            "PACKAGE": str(package),
            "EXISTING_DIGEST": existing,
            "DRAFT": "false" if scenario == "published" else "true",
            "UPLOAD_MARKER": str(marker),
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert marker.exists() == (scenario == "new")
    if scenario == "matching":
        assert f"Reusing {package.name} with matching SHA-256 ({digest})." in result.stdout
    if scenario in {"different", "missing digest"}:
        assert result.returncode == 1
        assert "already exists with a different or unavailable digest" in result.stderr
    elif scenario == "published":
        assert result.returncode == 1
        assert "Cannot add" in result.stderr
    else:
        assert result.returncode == 0, result.stderr


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="requires Linux release shell")
@pytest.mark.parametrize(
    "scenario", ["matching", "legacy-ca", "mixed-url"]
)
def test_publish_verifies_both_downloaded_center_arches(tmp_path: Path, scenario: str) -> None:
    publish = _step_named(_job(_load_workflow()), "Publish complete center release")["run"]
    version = load_release(DEFAULT_RELEASE).version
    assets = tmp_path / "assets"
    image = tmp_path / "fixture.tar"
    image.write_bytes(b"fixture image")
    for arch in ("amd64", "arm64"):
        is_second = arch == "arm64"
        archive = build_center_package(
            arch=arch,
            version=version,
            out=assets,
            image_tar=image,
            public_url="https://center.example.com",
        )
        if scenario == "legacy-ca" and is_second:
            with zipfile.ZipFile(archive, "a") as bundle:
                bundle.writestr(f"{archive.stem}/images/certs/coglink-center-ca.crt", "fixture CA")
        if scenario == "mixed-url" and is_second:
            altered_archive = tmp_path / archive.name
            with zipfile.ZipFile(archive) as original, zipfile.ZipFile(altered_archive, "w") as new:
                for entry in original.infolist():
                    data = original.read(entry)
                    if entry.filename.endswith("/center.yaml.example"):
                        data = data.replace(b"center.example.invalid", b"other.example.com")
                    new.writestr(entry, data)
            altered_archive.replace(archive)
    report = assets / "BUILD-REPORT.md"
    report.write_text("fixture report\n", encoding="utf-8")
    files = sorted(assets.iterdir(), key=lambda file: file.name)
    (assets / "SHA256SUMS").write_text(
        "".join(
            f"{hashlib.sha256(file.read_bytes()).hexdigest()}  {file.name}\n" for file in files
        ),
        encoding="utf-8",
    )
    fake_commands = r'''
gh() {
  case "$2" in
    view) printf '%s\n' "$ASSETS"/* | xargs -n1 basename ;;
    download) cp "$ASSETS"/* "$5/" ;;
    edit) touch "$PUBLISHED" ;;
    *) return 2 ;;
  esac
}
uv() { [[ "$1 $2 $3" == 'run --frozen --no-sync' ]] && "$TEST_PYTHON" "${@:5}"; }
'''
    published = tmp_path / "published"
    result = subprocess.run(
        ["bash", "-c", fake_commands + publish],
        cwd=ROOT,
        env={
            **os.environ,
            "ASSETS": str(assets),
            "PUBLISHED": str(published),
            "TEST_PYTHON": sys.executable,
            "RELEASE_TAG": f"center-v{version}",
            "VERSION": version,
            "PUBLIC_URL": "https://center.example.com:443",
        },
        text=True,
        capture_output=True,
        check=False,
    )
    if scenario == "matching":
        assert result.returncode == 0, result.stdout + result.stderr
        assert "OK   2 package(s)" in result.stdout
        assert published.exists()
    else:
        assert result.returncode != 0
        assert not published.exists()
        assert f"OK   CogLink-Center-{version}-linux-amd64.zip" in result.stdout
        assert f"FAIL CogLink-Center-{version}-linux-arm64.zip" in result.stdout
        expected = {
            "legacy-ca": "images/certs/coglink-center-ca.crt",
            "mixed-url": "center.yaml.example.server.public_url 不匹配",
        }[scenario]
        assert expected in result.stdout
