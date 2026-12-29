"""Static release contracts and regression tests for their shared checker."""

import hashlib
import json
import os
import re
import shutil
import ssl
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
    linux = jobs["build-client-linux" if workflow == "client" else "build-edge-linux"]
    script = "\n".join(step.get("run", "") for step in linux["steps"])
    assert "tools/check_glibc_abi.py --onefile --baseline 2.28" in script
    assert f"dist/coglink-{workflow.split('-')[0]} --version" in script
    if workflow == "client":
        inputs = document["on"]["workflow_dispatch"]["inputs"]
        assert inputs["environment"]["default"] == "site-b"
        assert linux["container"] == "quay.io/pypa/manylinux_2_28_x86_64"
        assert '--ca-file "$tmp/ca.crt"' in script
        assert "--center-info" not in script
    else:
        assert linux["container"] == "${{ matrix.image }}"
        assert {row["image"] for row in linux["strategy"]["matrix"]["include"]} == {
            "quay.io/pypa/manylinux_2_28_x86_64",
            "quay.io/pypa/manylinux_2_28_aarch64",
        }
        for job in (jobs["check-release"], linux):
            edge_script = "\n".join(step.get("run", "") for step in job["steps"])
            assert "tools/build.py --v2 --only edge --no-gui" in edge_script
            assert "--extra edge" not in edge_script
            assert any(
                step.get("run") == "uv sync --frozen" and "if" not in step
                for step in job["steps"]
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
            if 'gh release upload "$RELEASE_TAG" "$PACKAGE" --clobber' in command:
                uploads.append(step["env"]["PACKAGE"])
                assert "for attempt in 1 2 3" in command
                assert "select(.isDraft) | .body" in command
        assert len(uploads) == 1
        assert all(
            path.startswith("packages/CogLink-") and path.endswith(".zip") for path in uploads
        )


@pytest.mark.parametrize("platform", ["linux", "windows"])
def test_edge_release_prepares_site_metadata_from_environment(platform):
    document = load_yaml(ROOT / f".github/workflows/edge-{platform}.yml")
    inputs = document["on"]["workflow_dispatch"]["inputs"]
    assert inputs["environment"]["default"] == "site-b"
    job = document["jobs"][f"build-edge-{platform}"]
    assert job["environment"] == "${{ inputs.environment }}"
    step = next(step for step in job["steps"] if step.get("name") == "Build and export edge")
    assert step["env"]["EDGE_ENROLL"] == "${{ secrets.EDGE_ENROLL }}"
    assert step["env"]["CONFIG"] == "${{ secrets.CONFIG }}"
    assert step["env"]["CA_CRT"] == "${{ secrets.CA_CRT }}"
    script = step["run"]
    assert "CENTER_INFO_PUBLIC_B64" not in str(step)
    assert "center-info" not in script
    assert '--edge-center-from-env --edge-center-version "$CENTER_VERSION"' in script
    assert script.index("tools/build.py") < script.index("unset EDGE_ENROLL CONFIG CA_CRT")
    assert "--edge-single-file" in document["jobs"]["publish"]["steps"][-1]["run"]


def test_windows_packaging_ci_verifies_the_powershell_entry_point():
    document = load_yaml(ROOT / ".github/workflows/ci.yml")
    job = document["jobs"]["packaging-windows"]
    step = next(
        step for step in job["steps"] if step.get("name") == "Real Windows v2 build validation"
    )
    script = step["run"]
    assert 'ops/windows/build-windows.ps1)" -EdgeOnly' in script
    assert '-EdgeCenterVersion "$center_version" -PuttyDir' in script
    assert script.index("-EdgeCenterFromEnv") < script.index("--edge-single-file")
    for suffix in ("", "-console"):
        assert f'dist/CogLink-Edge-${{edge_version}}-windows-x86_64{suffix}.zip' in script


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
        ("edge-linux", "extra-asset"),
        ("edge-linux", "corrupt-checksums"),
        ("client", "foreign-draft"),
    ],
)
def test_publish_verifies_draft_before_promoting(tmp_path, workflow, problem):
    jobs = load_yaml(ROOT / f".github/workflows/{workflow}.yml")["jobs"]
    script = jobs["publish-admin" if workflow == "release-center" else "publish"]["steps"][-1][
        "run"
    ]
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
  [[ "$*" == *"tools/verify_v2_packages.py"* && "$*" == *"--entry $TEST_ENTRY"* ]]
}
"""
    result = subprocess.run(
        ["bash", "-c", fake_commands + script],
        env={
            **os.environ,
            "CA_SHA256": "a" * 64,
            "ASSETS": str(assets),
            "CENTER_ID": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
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
    api:repos/*) echo true ;;
    release:view)
      if [[ " $* " == *" --json assets "* ]]; then
        printf 'sha256:%s\n' "$(sha256sum -- "$PACKAGE" | cut -d' ' -f1)"
      else
        echo "Build run: https://github.com/example/coglink/actions/runs/12345"
      fi ;;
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
@pytest.mark.parametrize("site,override", [("site-b", False), ("site-c", False), ("QA Lab", True)])
def test_release_preflight_with_public_repository(tmp_path, workflow, site, override):
    release = load_yaml(ROOT / "release.yaml")
    components = release["components"]
    group_versions = {
        "release-center": components["center-amd64"]["version"],
        "client": components["client-mcp-linux"]["version"],
        "edge-linux": components["edge-linux"]["version"],
        "edge-windows": components["edge-windows"]["version"],
    }
    version = group_versions[workflow]
    document = load_yaml(ROOT / f".github/workflows/{workflow}.yml")
    jobs = document["jobs"]
    if workflow == "release-center":
        prefix = "center"
        default_tag = f"center-v{version}"
        step_name = "Resolve release tag"
        steps = next(
            job["steps"]
            for job in jobs.values()
            if any(step.get("name") == step_name for step in job["steps"])
        )
    else:
        prefix = workflow
        default_tag = f"{workflow}-v{version}-{site}"
        assert jobs["prepare"]["env"]["ENVIRONMENT"] == "${{ inputs.environment }}"
        assert "inputs.environment" in document["concurrency"]["group"]
        step_name = "Validate dispatch inputs"
        steps = jobs["prepare"]["steps"]
    custom_tag = f"{prefix}-v{version}-custom" if override else ""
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
            "ENVIRONMENT": site,
            "INPUT_RELEASE_TAG": custom_tag,
            "PRIVATE_REPO": "false",
            "RELEASE_TAG": custom_tag,
            "TEST_PYTHON": sys.executable,
            "VERSION": version,
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    expected = [f"tag={custom_tag or default_tag}"]
    if workflow != "release-center":
        expected.append(f"center_id={center_id}")
    assert output.read_text(encoding="utf-8").splitlines() == expected


@pytest.mark.skipif(shutil.which("bash") is None, reason="requires Bash")
@pytest.mark.parametrize("deployed_version", [None, "2.0.0"])
def test_public_admin_release_build(tmp_path, deployed_version):
    release = load_yaml(ROOT / "release.yaml")
    version = release["components"]["admin"]["version"]
    center_version = release["components"]["center-amd64"]["version"]
    center_id = "01M8BRG6CXZ1GEE5CCFVXZQ3V8"
    ca_file = ROOT / "ops" / "packaging" / "certs" / "coglink-center-ca.crt"
    ca_pem = ca_file.read_text(encoding="utf-8")
    fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(ca_pem)).hexdigest()
    workflow = load_yaml(ROOT / ".github/workflows/release-center.yml")
    jobs = workflow["jobs"]
    prepare = next(step for step in jobs["prepare-admin"]["steps"] if step.get("id") == "inputs")
    steps = jobs["build-admin"]["steps"]
    build = next(step for step in steps if step.get("name") == "Export admin")
    upload = next(step for step in steps if step.get("id") == "admin")
    assert steps.index(build) < steps.index(upload)
    for job_name in ("prepare-admin", "build-admin", "publish-admin"):
        assert "github.event.repository.private" not in str(jobs[job_name])
        assert "secrets.ADMIN_TOKEN" not in str(jobs[job_name])
    publish = jobs["publish-admin"]["steps"][-1]["run"]
    assert publish.index("tools/verify_v2_packages.py") < publish.index("gh release edit")

    (tmp_path / "tools").symlink_to(ROOT / "tools", target_is_directory=True)
    shell = """
