#!/usr/bin/env python3
"""产出旧版 Edge 的**编译包**（到目标机现编，不是预编译产物）。

用法：
    python3 tools/make_build_kit.py --kind edge --version 1.2.0 [--out dist/1.2.0]

包内容（不含 .venv / dist / packs）：
    src/ migrations/ tools/ ops/packaging/ pyproject.toml uv.lock release-v1.yaml
    build-<kind>.sh  build-<kind>.cmd
    README.md  LICENSE  THIRD-PARTY-NOTICES.md
    SHA256SUMS

约定（`12` §9.2.3 / R20）：
- 编译脚本调 `tools/build.py --only <kind>`，不重复实现构建逻辑；
- **编译不涉及任何 token 或地址**：`ops/packaging/{client,edge}.yaml` 原样进包，
  本脚本不生成、不注入、不校验（凭据由 center 部署脚本写好后覆盖这两份文件）；
- 编译包**只做内部构建**，对外交付编译产物。
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
#: 两种包共用的源码树
COMMON_DIRS = ("src", "migrations")
#: 编译/装配/打包/校验这四个环节用到的脚本；其余（发布、检查、迁移工具）不进包
KIT_TOOLS = (
    "__init__.py",
    "build.py",
    "assemble.py",
    "package.py",
    "release_common.py",
    "verify_pack.py",
    "validate_flows.py",
)
COMMON_FILES = ("pyproject.toml", "uv.lock", "release-v1.yaml", "README.md", "LICENSE")

#: 每种包**只带自己需要的** `ops/` 内容（`release-v1.yaml` 里该包 sources 引用到的）
KIT_OPS: dict[str, tuple[str, ...]] = {
    "client": (
        "ops/packaging/AGENT-INSTALL.md",
        "ops/packaging/client.yaml",
        "ops/packaging/mcp",
        "ops/packaging/skills",
        "ops/packaging/certs",
    ),
    "edge": (
        "ops/packaging/install.sh",
        "ops/packaging/start.sh",
        "ops/packaging/start.cmd",
        "ops/packaging/edge.yaml",
        "ops/packaging/certs",
    ),
}
COPY_FILES = (
    "pyproject.toml",
    "uv.lock",
    "release-v1.yaml",
    "README.md",
    "LICENSE",
    "THIRD-PARTY-NOTICES.md",
)
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".venv", "dist", "packs", "build")


def _write(path: Path, text: str, *, mode: int = 0o644) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)


def build_kit(kind: str, version: str, out: Path) -> Path:
    name = f"CogLink-{kind.capitalize()}-Build-{version}"
    stage = out / name
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)

    for rel in COMMON_DIRS:
        src = ROOT / rel
        if not src.is_dir():
            raise SystemExit(f"缺少源码目录：{rel}")
        shutil.copytree(src, stage / rel, ignore=IGNORE)
    tools_dir = stage / "tools"
    tools_dir.mkdir(parents=True, exist_ok=True)
    for tool_name in KIT_TOOLS:
        src = ROOT / "tools" / tool_name
        if not src.is_file():
            raise SystemExit(f"缺少构建脚本：tools/{tool_name}")
        shutil.copy2(src, tools_dir / tool_name)
    for rel in COMMON_FILES:
        src = ROOT / rel
        if src.is_file():
            shutil.copy2(src, stage / rel)
    for rel in KIT_OPS[kind]:
        src = ROOT / rel
        if not src.exists():
            raise SystemExit(f"缺少打包源：{rel}（{kind} 包需要它）")
        dst = stage / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dst, ignore=IGNORE)
        else:
            shutil.copy2(src, dst)

    # 编译脚本必须是纯 ASCII：Windows cmd.exe 默认 GBK 码页，UTF-8 中文会让整行解析失败
    sh = f"""#!/usr/bin/env bash
# Build CogLink {kind} on this machine (requires Python 3.12 + uv).
set -eu
cd "$(dirname "$0")"
if ! command -v uv >/dev/null 2>&1; then
  echo "[ERROR] uv not found: https://docs.astral.sh/uv/" >&2
  exit 1
fi
export PYINSTALLER_CONFIG_DIR="${{PYINSTALLER_CONFIG_DIR:-$PWD/.pyinstaller-cache}}"
uv sync --extra {kind}
uv run python tools/build.py --only {kind} "$@"
rc=$?
# Open the output folder when done (skipped in headless environments).
if [ "$rc" -eq 0 ]; then
  if [ -n "${{DISPLAY:-}}" ] && command -v xdg-open >/dev/null 2>&1; then
    xdg-open dist >/dev/null 2>&1 || true
  fi
