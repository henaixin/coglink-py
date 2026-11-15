"""P6-05：`release.yaml` 驱动的四包装配 / 静态门禁 / 打包索引。

这些用例只碰 `tools/` 里的流水线脚本，不跑 PyInstaller：
用可执行的假二进制代替 onefile 产物，验证「包内容清单只来自 release.yaml」
这一条主链路。真产物由 `tools/build.py` 的验收跑覆盖。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import stat
import sys
import tarfile
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

from coglink import __version__

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FAKE_BINARY = '#!/bin/sh\nif [ "$1" = "--version" ]; then echo 1.0.0; exit 0; fi\nexit 0\n'
PACK_NAMES = ("coglink-client", "coglink-edge", "coglink-center", "coglink-admin")


def _load(name: str) -> ModuleType:
    path = ROOT / "tools" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"coglink_tools_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def release_common() -> ModuleType:
    return _load("release_common")


@pytest.fixture(scope="module")
def assemble_module() -> ModuleType:
    return _load("assemble")


@pytest.fixture(scope="module")
def package_module() -> ModuleType:
    return _load("package")


@pytest.fixture(scope="module")
def verify_module() -> ModuleType:
    return _load("verify_pack")


@pytest.fixture()
def fake_binary(tmp_path: Path) -> Path:
    path = tmp_path / "fake-coglink"
    path.write_text(FAKE_BINARY, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _md5(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


def _assemble_all(
    assemble_module: ModuleType, fake_binary: Path, tmp_path: Path
) -> dict[str, Path]:
    packs: dict[str, Path] = {}
    for name in PACK_NAMES:
        kind = name.removeprefix("coglink-")
        binary = fake_binary if kind in {"client", "edge"} else None
        packs[kind] = assemble_module.assemble_pack(
            kind, binary=binary, output_root=tmp_path / "packs"
        )
    return packs


def test_release_yaml_is_the_single_source_of_four_packs(release_common: ModuleType) -> None:
    release = release_common.load_release()
    assert release.version == __version__
    assert tuple(release.packs) == PACK_NAMES
    for name, spec in release.packs.items():
        assert spec.platforms == ("linux-x86_64",), name
        assert spec.include, name
        assert spec.exclude, name


@pytest.mark.parametrize("kind", ["client", "edge", "admin", "center"])
def test_assemble_pack_has_required_metadata(
    assemble_module: ModuleType, fake_binary: Path, tmp_path: Path, kind: str
) -> None:
    binary = fake_binary if kind in {"client", "edge"} else None
    package = assemble_module.assemble_pack(kind, binary=binary, output_root=tmp_path / "packs")

    assert (package / "install.sh").is_file()
    assert (package / "checksums.txt").is_file()
    assert (package / "manifest.json").is_file()
    assert (package / "install.json").is_file()

    manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema"] == "coglink.manifest/v1"
    assert manifest["pack"] == f"coglink-{kind}"
    assert manifest["version"] == __version__
    assert manifest["reproducible"] is False
    listed = {item["path"]: item for item in manifest["files"]}
    assert "manifest.json" not in listed
    assert "checksums.txt" in listed
    for relative, item in listed.items():
        assert item["size"] == (package / relative).stat().st_size
        assert item["md5"] == _md5(package / relative)

    install = json.loads((package / "install.json").read_text(encoding="utf-8"))
    assert install["kind"] == kind
    assert install["version"] == __version__

    for line in (package / "checksums.txt").read_text(encoding="utf-8").splitlines():
        digest, relative = line.split("  ", 1)
        assert len(digest) == 32 and digest == digest.lower()
        assert _md5(package / relative) == digest


@pytest.mark.parametrize(
    ("kind", "required"),
    [
        ("client", ("bin/coglink-client", "mcp/coglink.mcp.json", "config/client.example.yaml")),
        ("edge", ("bin/coglink-edge", "config/edge.example.yaml")),
        ("center", ("Dockerfile", "compose.yaml", "center.yaml", "README.md")),
        ("admin", ("skills/coglink-admin/SKILL.md", "connect/coglink-admin.json")),
    ],
)
def test_pack_contents_follow_spec(
    assemble_module: ModuleType,
    fake_binary: Path,
    tmp_path: Path,
    kind: str,
    required: tuple[str, ...],
) -> None:
    binary = fake_binary if kind in {"client", "edge"} else None
    package = assemble_module.assemble_pack(kind, binary=binary, output_root=tmp_path / "packs")
    for relative in required:
        assert (package / relative).is_file(), f"{kind} 缺 {relative}"


def test_edge_pack_has_no_mcp(
    assemble_module: ModuleType, fake_binary: Path, tmp_path: Path
) -> None:
    package = assemble_module.assemble_pack("edge", binary=fake_binary, output_root=tmp_path)
    assert not (package / "mcp").exists()
    for path in package.rglob("*"):
        if path.is_file() and path.suffix in {".json", ".yaml", ".md", ".sh"}:
            assert "mcpServers" not in path.read_text(encoding="utf-8"), path


def test_verify_pack_passes_for_all_four(
    assemble_module: ModuleType, verify_module: ModuleType, fake_binary: Path, tmp_path: Path
) -> None:
    packs = _assemble_all(assemble_module, fake_binary, tmp_path)
    report = verify_module.verify(tmp_path / "packs")
    failures = [check for check in report.checks if not check.ok]
    assert report.ok, "\n".join(f"{item.id}: {item.detail}" for item in failures)
    assert set(report.packages) == set(packs)


def test_verify_pack_names_whitelist_violation(
    assemble_module: ModuleType, verify_module: ModuleType, fake_binary: Path, tmp_path: Path
) -> None:
    _assemble_all(assemble_module, fake_binary, tmp_path)
    rogue = tmp_path / "packs" / "coglink-edge-1.0.0-linux-x86_64" / "debug.log"
    rogue.write_text("not allowed\n", encoding="utf-8")

    report = verify_module.verify(tmp_path / "packs")
    assert not report.ok
    details = "\n".join(item.detail for item in report.checks if not item.ok)
    assert "debug.log" in details


def test_package_writes_zip_md5_and_index(
    assemble_module: ModuleType, package_module: ModuleType, fake_binary: Path, tmp_path: Path
) -> None:
    _assemble_all(assemble_module, fake_binary, tmp_path)
    dist = tmp_path / "dist"
    package_module.package_all(packs_root=tmp_path / "packs", dist=dist)

    index = json.loads((dist / "coglink-index.json").read_text(encoding="utf-8"))
    assert index["schema"] == "coglink.index/v1"
    assert index["latest"] == __version__
    assert index["signature"] is None
    artifacts = index["releases"][0]["artifacts"]
    assert {item["kind"] for item in artifacts} == {"client", "edge", "center", "admin"}
    for item in artifacts:
        archive = dist / item["url"]
        assert archive.is_file(), item
        assert item["md5"] == _md5(archive)
        assert item["size"] == archive.stat().st_size
        assert (dist / f"{archive.name}.md5").read_text(encoding="utf-8") == (
            f"{_md5(archive)}  {archive.name}\n"
        )

    assert (dist / "index.md5").read_text(encoding="utf-8") == (
        f"{_md5(dist / 'coglink-index.json')}  coglink-index.json\n"
    )
    center = next(item for item in artifacts if item["kind"] == "center")
    assert center["url"].endswith(".tar.gz")
    with tarfile.open(dist / center["url"], "r:gz") as bundle:
        names = bundle.getnames()
    assert any(name.endswith("/Dockerfile") for name in names)
    assert any(name.endswith("/compose.yaml") for name in names)


def test_zip_sets_utf8_flag_for_non_ascii_names(
    assemble_module: ModuleType, package_module: ModuleType, fake_binary: Path, tmp_path: Path
) -> None:
    package = assemble_module.assemble_pack("admin", binary=None, output_root=tmp_path / "packs")
    (package / "中文说明.txt").write_text("中文名\n", encoding="utf-8")

    archive = package_module.package_pack(package, dist=tmp_path / "dist", kind="admin")
    with zipfile.ZipFile(archive) as bundle:
        info = bundle.getinfo("中文说明.txt")
    assert info.flag_bits & 0x800
