"""Static release contracts and regression tests for their shared checker."""

import base64
import hashlib
import os
import shutil
import subprocess
import sys
from fnmatch import fnmatchcase
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from tools.check_release_matrix import MAP, ROOT, WORKFLOWS, check, load_yaml, render


def test_release_matrix():
    _, errors = check(ROOT)
    assert not errors, errors


def test_delivery_has_ten_components_and_four_workflows():
    rows, errors = check(ROOT)
    assert not errors
    assert len(rows) == 10
    assert len(load_yaml(ROOT / MAP)["map"]) == 10
    assert not (ROOT / ".github/workflows/edge.yml").exists()
    assignments = {component: job for component, job, _, _ in rows}
    assert assignments["admin"] == "release-center.yml:build-admin"
    assert assignments["edge-windows-console"] == assignments["edge-windows"]


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/coglink/edge/gui.py", {"edge-linux.yml", "edge-windows.yml"}),
        ("ops/packaging/edge.example.yaml", {"edge-linux.yml", "edge-windows.yml"}),
        ("ops/packaging/admin-skill/coglink-admin/SKILL.md", {"release-center.yml"}),
        ("ops/packaging/skills/coglink/SKILL.md", {"client.yml"}),
        ("tools/build_putty.py", {"edge-windows.yml"}),
        ("tools/putty.lock.json", {"edge-windows.yml"}),
    ],
)
def test_release_paths_are_scoped_to_the_component(path, expected):
    for event in ("push", "pull_request"):
        matched = set()
        for workflow in WORKFLOWS:
            paths = load_yaml(ROOT / ".github/workflows" / workflow)["on"][event]["paths"]
            for pattern in paths:
                if fnmatchcase(path, pattern.removeprefix("!")):
                    if pattern.startswith("!"):
                        matched.discard(workflow)
                    else:
                        matched.add(workflow)
        assert matched == expected


def test_debian_smoke_rerun_can_restore_the_producer_attempt():
    jobs = load_yaml(ROOT / ".github/workflows/ci.yml")["jobs"]
    smoke = jobs["packaging-linux-debian-smoke"]
    restore = next(
        step for step in smoke["steps"] if "actions/cache/restore@" in step.get("uses", "")
    )
    run = smoke["steps"][-1]
    assert run["env"]["ARCHIVE_CACHE_KEY"] == (
        f"${{{{ steps.{restore['id']}.outputs.cache-matched-key }}}}"
    )
    assert restore["with"]["fail-on-cache-miss"] is True

    for row in smoke["strategy"]["matrix"]["include"]:
        job = jobs[f"packaging-linux-{row['component']}"]
        save = next(step for step in job["steps"] if "actions/cache/save@" in step.get("uses", ""))
        namespace = {"github.run_id": "123", "matrix.platform": row["platform"]}
        producer_key = render(
            save["with"]["key"].replace("${{ 'client' }}", "client"),
            {
                **namespace,
                "github.run_attempt": "1",
            },
        )
        prefix = render(
            smoke["env"]["ARCHIVE_CACHE_PREFIX"],
            {
                **namespace,
                "matrix.component": row["component"],
            },
        )
        rerun = {**namespace, "github.run_attempt": "2", "env.ARCHIVE_CACHE_PREFIX": prefix}
        assert render(restore["with"]["key"], rerun) == prefix + "2"
        fallback = render(restore["with"]["restore-keys"], rerun)
        assert fallback + "1" == producer_key
        assert not producer_key.replace("-123-", "-1234-").startswith(fallback)


def test_windows_edge_restores_putty_from_the_producer_attempt():
    jobs = load_yaml(ROOT / ".github/workflows/edge-windows.yml")["jobs"]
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
            ".github/workflows/edge-linux.yml",
            "- target: linux-arm64",
            "- target: linux-armv7",
            "C3 edge-linux-arm64",
        ),
        (
            ".github/workflows/release-center.yml",
            "packages/CogLink-Admin-",
            "packages/CogLink-Admins-",
            "C4 admin",
        ),
        ("release.yaml", "platform: linux-amd64", "platform: linux-x86_64", "C5 center-amd64"),
        (".github/workflows/client.yml", "  push:", "  schedule:", "C6 expected matching"),
        (".github/workflows/client.yml", "      center_url:", "      url:", "C6 expected matching"),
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
            "workflow: edge-windows.yml, job: build-edge-windows, value: {step: edge}",
            "workflow: edge-linux.yml, job: build-edge-linux, value: {target: linux-arm64}",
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


