"""v2 per-architecture center package builder."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
VERSION = "9.9.9"


def _load_builder() -> ModuleType:
    path = ROOT / "tools" / "build_center_package.py"
    spec = importlib.util.spec_from_file_location("coglink_tools_build_center_package", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def builder() -> ModuleType:
    return _load_builder()


@pytest.fixture()
def image_tar(tmp_path: Path) -> Path:
    path = tmp_path / "input-image.tar"
    path.write_bytes(b"fake docker image tar\n")
    return path


def _build(builder: ModuleType, tmp_path: Path, image_tar: Path, arch: str = "amd64") -> Path:
    return builder.build_center_package(
        arch=arch,
        version=VERSION,
        out=tmp_path / "out",
        image_tar=image_tar,
    )


def _names(archive: Path) -> set[str]:
    with zipfile.ZipFile(archive) as bundle:
        return {name for name in bundle.namelist() if not name.endswith("/")}


def _extract(archive: Path, target: Path) -> Path:
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(target)
    return target / archive.stem


def _expected_names(stem: str) -> set[str]:
    prefix = f"{stem}/"
    relative = {
        f"images/coglink-center-{VERSION}-linux-{stem.rsplit('-', 1)[-1]}.tar",
        "compose.yaml",
        "install.sh",
        "uninstall.sh",
        "gen-secrets.sh",
        "gen-center-info.sh",
        "center.yaml.example",
        "certs/coglink-center-ca.crt",
        "manifest.json",
        "SHA256SUMS",
    }
    return {prefix + item for item in relative}


@pytest.mark.parametrize(("arch", "platform", "image_tag"), [
    ("amd64", "linux/amd64", f"coglink-center:{VERSION}"),
    ("arm64", "linux/arm64", f"coglink-center:{VERSION}-arm64"),
])
def test_naming_and_compose_selection(
    builder: ModuleType,
    tmp_path: Path,
    image_tar: Path,
    arch: str,
    platform: str,
    image_tag: str,
) -> None:
    archive = _build(builder, tmp_path, image_tar, arch)
    stem = f"CogLink-Center-{VERSION}-linux-{arch}"

    assert archive.name == f"{stem}.zip"
    names = _names(archive)
    assert names == _expected_names(stem)
    assert all(name.startswith(f"{stem}/") for name in names)

    package = _extract(archive, tmp_path / arch)
    compose = (package / "compose.yaml").read_text(encoding="utf-8")
    assert "@VERSION@" not in compose
    assert f"platform: {platform}" in compose
    assert f"image: {image_tag}" in compose
    assert "build:" not in compose
    assert (package / "images" / f"coglink-center-{VERSION}-linux-{arch}.tar").read_bytes() == (
        image_tar.read_bytes()
    )

    with zipfile.ZipFile(archive) as bundle:
        for script in ("gen-secrets.sh", "gen-center-info.sh"):
            mode = bundle.getinfo(f"{stem}/{script}").external_attr >> 16
            assert (mode & 0o777) == 0o755
    install = (package / "install.sh").read_text(encoding="utf-8")
    assert "@VERSION@" not in install
    assert f'CENTER_VERSION="{VERSION}"' in install
    assert "gen-center-info.sh" in install


def test_exact_tree_and_no_build_or_source_files(
    builder: ModuleType, tmp_path: Path, image_tar: Path
) -> None:
    archive = _build(builder, tmp_path, image_tar)
    stem = f"CogLink-Center-{VERSION}-linux-amd64"
    names = _names(archive)
    assert names == _expected_names(stem)
    assert not any(name.endswith((".py", ".pyc", ".pem", ".key", ".log")) for name in names)
    for forbidden in ("Dockerfile", "pyproject.toml", "uv.lock", "src/", "migrations/"):
        assert not any(name.startswith(f"{stem}/{forbidden}") for name in names)


def test_manifest_fields_and_file_hashes(
    builder: ModuleType, tmp_path: Path, image_tar: Path
) -> None:
    archive = _build(builder, tmp_path, image_tar)
    package = _extract(archive, tmp_path / "manifest")
    manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))

    assert manifest["schema"] == "coglink.package/v2"
    assert manifest["component"] == "center"
    assert manifest["version"] == VERSION
    assert manifest["center_id"] is None
    assert manifest["api_version"] == "v1"
    assert manifest["platform"] == "linux-amd64"
    assert manifest["image"] == f"images/coglink-center-{VERSION}-linux-amd64.tar"
    assert manifest["secrets"] == {"embedded": False, "rotation": "none"}
    assert manifest["reproducible"] is False
    assert manifest["built_at"].endswith("Z")
    assert isinstance(manifest["commit"], str) and manifest["commit"]

    listed = {entry["path"]: entry for entry in manifest["files"]}
    payload = _names(archive) - {
        f"{package.name}/manifest.json",
        f"{package.name}/SHA256SUMS",
    }
    assert set(listed) == {path.removeprefix(f"{package.name}/") for path in payload}
    for relative, entry in listed.items():
        target = package / relative
        assert entry["size"] == target.stat().st_size
        assert entry["sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()
        assert entry["mode"] in {"0644", "0755"}

    assert listed["gen-secrets.sh"]["mode"] == "0755"


def test_sha256sums_cover_every_file_except_itself(
    builder: ModuleType, tmp_path: Path, image_tar: Path
) -> None:
    archive = _build(builder, tmp_path, image_tar)
    package = _extract(archive, tmp_path / "sums")
    lines = (package / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    assert lines

    listed: dict[str, str] = {}
    for line in lines:
        digest, relative = line.split("  ", 1)
        assert len(digest) == 64 and digest == digest.lower()
        assert not Path(relative).is_absolute()
        listed[relative] = digest
        assert hashlib.sha256((package / relative).read_bytes()).hexdigest() == digest

    expected = {
        path.relative_to(package).as_posix()
        for path in package.rglob("*")
        if path.is_file() and path.name != "SHA256SUMS"
    }
    assert set(listed) == expected
    assert "manifest.json" in listed
    assert "gen-secrets.sh" in listed
    assert "images" in {Path(path).parts[0] for path in listed}


@pytest.mark.parametrize(
    "relative",
    [
        "Dockerfile",
        "src/app.py",
        "migrations/0001.sql",
        "pyproject.toml",
        "uv.lock",
        ".git/config",
        "secret.pem",
        "secret.key",
        "edge.yaml",
        "client.yaml",
        "admin.yaml",
        "center-info.yaml",
        "credentials.txt",
        "device.json",
    ],
)
def test_forbidden_files_are_rejected(
    builder: ModuleType, tmp_path: Path, relative: str
) -> None:
    package = tmp_path / "package"
    target = package / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("forbidden\n", encoding="utf-8")
    with pytest.raises(builder.PackageError):
        builder.assert_no_forbidden(package)


@pytest.mark.parametrize("state", ["missing", "empty"])
def test_missing_or_empty_image_tar_fails(
    builder: ModuleType, tmp_path: Path, state: str
) -> None:
    image = tmp_path / "image.tar"
    if state == "empty":
        image.write_bytes(b"")
    with pytest.raises(builder.PackageError):
        _build(builder, tmp_path, image)


def test_skip_build_without_image_tar_fails(builder: ModuleType, tmp_path: Path) -> None:
    with pytest.raises(builder.PackageError):
        builder.build_center_package(
            arch="amd64",
            version=VERSION,
            out=tmp_path / "out",
            skip_build=True,
        )


def test_missing_required_template_fails(builder: ModuleType, tmp_path: Path) -> None:
    root = tmp_path / "fake-root"
    (root / "ops" / "docker" / "center").mkdir(parents=True)
    (root / "ops" / "packaging" / "certs").mkdir(parents=True)
    image = tmp_path / "image.tar"
    image.write_bytes(b"image\n")

    with pytest.raises(builder.PackageError, match="compose"):
        builder.build_center_package(
            arch="amd64",
            version=VERSION,
            out=tmp_path / "out",
            image_tar=image,
            root=root,
        )
