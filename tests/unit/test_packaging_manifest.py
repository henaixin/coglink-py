"""P5-PKG-09：清单三件套与 zip 的一致性（`12` §4.4 / §9.4 / §9.7）。

这些断言只碰组装出来的包目录，不跑 PyInstaller：用一个可执行的假二进制代替
onefile 产物，验证清单的生成规则本身。真产物由 `tools/build.py` 的验收跑覆盖。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
MD5_LINE = re.compile(r"^[0-9a-f]{32}  [^\s].*$")
#: `12` §4.3 的 next_action 枚举；`install.json` 的映射只能取这五个值。
NEXT_ACTIONS = {
    "rerun_as_root",
    "install_glibc",
    "open_outbound",
    "retry_later",
    "abort_contact_vendor",
}
#: `12` §4.4 已登记的错误码（edge 六条 + client 权限一条）；
#: 打包层不得再发明第三套码。
REGISTERED_ERROR_CODES = {
    "E_EDGE_GLIBC",
    "E_EDGE_PERM",
    "E_EDGE_NET",
    "E_EDGE_TOKEN",
    "E_EDGE_ENROLL_RATE",
    "E_EDGE_ENROLL_CONFLICT",
    "E_CLIENT_PERM",
}


def _release_version() -> str:
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[2]
    loaded = yaml.safe_load((root / "release.yaml").read_text(encoding="utf-8"))
    return str(loaded["version"])


_PACK_VERSION = _release_version()

FAKE_BINARY = (
    f'#!/bin/sh\nif [ "$1" = "--version" ]; then echo {_PACK_VERSION}; exit 0; fi\nexit 0\n'
)


def _load_build_module() -> ModuleType:
    """`tools/` 不是包，按文件路径加载，避免与仓库根的 `build/` 目录重名。"""
    path = ROOT / "tools" / "build.py"
    spec = importlib.util.spec_from_file_location("coglink_tools_build", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def build_module() -> ModuleType:
    return _load_build_module()


@pytest.fixture()
def fake_binary(tmp_path: Path) -> Path:
    path = tmp_path / "fake-coglink"
    path.write_text(FAKE_BINARY, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _md5(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("target", ["edge", "client"])
def test_assemble_writes_consistent_manifest_checksums_and_zip(
    build_module: ModuleType, fake_binary: Path, tmp_path: Path, target: str
) -> None:
    dist = tmp_path / "dist"
    package = build_module.assemble_package(target, fake_binary, dist=dist)

    install = json.loads((package / "install.json").read_text(encoding="utf-8"))
    manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
    checksums = (package / "checksums.txt").read_text(encoding="utf-8").splitlines()

    assert install["schema"] == "coglink.pack/v1"
    assert install["kind"] == target
    assert install["version"] == _PACK_VERSION
    assert manifest["pack"] == f"coglink-{target}"
    assert manifest["version"] == _PACK_VERSION
    assert manifest["reproducible"] is False
    assert manifest["build"]["commit"]

    # checksums 只覆盖 payload，格式是 `md5  文件名`（32 位小写）。
    listed = {}
    for line in checksums:
        assert MD5_LINE.match(line), line
        digest, path = line.split("  ", 1)
        listed[path] = digest
        assert _md5(package / path) == digest

    # manifest 的文件清单 = payload + checksums.txt，且逐条与实际一致。
    manifest_files = {item["path"]: item for item in manifest["files"]}
    assert set(manifest_files) == set(listed) | {"checksums.txt"}
    assert "manifest.json" not in manifest_files
    for path, item in manifest_files.items():
        assert item["size"] == (package / path).stat().st_size
        assert item["md5"] == _md5(package / path)

    # install.json 的 artifacts[].md5 与实际二进制一致。
    for artifact in install["artifacts"]:
        assert artifact["md5"] == _md5(package / artifact["path"])

    # install.json 的 error_codes → next_action 只能落在 §4.3 枚举内。
    assert install["error_codes"]
    for code, entry in install["error_codes"].items():
        assert entry["next_action"] in NEXT_ACTIONS, code
        assert entry["message"]

    archive = dist / f"{package.name}.zip"
    assert archive.is_file()
    sidecar = dist / f"{package.name}.zip.md5"
    assert sidecar.read_text(encoding="utf-8") == f"{_md5(archive)}  {archive.name}\n"

    with zipfile.ZipFile(archive) as bundle:
        names = {name for name in bundle.namelist() if not name.endswith("/")}
    assert names == set(manifest_files) | {"manifest.json"}


def test_checksums_use_only_md5(
    build_module: ModuleType, fake_binary: Path, tmp_path: Path
) -> None:
    package = build_module.assemble_package("edge", fake_binary, dist=tmp_path / "dist")
    text = (package / "checksums.txt").read_text(encoding="utf-8")
    assert "sha256" not in text
    assert "MD5:" not in text


def test_global_manifest_uses_only_md5(
    build_module: ModuleType, fake_binary: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`12` §9.4 / §9.6：全局 `dist/manifest.json` 也只用 32 位小写 MD5。"""
    dist = tmp_path / "dist"
    dist.mkdir()
    artifact = dist / "coglink-edge"
    artifact.write_bytes(fake_binary.read_bytes())
    artifact.chmod(0o755)
    monkeypatch.setattr(build_module, "DIST", dist)
    monkeypatch.setattr(build_module, "BUILD", tmp_path / "build")
    monkeypatch.setattr(build_module, "PACKS", tmp_path / "packs")

    assert build_module.main(["--only", "edge", "--assemble-only"]) == 0
    manifest = json.loads((dist / "manifest.json").read_text(encoding="utf-8"))
    assert "sha256" not in json.dumps(manifest)
    assert manifest["artifacts"][0]["md5"] == _md5(artifact)
    assert re.fullmatch(r"[0-9a-f]{32}", manifest["artifacts"][0]["md5"])


