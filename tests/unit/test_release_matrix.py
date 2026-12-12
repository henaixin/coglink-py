"""Static release contracts and regression tests for their shared checker."""

import hashlib
import os
import shutil
import subprocess

import pytest
from tools.check_release_matrix import MAP, ROOT, check, load_yaml


def test_release_matrix():
    _, errors = check(ROOT)
    assert not errors, errors


def test_actions_artifacts_have_explicit_retention():
    workflows = ROOT / ".github/workflows"
    release_workflows = {"release-center.yml"}
    violations = []
    for path in sorted(workflows.iterdir()):
        if path.suffix not in {".yml", ".yaml"}:
            continue
        expected = 3 if path.name in release_workflows else 1
        for job_name, job in load_yaml(path).get("jobs", {}).items():
            for index, step in enumerate(job.get("steps", []), start=1):
                if step.get("uses", "").startswith("actions/upload-artifact@"):
                    actual = step.get("with", {}).get("retention-days")
                    if type(actual) is not int or actual != expected:
                        violations.append(
                            f"{path.name}:{job_name} step {index}: "
                            f"expected retention-days {expected}, got {actual!r}"
                        )
    assert not violations, "\n".join(violations)


def test_windows_edge_restores_putty_from_the_producer_attempt():
    jobs = load_yaml(ROOT / ".github/workflows/edge.yml")["jobs"]
    producer = jobs["build-putty"]
    consumer = jobs["build-edge-windows"]
    save = next(
        step for step in producer["steps"] if step.get("uses", "").startswith("actions/cache/save@")
    )
    restore = next(
        step
        for step in consumer["steps"]
        if step.get("uses", "").startswith("actions/cache/restore@")
    )

    assert "build-putty" in consumer["needs"]
    assert restore["with"]["key"] == "${{ needs.build-putty.outputs.cache_key }}"
    assert producer["outputs"]["cache_key"] == "${{ steps.cache-key.outputs.key }}"
    assert save["with"]["key"] == producer["outputs"]["cache_key"]


@pytest.fixture
def release_tree(tmp_path):
    shutil.copytree(ROOT / ".github/workflows", tmp_path / ".github/workflows")
    (tmp_path / "tools").mkdir()
    for filename in (MAP, "release.yaml", "release-v1.yaml", "tools/build_center_arm64.sh"):
        shutil.copyfile(ROOT / filename, tmp_path / filename)
    return tmp_path


@pytest.mark.parametrize(
    ("file", "old", "new", "expected"),
    [
        (MAP, "  edge-windows:", "  ghost:", "C1 edge-windows"),
        (MAP, "  edge-windows:", "  admin:", "duplicate YAML key"),
        (MAP, "job: build-edge-windows", "job: missing", "C2 edge-windows"),
        (MAP, "target: linux-arm64", "target: linux-armv7", "C3 edge-linux-arm64"),
        (
            ".github/workflows/edge.yml",
            "- target: linux-arm64",
            "- target: linux-armv7",
            "C3 edge-linux-arm64",
        ),
        (
            ".github/workflows/client.yml",
            "packages/CogLink-Admin-",
            "packages/CogLink-Admins-",
            "C4 admin",
        ),
        ("release.yaml", "platform: linux-amd64", "platform: linux-x86_64", "C5 center-amd64"),
        (".github/workflows/client.yml", "on:\n", "on:\n  push:\n", "C6 expected only"),
        (
            ".github/workflows/client.yml",
            "needs: prepare",
            "needs: release-center",
            "C7 build-client-linux",
        ),
        (
            ".github/workflows/ci.yml",
            "run: python3 tools/check_repo_secrets.py --root .",
            "run: gh release upload",
            "C8",
        ),
        (
            ".github/workflows/export-center-bundles.yml",
            "on:\n",
            "on:\n  push:\n",
            "C9 deprecated workflow",
        ),
        (
            MAP,
            "job: build-edge-windows, value: {}",
            "job: build-edge-linux, value: {target: linux-arm64}",
            "C1 edge-windows",
        ),
    ],
)
def test_rejects_release_drift(release_tree, file, old, new, expected):
    path = release_tree / file
    original = path.read_text(encoding="utf-8")
    assert old in original
    path.write_text(original.replace(old, new, 1), encoding="utf-8")
    _, errors = check(release_tree)
    assert any(expected in error["message"] for error in errors), errors


