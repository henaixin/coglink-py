#!/usr/bin/env python3
"""交叉编译 Windows x64 的 PuTTY 三件套：plink / pscp / puttygen。

Windows edge 包内置这三个可执行文件，SSH 执行默认走 `plink`（见
`specs/R28-windows-plink.md`）。版本与源码包哈希固定在 `tools/putty.lock.json`，
升级 PuTTY 只改那份文件，构建参数不散落在 CI 脚本里。

设计约束：

* **不联网则不出包**：源码包必须命中 `sha256`，校验失败直接失败，不做降级；
* **只信实测的 PE 形态**：plink/pscp 必须是 `PE32+` + `Windows CUI`，puttygen 是
  `PE32+` + `Windows GUI`（上游就是 GUI 程序，命令行转换仍然可用）；
* **只依赖系统 DLL**：导入表里出现其它 DLL 一律失败，避免在客户机上缺库；
* 产物固定为 `plink.exe` / `pscp.exe` / `puttygen.exe` / `LICENSE.txt`（PuTTY 的
  MIT 许可证），文件名与打包脚本、`verify_v2_packages.py` 的契约一致。

用法：

    python3 tools/build_putty.py                 # 下载 → 校验 → 编译 → 校验产物
    python3 tools/build_putty.py --no-network    # 只用缓存/--source-dir 里的源码包
    python3 tools/build_putty.py --source-dir ~/putty-0.85.tar.gz --force

依赖：`cmake`、`x86_64-w64-mingw32-gcc` 及其 binutils（Ubuntu：`gcc-mingw-w64-x86-64`）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[1]
LOCK: Final = ROOT / "tools" / "putty.lock.json"
DEFAULT_OUT: Final = ROOT / "build" / "putty" / "win64"
DEFAULT_CACHE: Final = ROOT / "build" / "putty" / "src"
COMPILER: Final = "x86_64-w64-mingw32-gcc"
STRIP: Final = "x86_64-w64-mingw32-strip"
OBJDUMP: Final = "x86_64-w64-mingw32-objdump"

#: 产物名 → 期望的 PE 形态。puttygen 在上游就是 GUI 程序，命令行转换照样能用。
_EXPECTED: Final = {
    "plink.exe": "Windows CUI",
    "pscp.exe": "Windows CUI",
    "puttygen.exe": "Windows GUI",
}
#: PuTTY 允许导入的系统 DLL（大小写不敏感）。
_SYSTEM_DLLS: Final = {
    "advapi32.dll",
    "comdlg32.dll",
    "gdi32.dll",
    "kernel32.dll",
    "msvcrt.dll",
    "shell32.dll",
    "user32.dll",
}


class BuildError(RuntimeError):
    """构建前置条件或产物校验失败；消息直接面向操作者。"""


def load_lock(path: Path = LOCK) -> dict[str, object]:
    data = json.loads(path.read_text(encoding="utf-8"))
    for key in ("version", "url", "sha256"):
        if not isinstance(data.get(key), str) or not data[key]:
            raise BuildError(f"{path} 缺少字段 {key}")
    if not re.fullmatch(r"[0-9a-f]{64}", str(data["sha256"])):
        raise BuildError(f"{path} 的 sha256 不是小写十六进制 64 位")
    targets = data.get("targets")
    if targets != ["plink", "pscp", "puttygen"]:
        raise BuildError(f"{path} 的 targets 必须是 plink/pscp/puttygen 三件套")
    return data


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fetch_source(lock: dict[str, object], cache: Path, *, network: bool) -> Path:
    """返回已校验的源码包路径；缓存命中时不再下载。"""
    url = str(lock["url"])
    expected = str(lock["sha256"])
    archive = cache / url.rsplit("/", 1)[-1]
    if archive.is_file() and sha256_of(archive) == expected:
        print(f"[putty] 复用已缓存的源码包 {archive}", flush=True)
        return archive
    if not network:
        raise BuildError(
            f"缺少源码包且指定了 --no-network：{archive}；"
            f"请先下载 {url} 并放到该路径，或用 --source-dir 指定"
        )
    cache.mkdir(parents=True, exist_ok=True)
    print(f"[putty] 下载 {url}", flush=True)
    part = archive.with_suffix(archive.suffix + ".part")
    # 加大 socket 超时并分块写盘：PuTTY 源码包在慢链路上要几分钟。
    with urllib.request.urlopen(url, timeout=120) as response, part.open("wb") as out:
        shutil.copyfileobj(response, out, length=1024 * 1024)
    actual = sha256_of(part)
    if actual != expected:
        part.unlink(missing_ok=True)
        raise BuildError(f"源码包 sha256 不匹配：期望 {expected}，实际 {actual}")
    part.replace(archive)
    return archive


def _require(tool: str, hint: str) -> str:
    found = shutil.which(tool)
    if not found:
        raise BuildError(f"找不到 {tool}；{hint}")
    return found


def extract(archive: Path, into: Path) -> Path:
    into.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive) as tar:
        tar.extractall(into, filter="data")
    roots = [
        path for path in into.iterdir() if path.is_dir() and (path / "CMakeLists.txt").is_file()
    ]
    if len(roots) != 1:
        raise BuildError(f"源码包结构不可识别（{into} 下有 {len(roots)} 个候选根目录）")
    return roots[0]


def disable_global_seed_write(source: Path) -> None:
    """Keep unattended PuTTY from persisting PUTTY.RND in the Windows profile.

    PuTTY still collects entropy from the Windows cryptographic RNG at startup.
    """
    storage = source / "windows" / "storage.c"
    text = storage.read_text(encoding="utf-8")
    anchor = "static HANDLE access_random_seed(int action)\n{\n"
    if text.count(anchor) != 1:
        raise BuildError("PuTTY 随机种子存储入口已变更，请核对便携写入约束")
    guard = "    if (action == OPEN_W)\n        return INVALID_HANDLE_VALUE;\n"
    storage.write_text(text.replace(anchor, anchor + guard), encoding="utf-8")


def validate(binary: Path, objdump: str, *, expected_subsystem: str) -> None:
    report = subprocess.run(
        [objdump, "-p", str(binary)], check=True, capture_output=True, text=True
    ).stdout
    if not re.search(r"file format\s+pei-x86-64\b", report):
        raise BuildError(f"{binary.name} 不是 Windows x64 目标文件")
    if not re.search(r"^Magic\s+020b\s+\(PE32\+\)", report, re.MULTILINE):
        raise BuildError(f"{binary.name} 不是 PE32+")
    subsystem = re.search(r"^Subsystem\s+0*(\d+)\s+\((.+?)\)", report, re.MULTILINE)
    if subsystem is None or subsystem.group(2) != expected_subsystem:
        actual = subsystem.group(2) if subsystem else "未知"
        raise BuildError(f"{binary.name} 的子系统应为 {expected_subsystem}，实际 {actual}")
    imports = {name.lower() for name in re.findall(r"DLL Name:\s*(\S+)", report)}
    unexpected = sorted(imports - _SYSTEM_DLLS)
    if "kernel32.dll" not in imports or unexpected:
        raise BuildError(
            f"{binary.name} 导入了非系统 DLL：{', '.join(unexpected) or 'kernel32 缺失'}"
        )


def build(
    source: Path,
    out: Path,
    *,
    jobs: int,
    log_dir: Path,
) -> dict[str, str]:
    cmake = _require("cmake", "请安装 cmake")
    compiler = _require(COMPILER, "Ubuntu：apt install gcc-mingw-w64-x86-64")
    del compiler  # 只用于确认存在；具体路径由 toolchain 文件指定
    _require(STRIP, "Ubuntu：apt install binutils-mingw-w64-x86-64")
    objdump = _require(OBJDUMP, "Ubuntu：apt install binutils-mingw-w64-x86-64")
    toolchain = source / "cmake" / "toolchain-mingw.cmake"
    if not toolchain.is_file():
        raise BuildError(f"源码包缺少交叉编译工具链文件：{toolchain}")

    out.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="coglink-putty-", dir=out.parent) as directory:
        work = Path(directory)
        cmake_log = log_dir / "cmake.log"
        build_log = log_dir / "build.log"
        print(f"[putty] 配置 {source.name}（日志 {cmake_log}）", flush=True)
        with cmake_log.open("w", encoding="utf-8") as log:
            subprocess.run(
                [
                    cmake,
                    "-S",
                    str(source),
                    "-B",
                    str(work / "build"),
                    f"-DCMAKE_TOOLCHAIN_FILE={toolchain}",
                    "-DCMAKE_BUILD_TYPE=Release",
                ],
                check=True,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        print(f"[putty] 编译 plink/pscp/puttygen（日志 {build_log}）", flush=True)
        with build_log.open("w", encoding="utf-8") as log:
            subprocess.run(
                [
                    cmake,
                    "--build",
                    str(work / "build"),
                    "--target",
                    "plink",
                    "pscp",
                    "puttygen",
                    "-j",
                    str(jobs),
                ],
                check=True,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        checksums: dict[str, str] = {}
        for name, subsystem in _EXPECTED.items():
            built = work / "build" / name
            if not built.is_file():
                raise BuildError(f"编译完成但缺少产物：{built}")
            subprocess.run([STRIP, "--strip-all", str(built)], check=True)
            validate(built, objdump, expected_subsystem=subsystem)
            target = out / name
            built.replace(target)
            target.chmod(0o755)
            checksums[name] = sha256_of(target)
        licence = source / "LICENCE"
        if not licence.is_file():
            raise BuildError(f"源码包缺少 LICENCE：{licence}")
        shutil.copyfile(licence, out / "LICENSE.txt")
        checksums["LICENSE.txt"] = sha256_of(out / "LICENSE.txt")
    return checksums


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--source-dir", type=Path, help="本地源码包 tar.gz，代替下载")
    parser.add_argument("--no-network", action="store_true", help="禁止下载，只用缓存")
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 4)
    parser.add_argument("--force", action="store_true", help="即使产物已存在也重新编译")
    args = parser.parse_args(argv)

    try:
        lock = load_lock()
        version = str(lock["version"])
        out = args.out
        if not args.force and all((out / name).is_file() for name in _EXPECTED) and (
            out / "LICENSE.txt"
        ).is_file():
            print(f"[putty] 产物已存在，跳过（--force 可重建）：{out}", flush=True)
            checksums = {name: sha256_of(out / name) for name in (*_EXPECTED, "LICENSE.txt")}
        else:
            if args.source_dir is not None:
                archive = args.source_dir.expanduser()
                if sha256_of(archive) != lock["sha256"]:
                    raise BuildError(f"--source-dir 的 sha256 与 lock 不一致：{archive}")
            else:
                archive = fetch_source(lock, args.cache, network=not args.no_network)
            with tempfile.TemporaryDirectory(prefix="coglink-putty-src-") as raw:
                source = extract(archive, Path(raw))
                disable_global_seed_write(source)
                print(f"[putty] PuTTY {version} 源码：{source}", flush=True)
                checksums = build(
                    source,
                    out,
                    jobs=max(args.jobs, 1),
                    log_dir=ROOT / "build" / "putty" / "logs",
                )
    except (BuildError, OSError, subprocess.CalledProcessError, tarfile.TarError) as exc:
        print(f"putty: {exc}", file=sys.stderr)
        return 1
    for name, digest in checksums.items():
        print(f"{digest}  {out / name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
