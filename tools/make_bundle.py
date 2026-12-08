#!/usr/bin/env python3
"""把 client / edge 打成可直接发给现场的安装包（跨平台，纯标准库）。

职责只有四步：

1. 调 `tools/build.py --only <kind>` 产出 onefile 二进制（`--skip-build` 时改用
   `tools/assemble.py` 复用 `dist/` 里已有的二进制，并刷新 `packs/`）；
2. 从 `ops/product/` 复制静态文件（安装器、卸载器、自检脚本、README、Agent 协议）；
3. 复制 `ops/packaging/client.yaml` / `edge.yaml` 进包（**逐字**，不生成、不校验、
   不注入任何 token 或地址）；并复制 `packs/<pkg>/` 里的 `mcp/`、`skills/`；
4. 打 zip（Windows）或 tar.gz（Linux），**随即打开归档逐项自校验**。

旧 PowerShell / bash 脚本里用 heredoc 拼装的全部内容都在 `ops/product/` 下，
脚本本身只负责找到 Python。设计目标是让「说 DONE 但文件不存在」不可能发生：
归档写完后重新读一遍，关键条目缺一个就非零退出。

用法：

    python3 tools/make_bundle.py --kind client --platform linux-x86_64
    python3 tools/make_bundle.py --kind edge --skip-build
    python3 tools/make_bundle.py --kind client --platform auto
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import os
import platform as host
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[1]
PRODUCT: Final = ROOT / "ops" / "product"
DIST: Final = ROOT / "dist"
PACKS: Final = ROOT / "packs"
PACKAGING: Final = ROOT / "ops" / "packaging"

#: Windows 用 zip，Linux 和 macOS 用 tar.gz 保留权限位。
PLATFORMS: Final[frozenset[str]] = frozenset({"windows-x86_64", "linux-x86_64", "macos-arm64"})

_KIND_TITLE: Final[dict[str, str]] = {"client": "Client", "edge": "Edge"}

#: 不同 kind 额外带的静态文件；公共部分（安装器/README/协议）两者都有。
_KIND_FILES: Final[dict[str, tuple[str, ...]]] = {
    "client": ("try-client.sh", "try-client.cmd"),
    "edge": ("start-edge.sh", "start-edge.cmd"),
}

#: 归档自校验清单（相对包根）。少一个就说明打包逻辑漏了东西。
_REQUIRED_COMMON: Final[tuple[str, ...]] = (
    "README-INSTALL.txt",
    "AGENT-INSTALL.md",
    "install.sh",
    "install.ps1",
    "uninstall.sh",
    "uninstall.ps1",
)

_VERSION_RE: Final = re.compile(r'^version:\s*["\']?([^"\'\s#]+)', re.MULTILINE)


def _version() -> str:
    """从 `release-v1.yaml` 取版本号。

    只认顶层 `version:` 一行，不引 yaml：入口脚本可能在只有系统 python3 的
    机器上跑（uv 负责真正的构建环境），这里保持零第三方依赖。
    """
    text = (ROOT / "release-v1.yaml").read_text(encoding="utf-8")
    match = _VERSION_RE.search(text)
    if match is None:
        raise SystemExit("release-v1.yaml 顶层缺少 version")
    return match.group(1)


def _resolve_platform(value: str) -> str:
    if value != "auto":
        if value not in PLATFORMS:
            allowed = " / ".join(sorted(PLATFORMS))
            raise SystemExit(f"不支持的平台：{value}（可选：auto / {allowed}）")
        return value
    machine = host.machine().lower()
    if sys.platform == "darwin" and machine in {"arm64", "aarch64"}:
        return "macos-arm64"
    if machine in {"x86_64", "amd64"}:
        if sys.platform == "win32":
            return "windows-x86_64"
        if sys.platform == "linux":
            return "linux-x86_64"
    raise SystemExit(f"auto 不支持当前平台：{sys.platform}/{machine}；请显式给 --platform")


def _runner() -> list[str]:
    """构建命令前缀：有 uv 就用 uv 管的环境，否则退回当前解释器。"""
    uv = shutil.which("uv")
    if uv is not None:
        return [uv, "run", "python"]
    return [sys.executable]


def _packaging_yaml(kind: str) -> str:
    """读 `ops/packaging/<kind>.yaml`：包内副本的**唯一来源**。

    编译不生成、不改写、不校验 token；yaml 里写什么，包与二进制里就是什么。
    """
    path = PACKAGING / f"{kind}.yaml"
    if not path.is_file():
        raise SystemExit(f"缺少打包配置：{path}（编译包应自带它，不要手写）")
    return path.read_text(encoding="utf-8")


def _run(label: str, command: list[str], env: dict[str, str]) -> None:
    print(f"[bundle] {label}: {' '.join(command)}", flush=True)
    result = subprocess.run(command, cwd=ROOT, env=env)
    if result.returncode != 0:
        raise SystemExit(f"{label} 失败（exit {result.returncode}）")


def _ssh_payload(kind: str, platform: str) -> dict[str, Path]:
    if kind != "edge" or platform != "windows-x86_64" or (ROOT / "openssh-skipped.txt").is_file():
        return {}
    openssh = ROOT / "build" / "openssh" / "win64"
    askpass = ROOT / "build" / "askpass" / "win64" / "coglink-askpass.exe"
    if not (openssh.is_dir() and askpass.is_file()):
        return {}
    names = ("ssh.exe", "libcrypto.dll", "LICENSE.txt", "NOTICE.txt")
    return {**{name: openssh / name for name in names}, askpass.name: askpass}


def _build(kind: str, platform: str, *, skip_build: bool) -> Path:
    env = os.environ.copy()
    env["COGLINK_BUILD_PLATFORM"] = platform
    env["COGLINK_BUNDLED_SSH_DIR"] = "bin/ssh" if _ssh_payload(kind, platform) else ""
    if platform == "macos-arm64":
        if not skip_build and (sys.platform != "darwin" or host.machine().lower() != "arm64"):
            raise SystemExit("macos-arm64 必须在 Apple Silicon macOS 上原生构建")
        env["COGLINK_TARGET_PLATFORM"] = platform

    if skip_build:
        # 复用已有二进制时只重装 packs/；`build.py --assemble-only` 在 Windows 上
        # 找的是不带 .exe 的产物名，因此这里直接走 assemble.py。
        _run("assemble", [*_runner(), "tools/assemble.py", "--only", kind], env)
    else:
        _run("build", [*_runner(), "tools/build.py", "--only", kind], env)

    suffix = ".exe" if platform == "windows-x86_64" else ""
    binary = DIST / f"coglink-{kind}{suffix}"
    if not binary.is_file():
        raise SystemExit(f"构建后找不到二进制：{binary}（先跑一次完整构建）")
    return binary


def _product_files(kind: str) -> list[str]:
    """公共静态文件 + 该 kind 的专属启动/自检脚本。"""
    names = [
        "README-INSTALL.txt",
        "AGENT-INSTALL.md",
        "install.sh",
        "install.ps1",
        "uninstall.sh",
        "uninstall.ps1",
        *_KIND_FILES[kind],
    ]
    missing = [name for name in names if not (PRODUCT / name).is_file()]
    if missing:
        raise SystemExit(f"ops/product 缺文件：{', '.join(missing)}")
    return names


def _copy_static(kind: str, pkg: Path, version: str, platform: str) -> None:
    for name in _product_files(kind):
        if platform == "macos-arm64" and name not in {
            "README-INSTALL.txt", "AGENT-INSTALL.md", _KIND_FILES[kind][0],
        }:
            continue
        source = PRODUCT / name
        if platform == "macos-arm64" and name == "start-edge.sh":
            (pkg / name).write_text(
                '#!/bin/sh\ncd "$(dirname "$0")" || exit 1\n'
                'exec ./bin/coglink-edge run "$@"\n',
                encoding="ascii",
            )
        elif name in ("install.sh", "install.ps1"):
            # 版本只在安装器里出现；显式 LF，避免 Windows 上被写成 CRLF 后 bash 拒跑。
            text = source.read_text(encoding="utf-8").replace("__PKG_VERSION__", version)
            (pkg / name).write_text(text, encoding="ascii", newline="\n")
        elif name.endswith(".cmd"):
            # cmd.exe 对 LF-only 的 if 块不可靠，按 CRLF 落盘（旧脚本也是这么做的）。
            text = source.read_text(encoding="utf-8")
            (pkg / name).write_text(text, encoding="ascii", newline="\r\n")
        else:
            shutil.copy2(source, pkg / name)
    for name in ("install.sh", "uninstall.sh", "try-client.sh", "start-edge.sh"):
        path = pkg / name
        if path.is_file():
            path.chmod(0o755)
    if platform == "macos-arm64":
        shutil.copy2(ROOT / "ops" / "macos" / "README-MACOS.txt", pkg)


def _client_yaml() -> str:
    """包内 `client.yaml`：`ops/packaging/client.yaml` 原文。

    这份文件是 client 的运行期配置（安装器复制到用户目录），部署脚本生成 token 后
    直接改它；编译只负责原样带走。
    """
    return _packaging_yaml("client")


def _edge_yaml() -> str:
    """包内 `edge.yaml`：`ops/packaging/edge.yaml` 原文，**仅 token 行脱敏**。

    真正的配置在编译期用 `--add-data` 内嵌进 onefile，二进制里是 yaml 原文；包内这份
    只给人看。token 在文本面出现等于把登记令牌随包扩散，所以这一行写成空串 +
    注释，其余逐字保留。
    """
    text = _packaging_yaml("edge")
    return re.sub(
        r'(?m)^([ \t]*)edge_token:[^\n]*$',
        r'\1edge_token: ""   # 已内嵌进二进制，此处脱敏；改配置需重新编译',
        text,
        count=1,
    )


def _populate(kind: str, platform: str, version: str, binary: Path) -> Path:
    """在 `dist/pkg-<kind>-<plat>/` 下铺好包目录，返回包根。"""
    stage = DIST / f"pkg-{kind}-{platform}"
    if stage.exists():
        shutil.rmtree(stage)

    folder = f"CogLink-{_KIND_TITLE[kind]}-{version}-{platform}"
    pkg = stage / folder
    (pkg / "bin").mkdir(parents=True)

    shutil.copy2(binary, pkg / "bin" / binary.name)
    (pkg / "bin" / binary.name).chmod(0o755)

    _copy_static(kind, pkg, version, platform)

    pack = PACKS / f"coglink-{kind}-{version}-{platform}"
    for name in ("LICENSE", "THIRD-PARTY-NOTICES.md"):
        if (pack / name).is_file():
            shutil.copy2(pack / name, pkg / name)

    if kind == "client":
        for name in ("mcp", "skills"):
            if (pack / name).is_dir():
                shutil.copytree(pack / name, pkg / name)
        (pkg / "client.yaml").write_text(_client_yaml(), encoding="utf-8")
        workspace = pkg / "workspace"
        workspace.mkdir(exist_ok=True)
        (workspace / "README.txt").write_text("CogLink workspace\n", encoding="ascii")
    else:
        (pkg / "edge.yaml").write_text(_edge_yaml(), encoding="utf-8")
        if platform == "windows-x86_64":
            payload = _ssh_payload(kind, platform)
            if payload:
                ssh_dir = pkg / "bin" / "ssh"
                ssh_dir.mkdir()
                for name, source in payload.items():
                    if not source.is_file():
                        raise SystemExit(f"Windows edge SSH payload 缺少文件：{source}")
                    shutil.copy2(source, ssh_dir / name)
            else:
                print(
                    "[bundle] warning: v1 Windows edge 开发包未内置 OpenSSH/askpass",
                    file=sys.stderr,
                )

    return pkg


def _write_zip(pkg: Path, archive: Path) -> None:
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
        for path in sorted(pkg.rglob("*")):
            if path.is_file():
                bundle.write(path, path.relative_to(pkg.parent).as_posix())


def _write_tar(pkg: Path, archive: Path) -> None:
    with (
        archive.open("wb") as raw,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as bundle,
    ):
        for path in sorted(pkg.rglob("*")):
            if path.is_file():
                bundle.add(path, arcname=path.relative_to(pkg.parent).as_posix())


def _entries(archive: Path, folder: str) -> dict[str, int]:
    """返回归档内「相对包根」的 路径 -> 字节数。"""
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as bundle:
            return {
                info.filename[len(folder) + 1 :]: info.file_size
                for info in bundle.infolist()
                if info.filename.startswith(folder + "/") and not info.is_dir()
            }
    with tarfile.open(archive, "r:gz") as bundle:
        return {
            member.name[len(folder) + 1 :]: member.size
            for member in bundle.getmembers()
            if member.name.startswith(folder + "/") and member.isfile()
        }


def _required(kind: str, platform: str) -> tuple[str, ...]:
    suffix = ".exe" if platform == "windows-x86_64" else ""
    common = _REQUIRED_COMMON
    windows_script = (_KIND_FILES[kind][1],)
    if platform == "macos-arm64":
        common = ("README-INSTALL.txt", "AGENT-INSTALL.md", "README-MACOS.txt")
        windows_script = ()
    if kind == "client":
        return (
            *common,
            f"bin/coglink-client{suffix}",
            "client.yaml",
            "mcp/coglink.mcp.json",
            "skills/coglink/SKILL.md",
            "try-client.sh",
            *windows_script,
        )
    return (
        *common,
        f"bin/coglink-edge{suffix}",
        "edge.yaml",
        "start-edge.sh",
        *windows_script,
        *(f"bin/ssh/{name}" for name in _ssh_payload(kind, platform)),
    )


def _verify(archive: Path, folder: str, kind: str, platform: str) -> tuple[int, int]:
    entries = _entries(archive, folder)
    required = _required(kind, platform)
    missing = [name for name in required if name not in entries]
    empty = [name for name in required if name in entries and entries[name] == 0]
    if missing:
        raise SystemExit(f"归档自校验失败，缺少：{', '.join(missing)}\n实际归档：{archive}")
    if empty:
        raise SystemExit(f"归档自校验失败，空文件：{', '.join(empty)}\n实际归档：{archive}")
    return len(entries), sum(entries.values())


def _md5(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _clean_pipeline_outputs(kind: str, keep: Path | None = None) -> None:
    """删掉 build.py 流水线自己生成的中间 zip 与索引。

    那份 zip 描述的是未注入 token 的中间产物，与本次交付包的文件名/哈希都不同，
    留着只会让现场拿错文件。
    """
    for name in ("coglink-index.json", "index.md5"):
        (DIST / name).unlink(missing_ok=True)
    # Windows globbing is case-insensitive, so `glob("coglink-client-*")` also
    # matches "CogLink-Client-*.zip" and would delete the artefact we just built.
    # Do the matching with a case-SENSITIVE Python string test instead of glob.
    keep_name = keep.name if keep is not None else None
    for stale in DIST.iterdir():
        if not stale.is_file():
            continue
        if keep_name is not None and stale.name == keep_name:
            continue
        if stale.name.startswith(f"coglink-{kind}-"):
            stale.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="打 CogLink client/edge 安装包（跨平台，自带归档自校验）"
    )
    parser.add_argument("--kind", required=True, choices=sorted(_KIND_TITLE))
    parser.add_argument("--skip-build", action="store_true", help="复用 dist/ 已有二进制")
    parser.add_argument(
        "--platform",
        default="auto",
        help="auto（默认）| windows-x86_64 | linux-x86_64 | macos-arm64",
    )
    args = parser.parse_args(argv)

    kind: str = args.kind
    platform = _resolve_platform(args.platform)
    version = _version()

    binary = _build(kind, platform, skip_build=args.skip_build)
    pkg = _populate(kind, platform, version, binary)

    folder = pkg.name
    extension = ".zip" if platform == "windows-x86_64" else ".tar.gz"
    archive = DIST / f"{folder}{extension}"
    archive.unlink(missing_ok=True)
    if extension == ".zip":
        _write_zip(pkg, archive)
    else:
        _write_tar(pkg, archive)

    if not archive.is_file():
        listing = ", ".join(sorted(p.name for p in DIST.iterdir())) or "(empty)"
        raise SystemExit(f"归档未生成：{archive}\ndist 现有：{listing}")
    count, total = _verify(archive, folder, kind, platform)
    _clean_pipeline_outputs(kind)
    shutil.rmtree(pkg.parent, ignore_errors=True)

    print("")
    print(f"[bundle] OK  {archive}")
    print(
        f"          {archive.stat().st_size / 1024 / 1024:.1f} MB  "
        f"{count} entries  {total / 1024 / 1024:.1f} MB unpacked  md5={_md5(archive)}"
    )
    print(f"          {folder}/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
