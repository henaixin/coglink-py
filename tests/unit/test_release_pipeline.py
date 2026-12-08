"""P6-05：`release-v1.yaml` 驱动的四包装配 / 静态门禁 / 打包索引。

这些用例只碰 `tools/` 里的流水线脚本，不跑 PyInstaller：
用可执行的假二进制代替 onefile 产物，验证「包内容清单只来自 release-v1.yaml」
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
from dataclasses import replace
from pathlib import Path
from types import ModuleType

import pytest

from coglink import __version__

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

#: 假二进制里带一个 token 字面量，供 verify_pack 的「token 只在二进制」分支通过。
EDGE_TOKEN = "test-edge-token-4f8a2c"


def _release_version() -> str:
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[2]
    loaded = yaml.safe_load((root / "release-v1.yaml").read_text(encoding="utf-8"))
    return str(loaded["version"])


_PACK_VERSION = _release_version()

FAKE_BINARY = (
    f'#!/bin/sh\nif [ "$1" = "--version" ]; then echo {_PACK_VERSION}; exit 0; fi\nexit 0\n'
)
EDGE_FAKE_BINARY = (
    "#!/bin/sh\n# build token: "
    + EDGE_TOKEN
    + f'\nif [ "$1" = "--version" ]; then echo {_PACK_VERSION}; exit 0; fi\nexit 0\n'
)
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
    edge_binary = tmp_path / "fake-edge"
    edge_binary.write_text(EDGE_FAKE_BINARY, encoding="utf-8")
    edge_binary.chmod(edge_binary.stat().st_mode | stat.S_IXUSR)
    packs: dict[str, Path] = {}
    for name in PACK_NAMES:
        kind = name.removeprefix("coglink-")
        binary = fake_binary if kind == "client" else edge_binary if kind == "edge" else None
        packs[kind] = assemble_module.assemble_pack(
            kind, binary=binary, output_root=tmp_path / "packs"
        )
    return packs


def test_default_manifest_is_release_v1(release_common: ModuleType) -> None:
    """v1 流水线默认只读 release-v1.yaml；release.yaml 已是 v2 清单。"""
    assert release_common.RELEASE_PATH == ROOT / "release-v1.yaml"
    release = release_common.load_release()
    assert tuple(release.packs) == PACK_NAMES
    assert release.version == __version__


def test_release_v1_yaml_is_the_single_source_of_four_packs(release_common: ModuleType) -> None:
    release = release_common.load_release()
    assert release.version == __version__
    assert tuple(release.packs) == PACK_NAMES
    for name, spec in release.packs.items():
        expected_platforms = (
            ("linux-x86_64", "linux-arm64") if name == "coglink-edge" else ("linux-x86_64",)
        )
        assert spec.platforms == expected_platforms, name
        assert spec.include, name
        assert spec.exclude, name
        assert spec.sources, f"{name} 没有声明包内容来源"


def test_release_yaml_sources_exist_or_are_generated(release_common: ModuleType) -> None:
    """R6-01：yaml 里写下的源必须真存在，不能靠装配器静默跳过。"""
    release = release_common.load_release()
    for name, spec in release.packs.items():
        for source in spec.sources:
            if source.generated:
                continue
            if source.source.startswith("dist/"):
                # 单元测试不构建产物；dist/ 下的二进制由 tools/build.py 生成，
                # 由构建/装配/verify_pack 门禁负责，不在这个静态检查里要求存在。
                continue
            assert (ROOT / source.source).exists(), f"{name} 的源不存在：{source.source}"


def test_verify_pack_reports_declared_but_absent_include(
    assemble_module: ModuleType, verify_module: ModuleType, fake_binary: Path, tmp_path: Path
) -> None:
    """R6-01：release-v1.yaml 声明了 `service/**` 但包里没有 → 门禁点名失败。"""
    _assemble_all(assemble_module, fake_binary, tmp_path)
    release = verify_module.rc.load_release()
    edge = release.spec("edge")
    patched = replace(edge, include=(*edge.include, "service/**"))
    custom = replace(release, packs={**release.packs, "coglink-edge": patched})

    report = verify_module.verify(tmp_path / "packs", release=custom)
    failures = [check for check in report.checks if check.status == "failed"]
    assert report.packages["edge"] and failures, "声明了但没落包应判失败"
    details = "\n".join(check.detail for check in failures)
    assert "service/**" in details, details


@pytest.mark.parametrize("kind", ["client", "edge", "admin", "center"])
def test_assemble_pack_has_required_metadata(
    assemble_module: ModuleType, fake_binary: Path, tmp_path: Path, kind: str
) -> None:
    binary = fake_binary if kind in {"client", "edge"} else None
    package = assemble_module.assemble_pack(kind, binary=binary, output_root=tmp_path / "packs")

    # R15：client 包不再带 install.sh（改为 AGENT-INSTALL.md 由 Agent 自装）
    if kind == "client":
        assert (package / "AGENT-INSTALL.md").is_file()
        assert not (package / "install.sh").exists()
    else:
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
        ("client", ("bin/coglink-client", "mcp/coglink.mcp.json", "config/client.yaml")),
        ("edge", ("bin/coglink-edge",)),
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


def test_windows_edge_assembles_both_binaries(
    assemble_module: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rc = assemble_module.rc
    monkeypatch.setattr(rc, "EXE_SUFFIX", ".exe")
    monkeypatch.setattr(rc, "host_platform", lambda: "windows-x86_64")
    monkeypatch.setitem(rc.REQUIRED_BY_KIND, "edge", ("bin/coglink-edge.exe",))
    binary = tmp_path / "coglink-edge.exe"
    binary.write_bytes(b"MZwindowed")
    console = tmp_path / "coglink-edge-console.exe"
    console.write_bytes(b"MZconsole")

    package = assemble_module.assemble_pack("edge", binary=binary, output_root=tmp_path / "packs")

    assert sorted(path.name for path in (package / "bin").iterdir()) == [console.name, binary.name]
    manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
    checksums = (package / "checksums.txt").read_text(encoding="utf-8").splitlines()
    listed = {item["path"]: item["md5"] for item in manifest["files"]}
    for source in (binary, console):
        relative = f"bin/{source.name}"
        assert (package / relative).read_bytes() == source.read_bytes()
        assert listed[relative] == _md5(source)
        assert f"{_md5(source)}  {relative}" in checksums


def test_v1_assembly_renders_bundled_ssh_notices(
    assemble_module: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(assemble_module.rc, "BUILD", tmp_path)
    monkeypatch.delenv("COGLINK_BUNDLED_SSH_DIR", raising=False)
    assert "随包分发的非 Python 组件" not in assemble_module._notices_source().read_text()
    monkeypatch.setenv("COGLINK_BUNDLED_SSH_DIR", "bin/ssh")
    notice = assemble_module._notices_source().read_text(encoding="utf-8")
    for expected in (
        "随包分发的非 Python 组件", "OpenSSH `10.4.0.0p1-Preview`（BSD）", "OpenSSL/libcrypto",
        "bin/ssh/LICENSE.txt", "bin/ssh/NOTICE.txt",
    ):
        assert expected in notice


def test_macos_client_assembly_uses_package_root_config(
    assemble_module: ModuleType, verify_module: ModuleType,
    fake_binary: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(assemble_module.rc, "host_platform", lambda: "macos-arm64")
    output_root = tmp_path / "packs"
    package = assemble_module.assemble_pack("client", binary=fake_binary, output_root=output_root)

    assert (package / "client.yaml").is_file()
    assert not (package / "config/client.yaml").exists()
    payload = json.loads((package / "install.json").read_text(encoding="utf-8"))
    assert payload["install"]["config"] == "client.yaml"
    assert payload["steps"] == [
        {"id": "doctor", "cmd": "./bin/coglink-client doctor --config client.yaml"},
    ]
    report = verify_module.verify(output_root, kinds=["client"])
    assert report.ok, [check for check in report.checks if not check.ok]


def test_macos_edge_assembly_drops_installers(
    assemble_module: ModuleType, verify_module: ModuleType,
    fake_binary: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rc = assemble_module.rc
    monkeypatch.setattr(rc, "host_platform", lambda: "macos-arm64")
    release = rc.load_release()
    spec = release.spec("edge")
    spec = replace(spec, include=(*spec.include, "install.ps1"))
    release = replace(release, packs={**release.packs, spec.name: spec})
    sources = assemble_module._sources
    installer = tmp_path / "install.ps1"
    installer.write_text("# fixture\n", encoding="ascii")
    monkeypatch.setattr(
        assemble_module, "_sources",
        lambda spec, binary: {**sources(spec, binary), installer.name: installer},
    )

    output_root = tmp_path / "packs"
    package = assemble_module.assemble_pack(
        "edge", binary=fake_binary, output_root=output_root, release=release,
    )
    for name in ("install.json", "manifest.json"):
        payload = json.loads((package / name).read_text(encoding="utf-8"))
        assert payload["platform"]["os"] == "macos"
    for name in ("install.sh", "install.ps1", "start.cmd"):
        assert not (package / name).exists()
    report = verify_module.verify(output_root, kinds=["edge"], release=release)
    assert report.ok, [check for check in report.checks if not check.ok]


def test_verify_pack_passes_for_all_four(
    assemble_module: ModuleType, verify_module: ModuleType, fake_binary: Path, tmp_path: Path
) -> None:
    packs = _assemble_all(assemble_module, fake_binary, tmp_path)
    report = verify_module.verify(tmp_path / "packs", edge_token=EDGE_TOKEN)
    failures = [check for check in report.checks if not check.ok]
    assert report.ok, "\n".join(f"{item.id}: {item.detail}" for item in failures)
    assert set(report.packages) == set(packs)
    assert report.skipped == 0


def test_verify_pack_marks_missing_token_as_skipped(
    assemble_module: ModuleType, verify_module: ModuleType, fake_binary: Path, tmp_path: Path
) -> None:
    """R6-03：没提供 token 时是 skipped，不是 ok；汇总里单独计数。"""
    _assemble_all(assemble_module, fake_binary, tmp_path)
    report = verify_module.verify(tmp_path / "packs", edge_token=None)
    token_checks = [check for check in report.checks if check.id == "edge_token"]
    assert token_checks
    assert all(check.status == "skipped" for check in token_checks)
    assert all(not check.ok for check in token_checks)
    assert report.skipped == len(token_checks)
    summary = report.payload()["summary"]
    assert summary["skipped"] == len(token_checks)
    assert summary["passed"] + summary["failed"] + summary["skipped"] == summary["total"]


def test_verify_pack_names_whitelist_violation(
    assemble_module: ModuleType, verify_module: ModuleType, fake_binary: Path, tmp_path: Path
) -> None:
    _assemble_all(assemble_module, fake_binary, tmp_path)
    rogue = tmp_path / "packs" / f"coglink-edge-{_PACK_VERSION}-linux-x86_64" / "debug.log"
    rogue.write_text("not allowed\n", encoding="utf-8")

    report = verify_module.verify(tmp_path / "packs")
    assert not report.ok
    details = "\n".join(item.detail for item in report.checks if not item.ok)
    assert "debug.log" in details


def test_center_pack_build_context_is_self_contained(
    assemble_module: ModuleType, verify_module: ModuleType, tmp_path: Path
) -> None:
    """R6-02：center 包解到临时目录后，构建上下文不引用包外路径。"""
    package = assemble_module.assemble_pack("center", output_root=tmp_path / "packs")
    for relative in (
        "pyproject.toml",
        "src/coglink/center/__main__.py",
        "src/coglink/common/db.py",
        "migrations/center_forward/0001_v1.sql",
    ):
        assert (package / relative).is_file(), f"center 包缺构建输入：{relative}"

    compose = (package / "compose.yaml").read_text(encoding="utf-8")
    dockerfile = (package / "Dockerfile").read_text(encoding="utf-8")
    readme = (package / "README.md").read_text(encoding="utf-8")
    for name, text in (
        ("compose.yaml", compose),
        ("Dockerfile", dockerfile),
        ("README.md", readme),
    ):
        assert "/home/" not in text, f"{name} 仍含开发机绝对路径"
    assert "../" not in compose, "compose 的 build context 越出包根"
    assert "../" not in dockerfile, "Dockerfile 的 COPY 越出包根"
    assert "context: ." in compose

    report = verify_module.verify(tmp_path / "packs", kinds=["center"])
    context_checks = [check for check in report.checks if check.id == "center_context"]
    assert context_checks and context_checks[0].status == "passed", context_checks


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
