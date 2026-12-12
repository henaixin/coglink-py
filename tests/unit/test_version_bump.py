"""The three v2 version sequences and their shared center metadata."""

from __future__ import annotations

import re
import shutil
import tomllib
from pathlib import Path

import pytest
import yaml
from tools import version_bump

FILES = ("release.yaml", "release-v1.yaml", "pyproject.toml", "uv.lock")


def _snapshot(root: Path) -> dict[str, bytes]:
    return {name: (root / name).read_bytes() for name in FILES}


@pytest.fixture
def legacy_repo(tmp_path: Path) -> Path:
    root = Path(__file__).resolve().parents[2]
    for name in FILES:
        shutil.copyfile(root / name, tmp_path / name)
    manifest = yaml.safe_load((tmp_path / "release.yaml").read_bytes())
    initial = manifest["version"]
    legacy = yaml.safe_load((tmp_path / "release-v1.yaml").read_bytes())["version"]
    manifest["version"] = legacy
    for spec in manifest["components"].values():
        spec.pop("version", None)
    (tmp_path / "release.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    for name in ("pyproject.toml", "uv.lock"):
        path = tmp_path / name
        text = path.read_text(encoding="utf-8")
        section = "[project]" if name == "pyproject.toml" else "[[package]]"
        old = f'{section}\nname = "coglink"\nversion = "{initial}"'
        path.write_text(text.replace(old, old.replace(initial, legacy), 1), encoding="utf-8")
    return tmp_path


def test_initialize_previews_then_stamps_all_ten_entries(
    legacy_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(version_bump, "ROOT", legacy_repo)
    before = _snapshot(legacy_repo)
    assert version_bump.main(["--initialize", "2.0.0", "--dry-run"]) == 0
    assert capsys.readouterr().out == "dry run: center=2.0.0 client=2.0.0 edge=2.0.0\n"
    assert _snapshot(legacy_repo) == before

    assert version_bump.main(["--initialize", "2.0.0"]) == 0
    after = _snapshot(legacy_repo)
    manifest = yaml.safe_load(after["release.yaml"])
    assert manifest["version"] == "2.0.0"
    assert len(manifest["components"]) == 10
    assert {spec.pop("version") for spec in manifest["components"].values()} == {"2.0.0"}
    assert manifest["components"] == yaml.safe_load(before["release.yaml"])["components"]
    assert before["release-v1.yaml"] == after["release-v1.yaml"]
    assert tomllib.loads(after["pyproject.toml"].decode())["project"]["version"] == "2.0.0"
    lock = tomllib.loads(after["uv.lock"].decode())
    locked = next(entry for entry in lock["package"] if entry["name"] == "coglink")
    assert locked["version"] == "2.0.0"

    with pytest.raises(ValueError, match="legacy four-part release"):
        version_bump.initialize(legacy_repo, "2.0.0")
    assert _snapshot(legacy_repo) == after


def test_initialize_rejects_four_parts_without_writes(legacy_repo: Path) -> None:
    before = _snapshot(legacy_repo)
    with pytest.raises(ValueError, match="initial version must be a three-part numeric version"):
        version_bump.initialize(legacy_repo, "2.0.0" + ".1", dry_run=True)
    assert _snapshot(legacy_repo) == before


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = Path(__file__).resolve().parents[2]
    manifest = yaml.safe_load((root / "release.yaml").read_text(encoding="utf-8"))
    manifest["version"] = "2.4.3"
    for entry in manifest["components"].values():
        entry["version"] = {
            "center": "2.4.3",
            "client-mcp": "2.4.6",
            "client-skill": "2.4.6",
            "admin": "2.4.6",
            "edge": "2.4.2",
        }[entry["component"]]
    release_text = yaml.safe_dump(manifest, sort_keys=False)
    (tmp_path / "release.yaml").write_text(f"# Keep this comment\n{release_text}", encoding="utf-8")
    (tmp_path / "release-v1.yaml").write_bytes((root / "release-v1.yaml").read_bytes())
    project = (root / "pyproject.toml").read_text(encoding="utf-8")
    project_version = tomllib.loads(project)["project"]["version"]
    (tmp_path / "pyproject.toml").write_text(
        project.replace(f'version = "{project_version}"', 'version = "2.4.3"', 1), encoding="utf-8"
    )
    lock = (root / "uv.lock").read_text(encoding="utf-8")
    (tmp_path / "uv.lock").write_text(
        re.sub(r'(name = "coglink"\nversion = )"[^"]+"', r'\g<1>"2.4.3"', lock, count=1),
        encoding="utf-8",
    )
    return tmp_path


@pytest.mark.parametrize(
    ("target", "impact", "center", "client", "edge"),
    [
        ("center", "patch", "2.4.4", "2.4.6", "2.4.2"),
        ("client", "patch", "2.4.3", "2.4.7", "2.4.2"),
        ("admin", "patch", "2.4.3", "2.4.7", "2.4.2"),
        ("skill", "patch", "2.4.3", "2.4.7", "2.4.2"),
        ("edge", "patch", "2.4.3", "2.4.6", "2.4.3"),
        ("client", "minor", "2.5.0", "2.5.0", "2.5.0"),
        ("edge", "major", "3.0.0", "3.0.0", "3.0.0"),
    ],
)
def test_bump_updates_delivery_and_center_metadata(
    repo: Path, target: str, impact: str, center: str, client: str, edge: str
) -> None:
    before = _snapshot(repo)
    assert version_bump.bump(repo, target, impact) == {
        "center": center,
        "client": client,
        "edge": edge,
    }
    after = _snapshot(repo)
    assert after["release.yaml"].startswith(b"# Keep this comment\n")
    assert after["release-v1.yaml"] == before["release-v1.yaml"]
    manifest = yaml.safe_load(after["release.yaml"])
    assert manifest["version"] == center
    assert {name: spec["version"] for name, spec in manifest["components"].items()} == {
        "center-amd64": center,
        "center-arm64": center,
        "client-mcp-linux": client,
        "client-mcp-windows": client,
        "client-skill": client,
        "admin": client,
        "edge-linux": edge,
        "edge-linux-arm64": edge,
        "edge-windows": edge,
        "edge-windows-console": edge,
    }
    assert tomllib.loads(after["pyproject.toml"].decode())["project"]["version"] == center
    lock = tomllib.loads(after["uv.lock"].decode())
    locked = next(entry for entry in lock["package"] if entry["name"] == "coglink")
    assert locked["version"] == center
    if center == "2.4.3":
        assert after["pyproject.toml"] == before["pyproject.toml"]
        assert after["uv.lock"] == before["uv.lock"]


@pytest.mark.parametrize("value", [".".join(("2", "4", "2", "8")), "dev", "-2.4.2", "2.4.02"])
def test_invalid_version_leaves_files_unchanged(repo: Path, value: str) -> None:
    manifest = repo / "release.yaml"
    manifest.write_text(manifest.read_text().replace("2.4.2", value), encoding="utf-8")
    before = _snapshot(repo)
    with pytest.raises(ValueError, match="three-part numeric version"):
        version_bump.bump(repo, "edge", "patch")
    assert _snapshot(repo) == before


@pytest.mark.parametrize(("component", "impact"), [("server", "patch"), ("edge", "hotfix")])
def test_cli_rejects_unknown_component_or_impact(
    repo: Path, component: str, impact: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(version_bump, "ROOT", repo)
    before = _snapshot(repo)
    with pytest.raises(SystemExit) as error:
        version_bump.main(["--component", component, "--impact", impact])
    assert error.value.code == 2
    assert _snapshot(repo) == before


def test_metadata_mismatch_leaves_files_unchanged(repo: Path) -> None:
    project = repo / "pyproject.toml"
    project.write_text(project.read_text().replace('version = "2.4.3"', 'version = "2.0.0"'))
    before = _snapshot(repo)
    with pytest.raises(ValueError, match="must agree on center version"):
        version_bump.bump(repo, "center", "patch")
    assert _snapshot(repo) == before


def test_failed_write_restores_original_files(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    replace = Path.replace

    def fail_on_lock(path: Path, target: Path) -> Path:
        if path.name == "uv.lock.new":
            raise OSError("simulated replacement failure")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_on_lock)
    before = _snapshot(repo)
    with pytest.raises(OSError, match="simulated replacement failure"):
        version_bump.bump(repo, "center", "patch")
    assert _snapshot(repo) == before
