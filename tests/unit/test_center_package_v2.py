"""v2 per-architecture center package builder."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
import zipfile
from pathlib import Path
from types import ModuleType

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
VERSION = "9.9.9"
PUBLIC_URL = "https://center.example.com:10443"
CUSTOM_CA_PEM = """-----BEGIN CERTIFICATE-----
MIIBszCCAVmgAwIBAgIUQ2VudGVySW5mb1Rlc3RDQTAxDQYJKoZIhvcNAQEL
-----END CERTIFICATE-----
"""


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
        "center.yaml.example",
        "images/certs/coglink-center-ca.crt",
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
    assert {entry.name for entry in package.iterdir()} == {
        "center.yaml.example", "compose.yaml", "data", "images", "install.sh",
        "manifest.json", "SHA256SUMS", "uninstall.sh",
    }
    assert not list((package / "data").iterdir())
    compose = (package / "compose.yaml").read_text(encoding="utf-8")
    assert "@VERSION@" not in compose
    assert f"platform: {platform}" in compose
    assert f"image: {image_tag}" in compose
    assert "build:" not in compose
    assert (package / "images" / f"coglink-center-{VERSION}-linux-{arch}.tar").read_bytes() == (
        image_tar.read_bytes()
    )

    with zipfile.ZipFile(archive) as bundle:
        for script in ("install.sh", "uninstall.sh"):
            mode = bundle.getinfo(f"{stem}/{script}").external_attr >> 16
            assert (mode & 0o777) == 0o755
    install = (package / "install.sh").read_text(encoding="utf-8")
    assert "@VERSION@" not in install
    assert "center-info" not in install
    assert "gen-center-info.sh" not in install


@pytest.mark.parametrize("change", ["extra", "missing"])
def test_builder_rejects_package_tree_drift(
    builder: ModuleType, tmp_path: Path, image_tar: Path, change: str
) -> None:
    archive = _build(builder, tmp_path, image_tar)
    package = _extract(archive, tmp_path / "tree")
    image_name = next((package / "images").iterdir()).name
    if change == "extra":
        (package / "extra.txt").touch()
    else:
        (package / "uninstall.sh").unlink()

    with pytest.raises(builder.PackageError, match="包文件集不符合"):
        builder._assert_exact_tree(package, package.name, image_name)


def _key_paths(mapping: dict, prefix: str = "") -> set[str]:
    paths = set()
    for key, value in mapping.items():
        path = f"{prefix}{key}"
        paths.add(path)
        if isinstance(value, dict):
            paths.update(_key_paths(value, f"{path}."))
    return paths


def test_center_templates_have_the_same_keys_and_package_uses_placeholders(
    builder: ModuleType, tmp_path: Path, image_tar: Path
) -> None:
    archive = _build(builder, tmp_path, image_tar)
    docker = ROOT / "ops" / "docker"
    templates = (
        docker / "center.yaml",
        docker / "center" / "center.yaml.example",
        ROOT / "ops" / "examples" / "center.yaml",
    )
    sources = [yaml.safe_load(path.read_text(encoding="utf-8")) for path in templates]
    source_keys = _key_paths(sources[0])
    for source in sources[1:]:
        assert _key_paths(source) == source_keys

    with zipfile.ZipFile(archive) as bundle:
        packaged = yaml.safe_load(bundle.read(f"{archive.stem}/center.yaml.example"))
    assert _key_paths(packaged) == source_keys
    for template in [*sources, packaged]:
        tokens = template["tokens"]
        assert set(tokens) == {"edge_enroll", "admin"}
        for purpose in tokens:
            assert re.fullmatch(rf"{purpose}-0{{32}}", tokens[purpose]), f"{purpose} 非占位符"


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

    assert listed["install.sh"]["mode"] == "0755"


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
    assert "uninstall.sh" in listed
    assert "images" in {Path(path).parts[0] for path in listed}


def test_custom_ca_packaged_and_validated_url_not_packaged(
    builder: ModuleType, tmp_path: Path, image_tar: Path
) -> None:
    ca_file = tmp_path / "custom-ca.crt"
    ca_file.write_text(CUSTOM_CA_PEM, encoding="utf-8")

    archive = builder.build_center_package(
        arch="amd64",
        version=VERSION,
        out=tmp_path / "out",
        image_tar=image_tar,
        ca_file=ca_file,
        public_url=PUBLIC_URL,
    )
    package = _extract(archive, tmp_path / "custom")

    assert (package / "images" / "certs" / "coglink-center-ca.crt").read_text(
        encoding="utf-8"
    ) == CUSTOM_CA_PEM
    assert not (package / "center.yaml").exists()
    example = yaml.safe_load((package / "center.yaml.example").read_text(encoding="utf-8"))
    assert example["server"]["public_url"] == "https://center.example.invalid"

    manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
    listed = {entry["path"]: entry for entry in manifest["files"]}
    ca_entry = listed["images/certs/coglink-center-ca.crt"]
    assert ca_entry["sha256"] == hashlib.sha256(CUSTOM_CA_PEM.encode()).hexdigest()
    assert f"{ca_entry['sha256']}  images/certs/coglink-center-ca.crt" in (
        package / "SHA256SUMS"
    ).read_text(encoding="utf-8")


def test_default_ca_and_example_are_unchanged(
    builder: ModuleType, tmp_path: Path, image_tar: Path
) -> None:
    archive = _build(builder, tmp_path, image_tar)
    package = _extract(archive, tmp_path / "defaults")

    assert (package / "images" / "certs" / "coglink-center-ca.crt").read_bytes() == (
        ROOT / "ops" / "packaging" / "certs" / "coglink-center-ca.crt"
    ).read_bytes()
    assert (package / "center.yaml.example").read_bytes() == (
        ROOT / "ops" / "docker" / "center" / "center.yaml.example"
    ).read_bytes()


@pytest.mark.parametrize(
    "public_url",
    [
        "center.example.com:10443",
        "http://center.example.com",
        "https:///missing-host",
        "https://center.example.com/",
        "https://center.example.com/base",
        "https://center.example.com?x=1",
        "https://center.example.com#fragment",
        "https://user@center.example.com",
        "https://center.example.com:",
        "https://center.example.com:not-a-port",
        "https://center.example.com:70000",
    ],
)
def test_invalid_public_url_fails(
    builder: ModuleType, tmp_path: Path, image_tar: Path, public_url: str
) -> None:
    with pytest.raises(builder.PackageError, match="public_url"):
        builder.build_center_package(
            arch="amd64",
            version=VERSION,
            out=tmp_path / "out",
            image_tar=image_tar,
            public_url=public_url,
        )


@pytest.mark.parametrize(
    "payload",
    [
        "not a certificate\n",
        "-----BEGIN CERTIFICATE-----\n",
        "-----BEGIN CERTIFICATE-----\n!!!\n-----END CERTIFICATE-----\n",
        "-----BEGIN PRIVATE KEY-----\n",
    ],
)
def test_invalid_ca_file_fails(
    builder: ModuleType, tmp_path: Path, image_tar: Path, payload: str
) -> None:
    ca_file = tmp_path / "bad-ca.crt"
    ca_file.write_text(payload, encoding="utf-8")

    with pytest.raises(builder.PackageError, match="CA"):
        builder.build_center_package(
            arch="amd64",
            version=VERSION,
            out=tmp_path / "out",
            image_tar=image_tar,
            ca_file=ca_file,
        )


def test_cli_accepts_ca_file_and_public_url(
    builder: ModuleType, tmp_path: Path, image_tar: Path
) -> None:
    ca_file = tmp_path / "cli-ca.crt"
    ca_file.write_text(CUSTOM_CA_PEM, encoding="utf-8")
    out = tmp_path / "cli-out"

    code = builder.main(
        [
            "--arch",
            "amd64",
            "--version",
            VERSION,
            "--image-tar",
            str(image_tar),
            "--ca-file",
            str(ca_file),
            "--public-url",
            PUBLIC_URL,
            "--out",
            str(out),
        ]
    )

    assert code == 0
    package = _extract(out / f"CogLink-Center-{VERSION}-linux-amd64.zip", tmp_path / "cli")
    assert (package / "images" / "certs" / "coglink-center-ca.crt").read_text(
        encoding="utf-8"
    ) == CUSTOM_CA_PEM
    example = yaml.safe_load((package / "center.yaml.example").read_text(encoding="utf-8"))
    assert example["server"]["public_url"] == "https://center.example.invalid"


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