@pytest.mark.parametrize("target", ["edge", "client", "admin"])
def test_install_json_only_registers_documented_error_codes(
    build_module: ModuleType, fake_binary: Path, tmp_path: Path, target: str
) -> None:
    binary = None if target == "admin" else fake_binary
    package = build_module.assemble_package(target, binary, dist=tmp_path / "dist")
    install = json.loads((package / "install.json").read_text(encoding="utf-8"))
    assert set(install["error_codes"]) <= REGISTERED_ERROR_CODES


def test_packaging_sources_do_not_invent_error_codes() -> None:
    pattern = re.compile(r"\bE_[A-Z][A-Z0-9_]*\b")
    found: set[str] = set()
    for path in (ROOT / "tools" / "build.py", ROOT / "ops" / "packaging" / "install.sh"):
        found.update(pattern.findall(path.read_text(encoding="utf-8")))
    assert found <= REGISTERED_ERROR_CODES, sorted(found - REGISTERED_ERROR_CODES)


def test_installer_error_codes_are_subset_of_install_json(
    build_module: ModuleType, fake_binary: Path, tmp_path: Path
) -> None:
    """安装器文本面出现的错误码必须 ⊆ 三包 `install.json` 的 `error_codes` 并集。

    与验收命令同一口径（`grep -oE "E_[A-Z_]+"`，不加词边界），防止变量名
    里的字符片段（如 `STATE_DIR`）被误认为新错误码后悄悄进包。
    """
    pattern = re.compile(r"E_[A-Z_]+")
    found = set(
        pattern.findall((ROOT / "ops" / "packaging" / "install.sh").read_text(encoding="utf-8"))
    )

    registered: set[str] = set()
    for target in ("edge", "client", "admin"):
        binary = None if target == "admin" else fake_binary
        package = build_module.assemble_package(target, binary, dist=tmp_path / target)
        install = json.loads((package / "install.json").read_text(encoding="utf-8"))
        registered.update(install["error_codes"])

    assert found <= registered, sorted(found - registered)


def test_edge_token_injection_only_lives_in_binary(
    build_module: ModuleType,
    fake_binary: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5-04：令牌只在构建期临时文件与二进制里，交付文本面零命中。"""
    token = "edge-token-build-only-4f8a2c"
    dist = tmp_path / "dist"
    build = tmp_path / "build"
    monkeypatch.setattr(build_module, "DIST", dist)
    monkeypatch.setattr(build_module, "BUILD", build)

    seen: dict[str, object] = {}

    def fake_pyinstaller(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        for index, item in enumerate(command):
            if item != "--add-data":
                continue
            source = Path(command[index + 1].split(os.pathsep, 1)[0])
            if source.name == build_module.EDGE_TOKEN_FILENAME:
                seen["path"] = source
                seen["content"] = source.read_text(encoding="utf-8")
        artifact = dist / "coglink-edge"
        artifact.write_bytes(b"\x7fELF\x00" + token.encode("utf-8"))
        artifact.chmod(0o755)
        return subprocess.CompletedProcess(command, 0, "", "")

    with monkeypatch.context() as scoped:
        scoped.setattr(build_module.subprocess, "run", fake_pyinstaller)
        artifact = build_module.build_one("edge", edge_token=token)

    staged = seen["path"]
    assert isinstance(staged, Path)
    assert seen["content"] == token
    assert not staged.exists(), "构建结束后临时令牌文件必须删除"
    assert token.encode() in artifact.read_bytes(), "令牌应被打进二进制"

    package = build_module.assemble_package("edge", artifact, dist=dist)
    assert not (package / build_module.EDGE_TOKEN_FILENAME).exists()
    for path in package.rglob("*"):
        if path.is_file() and path.suffix in {".json", ".txt", ".yaml", ".yml", ".sh", ".md"}:
            assert token.encode() not in path.read_bytes(), path


def test_assemble_is_idempotent(
    build_module: ModuleType, fake_binary: Path, tmp_path: Path
) -> None:
    dist = tmp_path / "dist"
    first = build_module.assemble_package("edge", fake_binary, dist=dist)
    before = {
        path.relative_to(first).as_posix(): _md5(path)
        for path in first.rglob("*")
        if path.is_file()
    }
    second = build_module.assemble_package("edge", fake_binary, dist=dist)
    after = {
        path.relative_to(second).as_posix(): _md5(path)
        for path in second.rglob("*")
        if path.is_file()
    }
    assert second.name == first.name
    assert after == before
