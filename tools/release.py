#!/usr/bin/env python3
"""产出 CogLink 的四件交付包（CI/CD 唯一出口）。

四包：
  CogLink-Center-<v>.zip          center 部署包（自包含 Docker 镜像）
  CogLink-Center-Skill-<v>.zip    center 管理 Skill
  CogLink-Client-Build-<v>.zip    client 编译包（Windows/Linux 脚本 + 内置 token）
  CogLink-Edge-Build-<v>.zip      edge 编译包（同上）

用法：
  python3 tools/release.py                     # 全做（center 需本机 docker 或已给 tar）
  python3 tools/release.py --skip center       # 跳过 center
  python3 tools/release.py --center-tar X.tar  # 用现成镜像 tar
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION = "1.0.0"
OUT = ROOT / "dist" / VERSION
CENTER_URL = "https://8.160.112.188:10083"

#: 编译包里带的凭据（编译包不外发，所以直接内置）
CLIENT_TOKEN = "QlfHimIUYvXeSvklVjwIB3nhzZ4NzQTibyHIuPwvkj0"
ENROLL_TOKEN = "a9XV2ppbZmqSkK2QLJm36gJ7xRTV3CtNcFvOkwmOLu0"
NODE_ID = "01M7FNRZTPEQSX9QJXA3NSZW41"

SOURCE_DIRS = (
    "src",
    "migrations",
    "tools",
    # 编译包只需要「构建 + 装配 + 静态产品文件」这三块 ops；入口脚本从
    # ops/linux、ops/windows 单独复制到包根，旧的整棵 ops 清单不再需要。
    "ops/product",
    "ops/packaging",
    "ops/examples",
)
SOURCE_FILES = ("pyproject.toml", "uv.lock", "release.yaml", "LICENSE", "README.md")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def zip_dir(root: Path, out: Path, arc_root: str) -> Path:
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                zf.write(path, Path(arc_root) / path.relative_to(root))
    return out


def write_manifest(package: Path, component: str, files: list[str]) -> None:
    payload = {
        "product": "CogLink",
        "component": component,
        "version": VERSION,
        "platforms": ["linux-x86_64"] if component == "center" else ["any"],
        "reproducible": False,
        "center_url": CENTER_URL,
        "files": files,
    }
    (package / "manifest.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def sha256sums(package: Path) -> None:
    lines = []
    for path in sorted(package.rglob("*")):
        if path.is_file() and path.name != "SHA256SUMS":
            lines.append(f"{sha256(path)}  {path.relative_to(package).as_posix()}")
    (package / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- center


def _docker_available() -> bool:
    return shutil.which("docker") is not None


def build_center(center_tar: Path | None, *, rebuild: bool = True) -> Path:
    stage = OUT / "_stage" / f"CogLink-Center-{VERSION}"
    if stage.exists():
        shutil.rmtree(stage)
    (stage / "images").mkdir(parents=True)

    tar_path = stage / "images" / f"coglink-center-{VERSION}.tar"
    if center_tar and center_tar.is_file():
        shutil.copy2(center_tar, tar_path)
    else:
        subprocess.run(
            ["docker", "save", "-o", str(tar_path), f"coglink-center:{VERSION}"], check=True
        )

    for name in ("install.sh", "uninstall.sh"):
        shutil.copy2(ROOT / "ops" / "release" / "center" / name, stage / name)
    shutil.copy2(ROOT / "ops" / "release" / "center" / "compose.yaml", stage / "compose.yaml")
    shutil.copy2(
        ROOT / "ops" / "release" / "center" / "center.yaml.example", stage / "center.yaml.example"
    )
    shutil.copy2(ROOT / "ops" / "release" / "center" / "RELEASE.md", stage / "RELEASE.md")
    for name in ("install.sh", "uninstall.sh"):
        (stage / name).chmod(0o755)

    write_manifest(
        stage,
        "center",
        [
            f"images/coglink-center-{VERSION}.tar",
            "install.sh",
            "uninstall.sh",
            "compose.yaml",
            "center.yaml.example",
            "RELEASE.md",
        ],
    )
    sha256sums(stage)
    return zip_dir(stage, OUT / f"CogLink-Center-{VERSION}.zip", stage.name)


# ---------------------------------------------------------------- center skill


def build_center_skill() -> Path:
    src = ROOT / "ops" / "packaging" / "center-skill"
    return zip_dir(src, OUT / f"CogLink-Center-Skill-{VERSION}.zip", "coglink-center-admin")


# ---------------------------------------------------------------- build kits


def _copy_sources(stage: Path) -> list[str]:
    names: list[str] = []
    for name in SOURCE_FILES:
        path = ROOT / name
        if path.is_file():
            shutil.copy2(path, stage / name)
            names.append(name)
    for name in SOURCE_DIRS:
        src = ROOT / name
        if not src.is_dir():
            continue
        for path in src.rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts or path.suffix in {".pyc", ".bak"}:
                continue
            rel = Path(name) / path.relative_to(src)
            dest = stage / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
            names.append(rel.as_posix())
    return names


def build_kit(kind: str) -> Path:
    """kind: client | edge"""
    stage = OUT / "_stage" / f"CogLink-{kind.capitalize()}-Build-{VERSION}"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    names = _copy_sources(stage)

    # Thin, platform-agnostic entry points: they only call tools/make_bundle.py,
    # which detects the platform itself. Windows uses .cmd (double-clickable),
    # Linux uses .sh; both carry zero packaging logic.
    shutil.copy2(ROOT / f"build-{kind}.cmd", stage / f"build-{kind}.cmd")
    shutil.copy2(ROOT / f"build-{kind}.sh", stage / f"build-{kind}.sh")
    (stage / f"build-{kind}.sh").chmod(0o755)
    shutil.copy2(ROOT / "ops" / "product" / "AGENT-INSTALL.md", stage / "AGENT-INSTALL.md")
    names += [f"build-{kind}.cmd", f"build-{kind}.sh", "AGENT-INSTALL.md"]

    # The Windows self-check is shipped at the kit root so a double-click or one
    # command runs the full 33-item verification (it derives all paths itself).
    verify_script = ROOT / "ops" / "windows" / "verify-windows.ps1"
    if verify_script.is_file():
        shutil.copy2(verify_script, stage / "verify-windows.ps1")
        names.append("verify-windows.ps1")

    token_file = "client-token.txt" if kind == "client" else "enroll-token.txt"
    token = CLIENT_TOKEN if kind == "client" else ENROLL_TOKEN
    (stage / token_file).write_text(token + "\n", encoding="ascii")
    names.append(token_file)

    note = f"# 这个编译包内含凭据（{token_file}），不要外发。\n# 编译产物才是发给现场的包。\n"
    (stage / "WARNING-CREDENTIALS.txt").write_text(note, encoding="utf-8")
    names.append("WARNING-CREDENTIALS.txt")

    write_manifest(stage, f"{kind}-build", names)
    sha256sums(stage)
    return zip_dir(stage, OUT / f"CogLink-{kind.capitalize()}-Build-{VERSION}.zip", stage.name)


# ---------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="产出 CogLink 四件交付包")
    parser.add_argument(
        "--skip", action="append", default=[], choices=["center", "skill", "client", "edge"]
    )
    parser.add_argument("--center-tar", type=Path, default=None)
    parser.add_argument(
        "--no-rebuild",
        action="store_true",
        help="不重建 center 镜像（危险：可能把旧镜像打进交付包）",
    )
    args = parser.parse_args(argv)

    OUT.mkdir(parents=True, exist_ok=True)
    built: list[Path] = []

    if "center" not in args.skip:
        print("[release] center ...", flush=True)
        built.append(build_center(args.center_tar, rebuild=not args.no_rebuild))
    if "skill" not in args.skip:
        print("[release] center-skill ...", flush=True)
        built.append(build_center_skill())
    if "client" not in args.skip:
        print("[release] client-build ...", flush=True)
        built.append(build_kit("client"))
    if "edge" not in args.skip:
        print("[release] edge-build ...", flush=True)
        built.append(build_kit("edge"))

    shutil.rmtree(OUT / "_stage", ignore_errors=True)

    sums = []
    for path in sorted(built):
        sums.append(f"{sha256(path)}  {path.name}")
        print(f"[release] {path.name}  {path.stat().st_size / 1024 / 1024:.1f} MB")
    (OUT / "SHA256SUMS").write_text("\n".join(sums) + "\n", encoding="utf-8")
    print(f"[release] 共 {len(built)} 个包 -> {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
