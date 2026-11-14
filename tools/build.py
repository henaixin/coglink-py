"""构建 `coglink-edge` / `coglink-client` 的 PyInstaller onefile 产物（P5-PKG-03/04）。

产物落 `dist/`，`migrations/` 以数据目录形式放进包内（`_MEIPASS/migrations`），
这样 `common/resources.py` 的第二优先级在打包形态下就能命中，不需要改动四态判定。

**可重复性**：onefile 的字节不保证同一 commit 完全一致（PyInstaller 的自解压头、
C 扩展的构建期路径等），因此 `dist/manifest.json` 固定写 `reproducible: false`，
只承诺同名文件与同一份清单。文件字节数、sha256 每次构建后重新计算。

用法：

    .venv/bin/python tools/build.py              # 两个产物都打
    .venv/bin/python tools/build.py --only edge  # 只打 edge
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import sysconfig
from pathlib import Path
from typing import Final

from coglink import __version__

ROOT: Final = Path(__file__).resolve().parents[1]
SRC: Final = ROOT / "src"
MIGRATIONS: Final = ROOT / "migrations"
DIST: Final = ROOT / "dist"
BUILD: Final = ROOT / "build"

#: 产物名 → 作为 PyInstaller 入口的模块文件。
TARGETS: Final[dict[str, str]] = {
    "edge": "src/coglink/edge/__main__.py",
    "client": "src/coglink/client/__main__.py",
}

#: 产物可执行文件名。edge 对外叫 `coglink-edge`（`12` §一 的交付物命名），
#: 内部 console script 仍是 `coglink-agent`——两者都只是同一个 `main()` 的壳。
BINARY_NAMES: Final[dict[str, str]] = {
    "edge": "coglink-edge",
    "client": "coglink-client",
}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _git_commit() -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return result.stdout.strip()


def _pyinstaller_version() -> str:
    try:
        result = subprocess.run(
            [sys.executable, "-m", "PyInstaller", "--version"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return result.stdout.strip()


def build_one(target: str) -> Path:
    """跑一次 PyInstaller，返回产物路径。构建日志留在 `build/<name>.log`。"""
    name = BINARY_NAMES[target]
    entry = ROOT / TARGETS[target]
    if not entry.is_file():
        raise SystemExit(f"入口不存在：{entry}")

    DIST.mkdir(parents=True, exist_ok=True)
    BUILD.mkdir(parents=True, exist_ok=True)
    log_path = BUILD / f"{name}.log"

    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--name",
        name,
        "--distpath",
        str(DIST),
        "--workpath",
        str(BUILD / name),
        "--specpath",
        str(BUILD / "spec"),
        "--paths",
        str(SRC),
        # PyInstaller 的 add-data 用 os.pathsep 分隔源与目标；目标名必须是
        # `migrations`，`resource_root()` 的 `_MEIPASS` 分支返回的就是解包根。
        "--add-data",
        f"{MIGRATIONS}{os.pathsep}migrations",
        "--log-level",
        "WARN",
        str(entry),
    ]

    print(f"[build] {' '.join(command)}", flush=True)
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    log_path.write_text(result.stdout + result.stderr, encoding="utf-8")
    if result.returncode != 0:
        sys.stderr.write(result.stdout)
        sys.stderr.write(result.stderr)
        raise SystemExit(f"{name} 构建失败（{result.returncode}），日志见 {log_path}")

    artifact = DIST / name
    if not artifact.is_file():
        raise SystemExit(f"{name} 构建后找不到产物：{artifact}")
    return artifact


def _warnings_for(target: str) -> tuple[Path | None, list[str]]:
    """取 PyInstaller 的隐藏导入警告，供报告直接引用。

    `--workpath build/<name>` 下 PyInstaller 还会再套一层产物名：
    `build/<name>/<name>/warn-<name>.txt`。找不到时退回全目录搜索，避免布局变化后
    报告悄悄变成「零告警」。
    """
    name = BINARY_NAMES[target]
    warn_file = BUILD / name / name / f"warn-{name}.txt"
    if not warn_file.is_file():
        candidates = sorted(BUILD.glob(f"**/warn-{name}.txt"))
        if not candidates:
            return None, []
        warn_file = candidates[-1]
    lines = []
    for line in warn_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        # 文件前 14 行是说明文字；真正的告警只有这两类前缀。
        if stripped.startswith(("missing module", "excluded module")):
            lines.append(stripped)
    return warn_file, lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建 CogLink 的 onefile 产物")
    parser.add_argument(
        "--only",
        choices=sorted(TARGETS),
        action="append",
        help="只构建指定产物（可重复给），默认全部",
    )
    args = parser.parse_args(argv)

    targets = args.only or list(TARGETS)
    artifacts: list[dict[str, object]] = []

    for target in targets:
        path = build_one(target)
        size = path.stat().st_size
        digest = _sha256(path)
        artifacts.append(
            {
                "name": BINARY_NAMES[target],
                "file": str(path.relative_to(ROOT)),
                "bytes": size,
                "sha256": digest,
            }
        )
        print(f"[build] {BINARY_NAMES[target]}  {size} bytes  sha256={digest}", flush=True)

    manifest = {
        "version": __version__,
        "commit": _git_commit(),
        "python": sysconfig.get_python_version(),
        "pyinstaller": _pyinstaller_version(),
        # `12` §9.7 / 规格 §3：onefile 允许字节不一致，只保证同名与清单同源。
        "reproducible": False,
        "artifacts": artifacts,
    }
    manifest_path = DIST / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(f"[build] manifest: {manifest_path.relative_to(ROOT)}", flush=True)

    for target in targets:
        warn_file, warnings = _warnings_for(target)
        label = BINARY_NAMES[target]
        if warnings:
            where = warn_file.relative_to(ROOT) if warn_file is not None else "未知"
            print(f"[build] {label} 隐藏导入告警 {len(warnings)} 条，详见 {where}", flush=True)
        else:
            print(f"[build] {label} 无隐藏导入警告", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