@pytest.mark.parametrize("workflow", ["client", "edge-linux"])
def test_downstream_linux_build_and_publishing(workflow):
    document = load_yaml(ROOT / f".github/workflows/{workflow}.yml")
    jobs = document["jobs"]
    assert (
        document["on"]["workflow_dispatch"]["inputs"]["environment"]["default"] == "center-delivery"
    )
    linux = jobs["build-client-linux" if workflow == "client" else "build-edge-linux"]
    script = "\n".join(step.get("run", "") for step in linux["steps"])
    assert "tools/check_glibc_abi.py --onefile --baseline 2.28" in script
    assert f"dist/coglink-{workflow.split('-')[0]} --version" in script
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
    assert document["concurrency"]["queue"] == "max"
    assert f"{workflow}-release-" in document["concurrency"]["group"]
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
            if job_name == "build-admin" and step.get("name") == "Export admin":
                assert step["env"] == {
                    "CENTER_URL": "${{ inputs.center_url }}",
                    "CENTER_INFO_PUBLIC_B64": "${{ secrets.CENTER_INFO_PUBLIC_B64 }}",
                    "ADMIN_TOKEN": "${{ secrets.ADMIN_TOKEN }}",
                }
                assert '--admin-token-file "$tmp/admin.token"' in command
                assert 'unset CENTER_INFO_PUBLIC_B64 ADMIN_TOKEN' in command
                assert "umask 077" in command
                assert "trap 'rm -rf \"$tmp\"' EXIT" in command
                assert "set -x" not in command
            if 'gh release upload "$RELEASE_TAG" "$PACKAGE" --clobber' in command:
                uploads.append(step["env"]["PACKAGE"])
                assert "for attempt in 1 2 3" in command
                assert "select(.isDraft) | .body" in command
        assert len(uploads) == 1
        assert all(
            path.startswith("packages/CogLink-") and path.endswith(".zip") for path in uploads
        )


@pytest.mark.skipif(shutil.which("bash") is None, reason="requires Bash")
@pytest.mark.parametrize(
    ("workflow", "job"),
    [
        ("client", "build-client-linux"),
        ("client", "build-client-windows"),
        ("client", "build-skills"),
        ("edge-linux", "build-edge-linux"),
        ("edge-windows", "build-edge-windows"),
        ("release-center", "build-admin"),
    ],
)
@pytest.mark.parametrize("matches", [True, False])
def test_center_url_checked_before_build_or_export(tmp_path, workflow, job, matches):
    jobs = load_yaml(ROOT / f".github/workflows/{workflow}.yml")["jobs"]
    steps = jobs[job]["steps"]
    index, step = next(
        (index, step)
        for index, step in enumerate(steps)
        if "CENTER_INFO_PUBLIC_B64" in step.get("env", {})
    )
    assert all("tools/build.py" not in previous.get("run", "") for previous in steps[:index])
    assert step["env"]["CENTER_URL"] == "${{ inputs.center_url }}"
    actual = "https://old-center.example:10083"
    expected = actual + "/" if matches else "https://target-center.example:8083"
    fake_uv = r'''
uv() {
  if [[ "$5" == tools/verify_v2_packages.py ]]; then
    "$TEST_PYTHON" "$TEST_ROOT/$5" "${@:6}"
  else
    echo 'build or export invoked'
    return 93
  fi
}
'''
    result = subprocess.run(
        ["bash", "-c", fake_uv + step["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "CENTER_INFO_PUBLIC_B64": base64.b64encode(
                f"server: {{public_url: {actual}}}\n".encode()
            ).decode(),
            "CENTER_URL": expected,
            "CENTER_VERSION": "2.0.0",
            "VERSION": "2.0.0",
            "TARGET": "linux-x86_64",
            "ADMIN_TOKEN": "synthetic-value",
            "RUNNER_TEMP": str(tmp_path),
            "TEST_ROOT": str(ROOT),
            "TEST_PYTHON": sys.executable,
        },
        capture_output=True,
        text=True,
    )
    if matches:
        assert result.returncode == 93, result.stdout + result.stderr
        assert "OK   center-info.server.public_url" in result.stdout
        assert "build or export invoked" in result.stdout
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert f"实际 {actual!r}，期望 {expected!r}" in result.stdout
        assert "build or export invoked" not in result.stdout