uv() {
  shift 2
  if [[ "$1" == --no-sync ]]; then shift; fi
  shift
  "$TEST_PYTHON" "$@"
}
git() { command git -C "$TEST_REPO" "$@"; }
"""
    for step in (prepare, build):
        result = subprocess.run(
            ["bash", "-c", shell + step["run"]],
            cwd=tmp_path,
            env={
                **os.environ,
                "CA_SHA256": fingerprint,
                "CENTER_ID": center_id,
                "CENTER_ID_INPUT": "",
                "CA_CRT": ca_pem,
                "CONFIG": f"center_id: {center_id}\n",
                "ENVIRONMENT": "site-b",
                "CENTER_VERSION": deployed_version or center_version,
                "GITHUB_OUTPUT": str(tmp_path / "github-output"),
                "PRIVATE_REPO": "false",
                "RELEASE_TAG": "",
                "RUNNER_TEMP": str(tmp_path),
                "TEST_PYTHON": sys.executable,
                "TEST_REPO": str(ROOT),
                "VERSION": version,
            },
            capture_output=True, text=True, check=False, timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    stem = f"CogLink-Admin-{version}"
    with ZipFile(tmp_path / "packages" / f"{stem}.zip") as archive:
        matches = [
            (name, token)
            for name in archive.namelist()
            for token in re.findall(rb"admin-[0-9a-f]{32}", archive.read(name))
        ]
    assert matches == [(f"{stem}/admin.yaml", b"admin-" + b"0" * 32)]


def test_dispatch_environment_defaults_point_at_a_provisioned_environment():
    client_inputs = load_yaml(ROOT / ".github/workflows/client.yml")["on"]["workflow_dispatch"][
        "inputs"
    ]
    assert client_inputs["environment"]["default"] == "site-b"
    center_jobs = load_yaml(ROOT / ".github/workflows/release-center.yml")["jobs"]
    assert center_jobs["build-admin"]["environment"] == "${{ inputs.environment || 'site-b' }}"


@pytest.mark.parametrize(
    ("workflow", "prepare_job", "secrets"),
    [
        ("client", "prepare", []),
        ("edge-linux", "prepare", ["CONFIG", "EDGE_ENROLL"]),
        ("edge-windows", "prepare", ["CONFIG", "EDGE_ENROLL"]),
        ("release-center", "prepare-admin", ["CONFIG"]),
    ],
)
def test_dispatch_preflight_checks_environment_secrets(workflow, prepare_job, secrets):
    jobs = load_yaml(ROOT / f".github/workflows/{workflow}.yml")["jobs"]
    preflight = jobs["preflight"]
    # Only a job attached to an environment can read that environment's secrets.
    assert preflight["environment"]
    step = preflight["steps"][0]
    check = step["run"]
    for name in secrets:
        assert f"${{{name}:-}}" in check
        assert f'${{{name}:-}}" ]] || missing+=({name})' in check
    if secrets:
        assert "gh secret set" in check
    # The check names the missing secrets and never prints their values.
    for name in ("CA_CRT", "CONFIG", "EDGE_ENROLL"):
        assert f'"${name}"' not in check.replace(f"${{{name}:-}}", "")
    assert jobs[prepare_job]["needs"] == "preflight"


@pytest.mark.parametrize("workflow", ["client", "edge-linux", "edge-windows", "release-center"])
def test_prepare_replaces_the_stale_draft_of_an_earlier_dispatch(workflow):
    jobs = load_yaml(ROOT / f".github/workflows/{workflow}.yml")["jobs"]
    # "Re-run failed jobs" skips prepare, so a failure-time cleanup would break the retry.
    assert "cleanup-draft" not in jobs
    prepare = jobs["prepare"] if "prepare" in jobs else jobs["prepare-admin"]
    script = next(
        step["run"] for step in prepare["steps"] if step.get("name") == "Prepare draft release"
    )
    assert 'gh release view "$RELEASE_TAG" --json isDraft,body,databaseId' in script
    # The draft of another run is replaced, so a retry never hits "tag is already in use".
    assert 'if [[ "$body" != "$notes" ]]; then' in script
    assert 'gh release delete "$RELEASE_TAG" --yes' in script
    assert "left behind by an earlier run" in script
    # A published release holding the tag is reported with a copyable command instead.
    assert "already used by the published release" in script
    assert "gh api -X DELETE repos/%s/releases/%s" in script


@pytest.mark.skipif(
    not shutil.which("bash") or not shutil.which("jq"), reason="requires Bash and jq"
)
@pytest.mark.parametrize(
    ("workflow", "component"),
    [
        ("client", "Client"),
        ("edge-linux", "Edge Linux"),
        ("edge-windows", "Edge Windows"),
        ("release-center", "Admin"),
    ],
)
def test_draft_title_and_site_isolation(workflow, component):
    jobs = load_yaml(ROOT / f".github/workflows/{workflow}.yml")["jobs"]
    prepare = jobs["prepare-admin" if workflow == "release-center" else "prepare"]
    assert prepare["env"]["ENVIRONMENT"] == jobs["preflight"]["environment"]
    step = next(s for s in prepare["steps"] if s.get("name") == "Prepare draft release")
    # Run the actual draft step against a local gh stand-in, recording every mutation.
    shell = r"""
