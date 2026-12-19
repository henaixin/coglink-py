"""R28：`tools/build_putty.py` 的源码锁定与产物校验。

构建本身要 MinGW（CI 里跑），这里只测三件在本地就能判真假的约定：
锁文件必须完整、源码包哈希必须命中、产物必须是"PE32+ + 系统 DLL"。
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import sys
import tarfile
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("build_putty", ROOT / "tools" / "build_putty.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["build_putty"] = module
    spec.loader.exec_module(module)
    return module


build_putty = _load()


def _lock(tmp_path: Path, **overrides: object) -> Path:
    data: dict[str, object] = {
        "version": "0.85",
        "url": "https://example.test/putty-0.85.tar.gz",
        "sha256": "a" * 64,
        "targets": ["plink", "pscp", "puttygen"],
    }
    data.update(overrides)
    path = tmp_path / "putty.lock.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_repository_lock_is_pinned_and_complete() -> None:
    lock = build_putty.load_lock()
    assert lock["version"] == "0.85"
    assert str(lock["url"]).startswith("https://the.earth.li/~sgtatham/putty/0.85/")
    assert lock["targets"] == ["plink", "pscp", "puttygen"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"version": ""},
        {"sha256": "A" * 64},
        {"sha256": "abc"},
        {"targets": ["plink", "pscp"]},
    ],
)
def test_lock_validation_rejects_incomplete_pins(tmp_path: Path, overrides: dict) -> None:
    with pytest.raises(build_putty.BuildError):
        build_putty.load_lock(_lock(tmp_path, **overrides))


def test_fetch_source_reuses_a_verified_cache(tmp_path: Path) -> None:
    payload = b"putty source"
    archive = tmp_path / "putty-0.85.tar.gz"
    archive.write_bytes(payload)
    lock = {
        "version": "0.85",
        "url": f"https://example.test/{archive.name}",
        "sha256": hashlib.sha256(payload).hexdigest(),
        "targets": ["plink", "pscp", "puttygen"],
    }

    assert build_putty.fetch_source(lock, tmp_path, network=True) == archive


def test_fetch_source_refuses_silent_network_fallback(tmp_path: Path) -> None:
    lock = {
        "version": "0.85",
        "url": "https://example.test/putty-0.85.tar.gz",
        "sha256": "b" * 64,
        "targets": ["plink", "pscp", "puttygen"],
    }
    with pytest.raises(build_putty.BuildError) as excinfo:
        build_putty.fetch_source(lock, tmp_path, network=False)
    assert "--no-network" in str(excinfo.value)


def test_fetch_source_rejects_a_tampered_archive(tmp_path: Path) -> None:
    archive = tmp_path / "putty-0.85.tar.gz"
    archive.write_bytes(b"tampered")
    lock = {
        "version": "0.85",
        "url": f"https://example.test/{archive.name}",
        "sha256": "c" * 64,
        "targets": ["plink", "pscp", "puttygen"],
    }
    # 缓存里的哈希不对 → 必须重新下载；这里禁网，于是失败而不是"就用它"。
    with pytest.raises(build_putty.BuildError):
        build_putty.fetch_source(lock, tmp_path, network=False)


def test_extract_finds_the_single_source_root(tmp_path: Path) -> None:
    archive = tmp_path / "putty-0.85.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name in ("putty-0.85/CMakeLists.txt", "putty-0.85/ssh/ssh.c"):
            data = b"" if name.endswith("CMakeLists.txt") else b"int main(void){return 0;}\n"
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))

    root = build_putty.extract(archive, tmp_path / "src")

    assert root.name == "putty-0.85" and (root / "CMakeLists.txt").is_file()


def test_extract_rejects_an_unrecognisable_archive(tmp_path: Path) -> None:
    archive = tmp_path / "broken.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo("top/readme.txt")
        info.size = 0
        tar.addfile(info, io.BytesIO(b""))
    with pytest.raises(build_putty.BuildError):
        build_putty.extract(archive, tmp_path / "src")


_OBJDUMP_OK = """\
plink.exe:     file format pei-x86-64
plink.exe
Characteristics 0x22
        executable
        large address aware
Magic                   020b    (PE32+)
Subsystem               000003  (Windows CUI)
DLL Name: KERNEL32.dll
DLL Name: msvcrt.dll
"""


def _objdump(tmp_path: Path, report: str) -> str:
    script = tmp_path / "objdump"
    script.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stdout.write({report!r})\n", encoding="utf-8"
    )
    script.chmod(0o755)
    return str(script)


def test_validate_accepts_a_console_pe32_plus(tmp_path: Path) -> None:
    binary = tmp_path / "plink.exe"
    binary.write_bytes(b"MZ")
    build_putty.validate(binary, _objdump(tmp_path, _OBJDUMP_OK), expected_subsystem="Windows CUI")


@pytest.mark.parametrize(
    ("report", "keyword"),
    [
        (_OBJDUMP_OK.replace("pei-x86-64", "pei-i386"), "Windows x64"),
        (_OBJDUMP_OK.replace("020b", "010b"), "PE32+"),
        (_OBJDUMP_OK.replace("Windows CUI", "Windows GUI"), "子系统"),
        (_OBJDUMP_OK + "DLL Name: libcrypto-3-x64.dll\n", "非系统 DLL"),
        (_OBJDUMP_OK.replace("DLL Name: KERNEL32.dll\n", ""), "非系统 DLL"),
    ],
)
def test_validate_rejects_artifacts_that_would_break_customers(
    tmp_path: Path, report: str, keyword: str
) -> None:
    binary = tmp_path / "plink.exe"
    binary.write_bytes(b"MZ")
    with pytest.raises(build_putty.BuildError) as excinfo:
        build_putty.validate(binary, _objdump(tmp_path, report), expected_subsystem="Windows CUI")
    assert keyword in str(excinfo.value)