@pytest.mark.skipif(shutil.which("bash") is None, reason="requires Bash")
@pytest.mark.parametrize(
    ("workflow", "problem"),
    [
        ("client", ""),
        ("edge-linux", ""),
        ("edge-windows", ""),
        ("edge-windows", "missing-zip"),
        ("release-center", ""),
        ("client", "missing-zip"),
        ("client", "wrong-center-url"),
        ("edge-linux", "extra-asset"),
        ("edge-linux", "corrupt-checksums"),
        ("client", "foreign-draft"),
        ("release-center", "public-at-publish"),
        ("release-center", "visibility-api-failed"),
    ],
)
def test_publish_verifies_draft_before_promoting(tmp_path, workflow, problem):
    jobs = load_yaml(ROOT / f".github/workflows/{workflow}.yml")["jobs"]
    publish = jobs["publish-admin" if workflow == "release-center" else "publish"]
    assert "environment" not in publish
    step = publish["steps"][-1]
    assert step["env"] == {
        "CENTER_URL": "${{ inputs.center_url }}",
        "GH_TOKEN": "${{ github.token }}",
    }
    script = step["run"]
    assets = tmp_path / "assets"
    assets.mkdir()
    names = {
        "client": ["client-linux.zip", "client-windows.zip", "client-skill.zip"],
        "edge-linux": ["edge-linux.zip", "edge-arm64.zip"],
        "edge-windows": [
            "CogLink-Edge-2.0.0-windows-x86_64.zip",
            "CogLink-Edge-2.0.0-windows-x86_64-console.zip",
        ],
        "release-center": ["admin.zip"],
    }[workflow]
    if problem == "missing-zip":
        names.pop()
    for name in names:
        (assets / name).write_bytes(f"payload {name}\n".encode())
    if problem == "extra-asset":
        (assets / "unexpected.txt").touch()

    fake_commands = r"""
gh() {
  if [[ "$1" == api ]]; then
    [[ "$TEST_ENTRY" == admin && "$2" == "repos/$GITHUB_REPOSITORY" ]] || return 2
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
  [[ "$*" == *"tools/verify_v2_packages.py --entry $TEST_ENTRY"* ]] || return 2
  [[ "$*" == *"--expect-center-url https://center.example:8083" ]] || return 2
  if [[ "$TEST_PROBLEM" == wrong-center-url ]]; then
    echo 'mock verifier rejected the center URL' >&2
    return 1
  fi
}
"""
    result = subprocess.run(
        ["bash", "-c", fake_commands + script],
        cwd=ROOT,
        env={
            **os.environ,
            "ASSETS": str(assets),
            "CENTER_ID": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
            "CENTER_URL": "https://center.example:8083",
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_REPOSITORY": "example/coglink",
            "GITHUB_RUN_ID": "12345",
            "RELEASE_TAG": f"{workflow}-v2.0.0-test",
            "TEST_ENTRY": {
                "client": "client-mcp-linux",
                "edge-linux": "edge-linux",
                "edge-windows": "edge-windows",
                "release-center": "admin",
            }[workflow],
            "TEST_PROBLEM": problem,
        },
        capture_output=True,
        text=True,
    )
    if problem:
        assert result.returncode != 0
        assert not (tmp_path / "published").exists()
        if problem == "wrong-center-url":
            assert "mock verifier rejected the center URL" in result.stderr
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
@pytest.mark.parametrize(
    ("workflow", "job"),
    [
        ("client", "build-client-linux"),
        ("client", "build-client-windows"),
        ("client", "build-skills"),
        ("edge-linux", "build-edge-linux"),
        ("edge-windows", "build-edge-windows"),
    ],
)
@pytest.mark.parametrize("problem", ["", "edge", "admin", "client", "invalid-zip"])
def test_upload_scans_release_zip_before_attempting_upload(tmp_path, workflow, job, problem):
    jobs = load_yaml(ROOT / f".github/workflows/{workflow}.yml")["jobs"]
    uploads = [
        step["run"] for step in jobs[job]["steps"] if step.get("name", "").startswith("Upload ")
    ]
    assert len(uploads) == (2 if workflow == "edge-windows" else 1)
    assert len(set(uploads)) == 1  # Both Windows Edge packages use the same upload script.
    package = tmp_path / "package.zip"
    marker = {
        "": b"",
        "edge": b"edge_enroll-" + b"0" * 31 + b"1",
        "admin": b"admin-" + b"b" * 32,
        "client": b"client_token",
        "invalid-zip": b"",
    }[problem]
    payload = b"\0binary fixture\0" + marker
    if workflow.startswith("edge-"):
        payload += b"\0template: edge_enroll-" + b"0" * 32
    if problem == "invalid-zip":
        package.write_bytes(b"This is not a ZIP file")
    else:
        with ZipFile(package, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("payload/config.bin", payload)
            if marker:
                archive.writestr(f"payload/{marker.decode()}.txt", marker)
    attempts = tmp_path / "attempts"
    attempts.touch()
    fake_commands = r"""
gh() {
  case "$1:$2" in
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

uv() {
  [[ "$1 $2 $3 $4" == "run --frozen --no-sync python" ]] || return 2
  "$TEST_PYTHON" "${@:5}"
}
sleep() { :; }
"""
    result = subprocess.run(
        ["bash", "-c", fake_commands + uploads[0]],
        env={
            **os.environ,
            "ATTEMPTS": str(attempts),
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_REPOSITORY": "example/coglink",
            "GITHUB_RUN_ID": "12345",
            "PACKAGE": str(package),
            "RELEASE_TAG": f"{workflow}-v2.0.0-test",
            "TEST_PYTHON": sys.executable,
        },
        capture_output=True,
        text=True,
    )
    if not problem:
        assert result.returncode == 0, result.stderr
        assert attempts.read_text(encoding="utf-8").splitlines() == ["attempt", "attempt"]
    else:
        assert result.returncode != 0
        assert not attempts.read_bytes()
        if marker:
            assert "payload/config.bin" in result.stderr
            assert "payload/[redacted].txt" in result.stderr
            assert marker.decode() not in result.stdout + result.stderr
        else:
            assert "Could not scan release ZIP for tokens" in result.stderr


@pytest.mark.skipif(shutil.which("bash") is None, reason="requires Bash")
@pytest.mark.parametrize("workflow", ["client", "edge-linux", "edge-windows", "release-center"])
def test_release_preflight_with_public_repository(tmp_path, workflow):
    jobs = load_yaml(ROOT / f".github/workflows/{workflow}.yml")["jobs"]
    if workflow == "release-center":
        step_name = "Resolve release tag"
        steps = next(
            job["steps"]
            for job in jobs.values()
            if any(step.get("name") == step_name for step in job["steps"])
        )
    else:
        step_name = "Validate dispatch inputs"
        steps = jobs["prepare"]["steps"]
    step = next(step for step in steps if step.get("name") == step_name)
    assert "PRIVATE_REPO" not in step["env"]
    output = tmp_path / "github-output"
    center_id = "01M8BRG6CXZ1GEE5CCFVXZQ3V8"
    result = subprocess.run(
        ["bash", "-c", 'uv() { "$TEST_PYTHON" "${@:4}"; }\n' + step["run"]],
        cwd=ROOT,
        env={
            **os.environ,
            "CENTER_ID": center_id,
            "GITHUB_OUTPUT": str(output),
            "INPUT_RELEASE_TAG": "",
            "PRIVATE_REPO": "false",
            "RELEASE_TAG": "",
            "TEST_PYTHON": sys.executable,
            "VERSION": "2.0.0",
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    prefix = "center" if workflow == "release-center" else workflow
    expected = [f"tag={prefix}-v2.0.0"]
    if workflow != "release-center":
        expected.append(f"center_id={center_id}")
    assert output.read_text(encoding="utf-8").splitlines() == expected