gh() {
  if [[ $2 == view ]]; then
    if [[ -z $DRAFT ]]; then echo 'release not found' >&2; return 1; fi
    echo "$DRAFT"
  else
    printf '%s\n' "$@"
  fi
}
"""
    center_id = "01M8BRG6CXZ1GEE5CCFVXZQ3V8"
    title = f"CogLink {component} v2.3.0 — site-d — {center_id}"
    env = {
        "PATH": os.environ["PATH"],
        "GITHUB_SERVER_URL": "https://example.invalid",
        "GITHUB_REPOSITORY": "demo/repo",
        "GITHUB_RUN_ID": "42",
        "GITHUB_SHA": "f" * 40,
        "CENTER_ID": center_id,
        "VERSION": "2.3.0",
        "ENVIRONMENT": "site-d",
        "RELEASE_TAG": "custom-tag",
    }

    def run(draft):
        return subprocess.run(
            ["bash", "-c", shell + step["run"]],
            env={**env, "DRAFT": draft},
            text=True,
            capture_output=True,
        )

    created = run("")
    assert created.returncode == 0, created.stderr
    args = created.stdout.splitlines()
    assert args[:3] == ["release", "create", "custom-tag"]
    assert args[args.index("--title") + 1] == title

    draft = {"isDraft": True, "body": "earlier run", "databaseId": 1, "name": title}
    retry = run(json.dumps(draft))
    assert retry.returncode == 0, retry.stderr
    assert retry.stdout.splitlines()[:4] == ["release", "delete", "custom-tag", "--yes"]
    assert retry.stdout.endswith(created.stdout)

    draft["name"] = title.replace("site-d", "site-b")
    conflict = run(json.dumps(draft))
    assert conflict.returncode != 0
    assert "Draft title mismatch" in conflict.stderr
    assert not conflict.stdout
