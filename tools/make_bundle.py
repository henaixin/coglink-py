#!/usr/bin/env python3
"""把 client / edge 打成可直接发给现场的安装包（跨平台，纯标准库）。

职责只有四步：

1. 调 `tools/build.py --only <kind>` 产出 onefile 二进制（`--skip-build` 时改用
   `tools/assemble.py` 复用 `dist/` 里已有的二进制，并刷新 `packs/`）；
2. 从 `ops/product/` 复制静态文件（安装器、卸载器、自检脚本、README、Agent 协议）；
3. 生成 `client.yaml` / `edge.yaml`，并复制 `packs/<pkg>/` 里的 `mcp/`、`skills/`；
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

#: 现场 center 地址：wss 与 enroll 都指向它（与旧脚本一致）。
CENTER: Final = "https://8.160.112.188:10083"

#: 两种平台的归档规则。Windows 用 zip（双击即解压），Linux 用 tar.gz（保留权限位）。
PLATFORMS: Final[frozenset[str]] = frozenset({"windows-x86_64", "linux-x86_64"})

_KIND_TITLE: Final[dict[str, str]] = {"client": "Client", "edge": "Edge"}

_TOKEN_FILE: Final[dict[str, str]] = {
    "client": "client-token.txt",
    "edge": "enroll-token.txt",
}
_TOKEN_ENV: Final[dict[str, str]] = {
    "client": "COGLINK_CLIENT_TOKEN",
    "edge": "COGLINK_EDGE_TOKEN",
}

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
    """从 `release.yaml` 取版本号。

    只认顶层 `version:` 一行，不引 yaml：入口脚本可能在只有系统 python3 的
    机器上跑（uv 负责真正的构建环境），这里保持零第三方依赖。
    """
    text = (ROOT / "release.yaml").read_text(encoding="utf-8")
    match = _VERSION_RE.search(text)
    if match is None:
        raise SystemExit("release.yaml 顶层缺少 version")
    return match.group(1)


def _resolve_platform(value: str) -> str:
    if value != "auto":
        if value not in PLATFORMS:
            allowed = " / ".join(sorted(PLATFORMS))
            raise SystemExit(f"不支持的平台：{value}（可选：auto / {allowed}）")
        return value
    machine = host.machine().lower()
    if machine not in {"x86_64", "amd64"}:
        raise SystemExit(f"auto 只支持 x86_64，当前机器是 {machine}；请显式给 --platform")
    if sys.platform == "win32":
        return "windows-x86_64"
    return "linux-x86_64"


def _runner() -> list[str]:
    """构建命令前缀：有 uv 就用 uv 管的环境，否则退回当前解释器。"""
    uv = shutil.which("uv")
    if uv is not None:
        return [uv, "run", "python"]
    return [sys.executable]


def _read_token(kind: str) -> str:
    path = ROOT / _TOKEN_FILE[kind]
    if path.is_file():
        value = path.read_text(encoding="utf-8", errors="replace").strip()
        if value:
            return value
    value = os.environ.get(_TOKEN_ENV[kind], "").strip()
    if value:
        return value
    raise SystemExit(
        f"缺少 {_TOKEN_FILE[kind]}（或环境变量 {_TOKEN_ENV[kind]}）："
        "编译包里应自带该文件，不要手写新 token"
    )


def _run(label: str, command: list[str], env: dict[str, str]) -> None:
    print(f"[bundle] {label}: {' '.join(command)}", flush=True)
    result = subprocess.run(command, cwd=ROOT, env=env)
    if result.returncode != 0:
        raise SystemExit(f"{label} 失败（exit {result.returncode}）")


def _build(kind: str, platform: str, *, skip_build: bool, token: str) -> Path:
    env = os.environ.copy()
    env["COGLINK_BUILD_PLATFORM"] = platform
    if kind == "edge":
        env["COGLINK_EDGE_TOKEN"] = token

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


def _copy_static(kind: str, pkg: Path, version: str) -> None:
    for name in _product_files(kind):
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
    for name in ("install.sh", "uninstall.sh", "try-client.sh", "start-edge.sh"):
        path = pkg / name
        if path.is_file():
            path.chmod(0o755)


def _client_yaml(token: str) -> str:
    return (
        "version: 1\n"
        "client:\n"
        '  id: "01M7FNRZTPEQSX9QJXA3NSZW41"\n'
        '  name: "office-pc"\n'
        "center:\n"
        '  ws_url: "wss://8.160.112.188:10083/ws/v1/client"\n'
        f'  api_url: "{CENTER}/api/v1"\n'
        "  tls_verify: false\n"
        "  connect_timeout_ms: 5000\n"
        "  reconnect_min_ms: 1000\n"
        "  reconnect_max_ms: 30000\n"
        "credentials:\n"
        f'  token: "{token}"\n'
        '  token_store: "inline"\n'
        "knowledge:\n"
        '  node_id: "01M7FNRZTPEQSX9QJXA3NSZW41"\n'
        '  workspace: "workspace"\n'
        '  state_dir: "state"\n'
        '  ignore_file: ".coglinkignore"\n'
        "  version_check_timeout_ms: 5000\n"
        "  download_timeout_ms: 60000\n"
        "  max_bundle_mb: 200\n"
        "  max_file_mb: 5\n"
        "logging:\n"
        '  level: "info"\n'
        '  file: "logs/client.log"\n'
    )


def _edge_yaml(platform: str) -> str:
    name = "edge-windows" if platform == "windows-x86_64" else "edge-linux"
    return (
        "version: 1\n"
        "agent:\n"
        f'  name: "{name}"\n'
        '  state_dir: "./state"\n'
        "center:\n"
        '  ws_url: "wss://8.160.112.188:10083/ws/v1/edge"\n'
        f'  enroll_url: "{CENTER}"\n'
        "  tls_verify: false\n"
        "logging:\n"
        '  level: "info"\n'
        '  dir: "./logs"\n'
    )


def _populate(kind: str, platform: str, version: str, token: str, binary: Path) -> Path:
    """在 `dist/pkg-<kind>-<plat>/` 下铺好包目录，返回包根。"""
    stage = DIST / f"pkg-{kind}-{platform}"
    if stage.exists():
        shutil.rmtree(stage)

    folder = f"CogLink-{_KIND_TITLE[kind]}-{version}-{platform}"
    pkg = stage / folder
    (pkg / "bin").mkdir(parents=True)

    shutil.copy2(binary, pkg / "bin" / binary.name)
    (pkg / "bin" / binary.name).chmod(0o755)

    _copy_static(kind, pkg, version)

    pack = PACKS / f"coglink-{kind}-{version}-{platform}"
    for name in ("LICENSE", "THIRD-PARTY-NOTICES.md"):
        if (pack / name).is_file():
            shutil.copy2(pack / name, pkg / name)

    if kind == "client":
        for name in ("mcp", "skills"):
            if (pack / name).is_dir():
                shutil.copytree(pack / name, pkg / name)
        (pkg / "client.yaml").write_text(_client_yaml(token), encoding="ascii")
        workspace = pkg / "workspace"
        workspace.mkdir(exist_ok=True)
        (workspace / "README.txt").write_text("CogLink workspace\n", encoding="ascii")
    else:
        (pkg / "edge.yaml").write_text(_edge_yaml(platform), encoding="ascii")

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
    if kind == "client":
        return (
            *_REQUIRED_COMMON,
            f"bin/coglink-client{suffix}",
            "client.yaml",
            "mcp/coglink.mcp.json",
            "skills/coglink/SKILL.md",
            "try-client.sh",
            "try-client.cmd",
        )
    return (
        *_REQUIRED_COMMON,
        f"bin/coglink-edge{suffix}",
        "edge.yaml",
        "start-edge.sh",
        "start-edge.cmd",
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
        help="auto（默认）| windows-x86_64 | linux-x86_64",
    )
    args = parser.parse_args(argv)

    kind: str = args.kind
    platform = _resolve_platform(args.platform)
    version = _version()
    token = _read_token(kind)

    binary = _build(kind, platform, skip_build=args.skip_build, token=token)
    pkg = _populate(kind, platform, version, token, binary)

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