def test_active_files_use_site_b():
    # Historical exceptions are limited to the project status and R22 deployment records.
    result = subprocess.run(
        [
            "git",
            "grep",
            "-n",
            "site-[a]",
            "--",
            "*.yml",
            "*.py",
            "*.sh",
            "*.md",
            ":(exclude)docs/workflow/项目状态.md",
            ":(exclude)docs/delivery/R22-部署记录-*",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1, result.stdout + result.stderr


@pytest.mark.parametrize("workflow", ["client", "edge"])
def test_downstream_linux_build_and_publishing(workflow):
    document = load_yaml(ROOT / f".github/workflows/{workflow}.yml")
    jobs = document["jobs"]
    assert (
        document["on"]["workflow_dispatch"]["inputs"]["environment"]["default"] == "center-delivery"
    )
    linux = jobs[f"build-{workflow}-linux"]
    script = "\n".join(step.get("run", "") for step in linux["steps"])
    assert "tools/check_glibc_abi.py --onefile --baseline 2.28" in script
    assert f"dist/coglink-{workflow} --version" in script
    if workflow == "client":
        assert linux["container"] == "quay.io/pypa/manylinux_2_28_x86_64"
        assert "--enrollment-template" in script
    else:
        assert linux["container"] == "${{ matrix.image }}"
        assert {row["image"] for row in linux["strategy"]["matrix"]["include"]} == {
            "quay.io/pypa/manylinux_2_28_x86_64",
            "quay.io/pypa/manylinux_2_28_aarch64",
        }
        assert 'if [[ "$TARGET" == linux-arm64 ]]; then\n  build_flags+=(--no-gui)' in script
        assert any(
            step.get("if") == "matrix.target == 'linux-arm64'"
            and step.get("run") == "uv sync --frozen"
            for step in linux["steps"]
        )

    publish = jobs["publish"]
    assert document["concurrency"] == {
        "group": f"{workflow}-release-${{{{ inputs.release_tag || "
        f"format('{workflow}-v{{0}}', inputs.version) }}}}",
        "queue": "max",
    }
    prepare = jobs["prepare"]
    assert prepare["permissions"] == {"contents": "write"}
    assert (
        'gh release create "$RELEASE_TAG" --draft --target "$GITHUB_SHA"'
        in prepare["steps"][-1]["run"]
    )
    assert publish["permissions"] == {"contents": "write"}
    publish_script = publish["steps"][-1]["run"]
    assert 'gh release download "$RELEASE_TAG"' in publish_script
    assert "tools/verify_v2_packages.py" in publish_script
    assert 'cmp "$release_dir/SHA256SUMS"' in publish_script
    assert publish_script.rstrip().endswith('gh release edit "$RELEASE_TAG" --draft=false')
    for job_name, job in jobs.items():
        if not job_name.startswith("build-") or job_name == "build-putty":
            continue
        assert job["permissions"] == {"contents": "write"}
        uploads = []
        for step in job["steps"]:
            command = step.get("run", "")
            if "CENTER_INFO_B64" in step.get("env", {}):
                assert (
                    'printf \'%s\' "$CENTER_INFO_B64" | base64 --decode > "$tmp/center-info.yaml"'
                    in command
                )
                assert "trap 'rm -rf \"$tmp\"' EXIT" in command
                assert "set -x" not in command
            if 'gh release upload "$RELEASE_TAG" "$PACKAGE" --clobber' in command:
                uploads.append(step["env"]["PACKAGE"])
                assert "for attempt in 1 2 3" in command
                assert "select(.isDraft) | .body" in command
        assert len(uploads) == (2 if job_name == "build-skills" else 1)
        assert all(
            path.startswith("packages/CogLink-") and path.endswith(".zip") for path in uploads
        )


@pytest.mark.skipif(shutil.which("bash") is None, reason="requires Bash")
@pytest.mark.parametrize(
    ("workflow", "problem"),
    [
        ("client", ""),
        ("edge", ""),
        ("client", "missing-zip"),
        ("edge", "extra-asset"),
        ("edge", "corrupt-checksums"),
        ("client", "foreign-draft"),
        ("client", "public-at-publish"),
        ("edge", "public-at-publish"),
        ("client", "visibility-api-failed"),
        ("edge", "visibility-api-failed"),
    ],
)
def test_publish_verifies_draft_before_promoting(tmp_path, workflow, problem):
    jobs = load_yaml(ROOT / f".github/workflows/{workflow}.yml")["jobs"]
    script = jobs["publish"]["steps"][-1]["run"]
    assets = tmp_path / "assets"
    assets.mkdir()
    zip_count = 4 if workflow == "client" else 3
    for index in range(zip_count - (problem == "missing-zip")):
        (assets / f"package-{index}.zip").write_bytes(f"payload {index}\n".encode())
    if problem == "extra-asset":
        (assets / "unexpected.txt").touch()

    fake_commands = r"""
gh() {
  if [[ "$1" == api ]]; then
    [[ "$2" == "repos/$GITHUB_REPOSITORY" ]]
    case "$TEST_PROBLEM" in
      public-at-publish) echo false ;;
      visibility-api-failed) echo true; return 1 ;;
      *) echo true ;;
    esac
    return
  fi
  [[ "$1" == release && "$3" == "$RELEASE_TAG" ]]
  case "$2:${5:-}" in
    view:isDraft,body)
      if [[ "$TEST_PROBLEM" != foreign-draft ]]; then
        printf 'Build run: %s/%s/actions/runs/%s\n' \
          "$GITHUB_SERVER_URL" "$GITHUB_REPOSITORY" "$GITHUB_RUN_ID"
      fi ;;
    view:assets)
      for asset in "$ASSETS"/*; do basename "$asset"; done ;;
    download:'*.zip') cp "$ASSETS"/*.zip "${!#}/" ;;
    download:SHA256SUMS)
      cp "$ASSETS"/{SHA256SUMS,BUILD-REPORT.md} "${!#}/"
      if [[ "$TEST_PROBLEM" == corrupt-checksums ]]; then
        echo corrupt >> "${!#}/SHA256SUMS"
      fi ;;
    upload:*)
      [[ "$6" == --clobber ]]
      cp "$4" "$5" "$ASSETS/" ;;
    edit:*)
      [[ "$4" == --draft=false ]]
      touch "$ASSETS/../published" ;;
    *) return 2 ;;
  esac
}

uv() {
  [[ "$*" == *"tools/verify_v2_packages.py --component $TEST_COMPONENT"* ]]
}
"""
    result = subprocess.run(
        ["bash", "-c", fake_commands + script],
        env={
            **os.environ,
            "ASSETS": str(assets),
            "CENTER_ID": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_REPOSITORY": "example/coglink",
            "GITHUB_RUN_ID": "12345",
            "PRIVATE_REPO": "true",
            "RELEASE_TAG": f"{workflow}-v2.0.0-test",
            "TEST_COMPONENT": workflow,
            "TEST_PROBLEM": problem,
        },
        capture_output=True,
        text=True,
    )
    if problem:
        assert result.returncode != 0
        assert not (tmp_path / "published").exists()
        if problem in {"public-at-publish", "visibility-api-failed"}:
            assert (assets / "SHA256SUMS").is_file()
            assert "Could not confirm the repository is private" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "published").exists()
        sums = (assets / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
        assert set(sums) == {
            f"{hashlib.sha256(asset.read_bytes()).hexdigest()}  {asset.name}"
            for asset in assets.iterdir()
            if asset.name != "SHA256SUMS"
        }


@pytest.mark.skipif(shutil.which("bash") is None, reason="requires Bash")
@pytest.mark.parametrize("workflow", ["client", "edge"])
@pytest.mark.parametrize(
    ("visibility", "expected_attempts"),
    [("private", 2), ("public", 0), ("api-failed", 0), ("public-after-failure", 1)],
)
def test_upload_checks_live_visibility_on_each_attempt(
    tmp_path, workflow, visibility, expected_attempts
):
    jobs = load_yaml(ROOT / f".github/workflows/{workflow}.yml")["jobs"]
    script = jobs[f"build-{workflow}-linux"]["steps"][-1]["run"]
    package = tmp_path / "package.zip"
    package.touch()
    attempts = tmp_path / "attempts"
    attempts.touch()
    fake_commands = r"""
gh() {
  case "$1:$2" in
    api:repos/example/coglink)
      case "$TEST_VISIBILITY" in
        public) echo false ;;
        api-failed) echo true; return 1 ;;
        public-after-failure) if [[ -s "$ATTEMPTS" ]]; then echo false; else echo true; fi ;;
        private) echo true ;;
      esac ;;
    release:view) echo "Build run: https://github.com/example/coglink/actions/runs/12345" ;;
    release:upload)
      if [[ ! -s "$ATTEMPTS" ]]; then
        echo attempt >> "$ATTEMPTS"
        return 1
      fi
      echo attempt >> "$ATTEMPTS" ;;
    *) return 2 ;;
  esac
}

sleep() { :; }
"""
    result = subprocess.run(
        ["bash", "-c", fake_commands + script],
        env={
            **os.environ,
            "ATTEMPTS": str(attempts),
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_REPOSITORY": "example/coglink",
            "GITHUB_RUN_ID": "12345",
            "PACKAGE": str(package),
            "RELEASE_TAG": f"{workflow}-v2.0.0-test",
            "TEST_VISIBILITY": visibility,
        },
        capture_output=True,
        text=True,
    )
    assert len(attempts.read_text(encoding="utf-8").splitlines()) == expected_attempts
    if visibility == "private":
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
        assert "Could not confirm the repository is private" in result.stderr
