"""Static release contracts and regression tests for their shared checker."""

import shutil
import subprocess

import pytest
from tools.check_release_matrix import MAP, ROOT, check, load_yaml


def test_release_matrix():
    _, errors = check(ROOT)
    assert not errors, errors


def test_actions_artifacts_have_explicit_retention():
    workflows = ROOT / ".github/workflows"
    release_workflows = {"release-center.yml", "client.yml", "edge.yml"}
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
            ".github/workflows/release-center.yml",
            "packages/CogLink-Admin-",
            "packages/CogLink-Admins-",
            "C4 admin",
        ),
        (
            ".github/workflows/release-center.yml",
            "if: inputs.arch == 'amd64'",
            "if: inputs.arch == 'arm64'",
            "C3 admin",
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
    assert publish["concurrency"] == {
        "group": "clients-release-${{ needs.prepare.outputs.tag }}",
        "queue": "max",
    }
    assert publish["permissions"] == {"contents": "write"}
    for job_name, job in jobs.items():
        if not job_name.startswith("build-"):
            continue
        for step in job["steps"]:
            command = step.get("run", "")
            if "CENTER_INFO_B64" in step.get("env", {}):
                assert (
                    'printf \'%s\' "$CENTER_INFO_B64" | base64 --decode > "$tmp/center-info.yaml"'
                    in command
                )
                assert "trap 'rm -rf \"$tmp\"' EXIT" in command
                assert "set -x" not in command
            if step.get("uses", "").startswith("actions/upload-artifact@"):
                assert step["with"]["path"].startswith("packages/CogLink-")
                assert step["with"]["path"].endswith(".zip")
