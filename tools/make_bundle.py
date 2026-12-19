#!/usr/bin/env python3
"""Build the legacy client bundle or the v2 single-file Edge ZIP.

Shell entry points use the same Edge builder and exporter as release workflows.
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

#: Client 的 Linux 开发包仍使用 tar.gz。Edge 在各平台使用 ZIP。
PLATFORMS: Final[frozenset[str]] = frozenset({"windows-x86_64", "linux-x86_64", "linux-arm64"})

_KIND_TITLE: Final[dict[str, str]] = {"client": "Client", "edge": "Edge"}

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
    if machine in {"x86_64", "amd64"}:
        if sys.platform == "win32":
            return "windows-x86_64"
        if sys.platform == "linux":
            return "linux-x86_64"
    if sys.platform == "linux" and machine in {"aarch64", "arm64"}:
        return "linux-arm64"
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


def _build(kind: str, platform: str, *, skip_build: bool) -> Path:
    env = os.environ.copy()
    env["COGLINK_BUILD_PLATFORM"] = platform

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


def _product_files() -> list[str]:
    """Client 安装包使用的静态文件。"""
    names = [
        "README-INSTALL.txt",
        "AGENT-INSTALL.md",
        "install.sh",
        "install.ps1",
        "uninstall.sh",
        "uninstall.ps1",
        "try-client.sh",
        "try-client.cmd",
    ]
    missing = [name for name in names if not (PRODUCT / name).is_file()]
    if missing:
        raise SystemExit(f"ops/product 缺文件：{', '.join(missing)}")
    return names


def _copy_static(pkg: Path, version: str) -> None:
    for name in _product_files():
        source = PRODUCT / name
        if name in ("install.sh", "install.ps1"):
            # 版本只在安装器里出现；显式 LF，避免 Windows 上被写成 CRLF 后 bash 拒跑。
            text = source.read_text(encoding="utf-8").replace("__PKG_VERSION__", version)
            (pkg / name).write_text(text, encoding="ascii", newline="\n")
        elif name.endswith(".cmd"):
            # cmd.exe 对 LF-only 的 if 块不可靠，按 CRLF 落盘（旧脚本也是这么做的）。
            text = source.read_text(encoding="utf-8")
            (pkg / name).write_text(text, encoding="ascii", newline="\r\n")
        else:
            shutil.copy2(source, pkg / name)
    for name in ("install.sh", "uninstall.sh", "try-client.sh"):
        path = pkg / name
        if path.is_file():
            path.chmod(0o755)


def _client_yaml() -> str:
    """包内 `client.yaml`：`ops/packaging/client.yaml` 原文。

    这份文件是 client 的运行期配置（安装器复制到用户目录），部署脚本生成 token 后
    直接改它；编译只负责原样带走。
    """
    return _packaging_yaml("client")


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

    _copy_static(pkg, version)

    pack = PACKS / f"coglink-{kind}-{version}-{platform}"
    for name in ("LICENSE", "THIRD-PARTY-NOTICES.md"):
        if (pack / name).is_file():
            shutil.copy2(pack / name, pkg / name)

    for name in ("mcp", "skills"):
        if (pack / name).is_dir():
            shutil.copytree(pack / name, pkg / name)
    (pkg / "client.yaml").write_text(_client_yaml(), encoding="utf-8")
    workspace = pkg / "workspace"
    workspace.mkdir(exist_ok=True)
    (workspace / "README.txt").write_text("CogLink workspace\n", encoding="ascii")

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


def _required(platform: str) -> tuple[str, ...]:
    suffix = ".exe" if platform == "windows-x86_64" else ""
    return (
        *_REQUIRED_COMMON,
        f"bin/coglink-client{suffix}",
        "client.yaml",
        "mcp/coglink.mcp.json",
        "skills/coglink/SKILL.md",
        "try-client.sh",
        "try-client.cmd",
    )


def _verify(archive: Path, folder: str, platform: str) -> tuple[int, int]:
    entries = _entries(archive, folder)
    required = _required(platform)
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


def _build_edge_bundle(args: argparse.Namespace, platform: str) -> int:
    env = dict(os.environ)
    site_keys = ("EDGE_ENROLL", "CONFIG", "CA_CRT")
    edge_env = {key: env.pop(key) for key in site_keys if key in env}
    version_command = [
        *_runner(), "-c",
        "from tools.verify_v2_packages import DEFAULT_RELEASE, load_release; "
        "print(load_release(DEFAULT_RELEASE).group_version('edge'))",
    ]
    version = subprocess.check_output(version_command, cwd=ROOT, env=env, text=True).strip()
    windows = platform == "windows-x86_64"
    if not args.skip_build:
        options = (
            ["--edge-center-from-env"] if args.edge_center_from_env
            else ["--edge-center-info", str(args.edge_center_info.resolve())]
        )
        if args.edge_center_version:
            options.extend(["--edge-center-version", args.edge_center_version])
        if windows:
            options.extend(["--putty-dir", str(args.putty_dir.resolve())])
        if platform == "linux-arm64" or args.no_gui:
            options.append("--no-gui")
        _run(
            "build", [*_runner(), "tools/build.py", "--v2", "--only", "edge", *options],
            {**env, **edge_env},
        )
    variants = [("coglink-edge", [])]
    if windows:
        variants = [
            ("coglink-edge.exe", ["--windows-variant", "gui"]),
            ("coglink-edge-console.exe", ["--windows-variant", "console"]),
        ]
    for name, variant in variants:
        _run("export", [
            *_runner(), "tools/export_edge_v2.py", "--version", version, "--platform", platform,
            "--binary", str(DIST / name), "--out", str(DIST), "--force", *variant,
        ], env)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="打 CogLink client/edge 安装包（跨平台，自带归档自校验）"
    )
    parser.add_argument("--kind", required=True, choices=sorted(_KIND_TITLE))
    parser.add_argument("--skip-build", action="store_true", help="复用 dist/ 已有二进制")
    parser.add_argument(
        "--platform",
        default="auto",
        help="auto（默认）| windows-x86_64 | linux-x86_64 | linux-arm64",
    )
    site = parser.add_mutually_exclusive_group()
    site.add_argument("--edge-center-info", type=Path)
    site.add_argument("--edge-center-from-env", action="store_true")
    parser.add_argument("--edge-center-version")
    parser.add_argument("--no-gui", action="store_true")
    parser.add_argument("--putty-dir", type=Path, default=ROOT / "build/putty/win64")
    args = parser.parse_args(argv)

    kind: str = args.kind
    platform = _resolve_platform(args.platform)
    if kind == "edge":
        if not args.skip_build and not (args.edge_center_from_env or args.edge_center_info):
            parser.error("Edge 构建需要 --edge-center-from-env 或 --edge-center-info")
        return _build_edge_bundle(args, platform)
    if platform == "linux-arm64":
        parser.error("Client 开发包暂不支持 linux-arm64")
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
    count, total = _verify(archive, folder, platform)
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