fi
exit "$rc"
"""
    _write(stage / f"build-{kind}.sh", sh, mode=0o755)

    cmd = f"""@echo off
REM Build CogLink {kind} on this machine (requires Python 3.12 + uv).
REM The window stays open on success AND on failure: press any key to close.
setlocal
cd /d "%~dp0"
set RC=1
where uv >nul 2>nul
if errorlevel 1 (
  echo [ERROR] uv not found: https://docs.astral.sh/uv/
  goto :done
)
if "%PYINSTALLER_CONFIG_DIR%"=="" set PYINSTALLER_CONFIG_DIR=%CD%\\.pyinstaller-cache
uv sync --extra {kind}
if errorlevel 1 goto :done
uv run python tools\\build.py --only {kind} %*
set RC=%ERRORLEVEL%
if "%RC%"=="0" (
  echo.
  echo Build succeeded. Artifacts: %CD%\\dist
  start "" explorer "%CD%\\dist"
) else (
  echo.
  echo Build FAILED with exit code %RC%. See the messages above.
)
:done
echo.
echo Press any key to close this window . .
pause >nul
exit /b %RC%
"""
    _write(stage / f"build-{kind}.cmd", cmd)

    token_file = f"ops/packaging/{kind}.yaml"
    basename = f"{kind}.yaml"
    readme = f"""# CogLink {kind} 编译包 {version}

**这是编译包，不是预编译产物**：在目标机（或 CI 的对应平台）上跑一次编译，产出该平台的安装包。

## 编译

```bash
./build-{kind}.sh          # Linux
build-{kind}.cmd           # Windows
```

依赖：Python 3.12 + uv（脚本会 `uv sync --extra <kind>` 只装本端需要的依赖，**首次需要网络**）。
edge 会额外装 PySide6（界面所需），体积较 client 大属正常。
编译产物在 `dist/`，形如 `coglink-{kind}-{version}-<平台>.zip`。

## 凭据从哪来

`{token_file}` 就是本包要用的配置，**编译不生成、不改写、不校验它**：
yaml 里写什么，编出来的产物就是什么。

正式流程（R20）：

1. 在 center 部署机上跑 `install.sh`（容器首次启动时生成凭据），它会把生成的
   `center.yaml` / `client.yaml` / `edge.yaml` 一起放在部署目录；
2. 把其中的 `{basename}` 拷进本包的 `ops/packaging/` 覆盖同名文件；
3. 再跑 `build-{kind}.sh|cmd`。

没做第 1、2 步时会用包内模板里的占位值：**能编出来，但连不上 center**。

## 中心端管理页默认账号

首次部署 center 时自动创建：`admin` / `Corerain@coglink2026`（登录后请立即修改）。
本编译包不含账号，它属于 center 的运行数据。

## 不要做的事

- 不要把带真实凭据的编译包转发给客户：对外只交付编译产物。
- 换凭据 = 换 `ops/packaging/{kind}.yaml`（取部署目录里新生成的那份）后重新编译。
"""
    _write(stage / "README.md", readme)

    sums = []
    for path in sorted(stage.rglob("*")):
        if path.is_file() and path.name != "SHA256SUMS":
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            sums.append(f"{digest}  {path.relative_to(stage).as_posix()}")
    _write(stage / "SHA256SUMS", "\n".join(sums) + "\n")

    archive = out / f"{name}.zip"
    if archive.exists():
        archive.unlink()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(stage.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(stage).as_posix())
    # 交付目录里只留 zip：staging 目录必须清掉，否则会被误当成交付物
    shutil.rmtree(stage)
    return archive


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="产出 client/edge 编译包")
    parser.add_argument("--kind", choices=("client", "edge"), required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--out", type=Path, default=None, help="输出目录（默认 dist/<版本>）")
    args = parser.parse_args(argv)

    if args.kind == "client":
        parser.error(
            "当前 Client 使用 v2 发布流程；复现旧编译包请按交付与部署手册切到相应的发布源码"
        )

    out = args.out or (ROOT / "dist" / args.version)
    out.mkdir(parents=True, exist_ok=True)
    archive = build_kit(args.kind, args.version, out)
    print(f"已生成：{archive}（{archive.stat().st_size / 1_048_576:.1f} MiB）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
