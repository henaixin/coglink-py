#!/usr/bin/env python3
"""产出 client / edge 的**编译包**（到目标机现编，不是预编译产物）。

用法：
    python3 tools/make_build_kit.py --kind client --version 1.2.0 \
        --token <client_token> [--center-url https://host:port] [--out dist/1.2.0]
    python3 tools/make_build_kit.py --kind edge --version 1.2.0 \
        --token <edge_enroll_token> [--center-url https://host:port] [--out dist/1.2.0]

包内容（不含 .venv / dist / packs）：
    src/ migrations/ tools/ ops/packaging/ pyproject.toml uv.lock release.yaml
    build-<kind>.sh  build-<kind>.cmd
    README.md  LICENSE  THIRD-PARTY-NOTICES.md
    SHA256SUMS

约定（`12` §9.2.3）：
- 编译脚本调 `tools/build.py --only <kind>`，不重复实现构建逻辑；
- token 由参数注入到 `ops/packaging/{client,edge}.yaml`（**明文只在 yaml 里**，不另出 token 文件）；
- 编译包**只做内部构建**，对外交付编译产物。
"""

from __future__ import annotations

import argparse
import hashlib
import re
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
COMMON_FILES = ("pyproject.toml", "uv.lock", "release.yaml", "README.md", "LICENSE")

#: 每种包**只带自己需要的** `ops/` 内容（`release.yaml` 里该包 sources 引用到的）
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
    "release.yaml",
    "README.md",
    "LICENSE",
    "THIRD-PARTY-NOTICES.md",
)
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".venv", "dist", "packs", "build")


def _write(path: Path, text: str, *, mode: int = 0o644) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)


def build_kit(
    kind: str,
    version: str,
    token: str,
    center_url: str,
    out: Path,
    node_id: str | None = None,
) -> Path:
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

    # 把真实 token / 中心地址写进包内的构建配置（仓库里仍是占位符）
    if kind == "client":
        cfg = stage / "ops" / "packaging" / "client.yaml"
        text = cfg.read_text(encoding="utf-8")
        text = re.sub(r'(?m)^(\s+)token:\s*".*"', rf'\g<1>token: "{token}"', text)
        if node_id:
            text = re.sub(r'(?m)^(\s+)id:\s*"client-home"', rf'\g<1>id: "{node_id}"', text)
            text = re.sub(
                r'(?m)^(\s+)node_id:\s*"client-home"', rf'\g<1>node_id: "{node_id}"', text
            )
        if center_url:
            text = text.replace(
                "wss://coglink.example.com/ws/v1/client",
                center_url.replace("https://", "wss://") + "/ws/v1/client",
            )
            text = text.replace("https://coglink.example.com/api/v1", center_url + "/api/v1")
            text = text.replace("tls_verify: true", "tls_verify: true")
        cfg.write_text(text, encoding="utf-8")
        token_file = "ops/packaging/client.yaml"
    else:
        cfg = stage / "ops" / "packaging" / "edge.yaml"
        text = cfg.read_text(encoding="utf-8")
        text = re.sub(r'(?m)^(\s+)edge_token:\s*".*"', rf'\g<1>edge_token: "{token}"', text)
        if center_url:
            text = text.replace(
                "wss://coglink.example.com/ws/v1/edge",
                center_url.replace("https://", "wss://") + "/ws/v1/edge",
            )
            text = text.replace(
                "https://coglink.example.com/api/v1/edge/enroll", center_url + "/api/v1/edge/enroll"
            )
            text = text.replace("tls_verify: true", "tls_verify: true")
        cfg.write_text(text, encoding="utf-8")
        token_file = "ops/packaging/edge.yaml"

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

    readme = f"""# CogLink {kind} 编译包 {version}

**这是编译包，不是预编译产物**：在目标机（或 CI 的对应平台）上跑一次编译，产出该平台的安装包。

## 编译

```bash
./build-{kind}.sh          # Linux / macOS
build-{kind}.cmd           # Windows
```

依赖：Python 3.12 + uv（脚本会 `uv sync --extra <kind>` 只装本端需要的依赖，**首次需要网络**）。
edge 会额外装 PySide6（界面所需），体积较 client 大属正常。
编译产物在 `dist/`，形如 `coglink-{kind}-{version}-<平台>.zip`。

## 包内已注入的凭据

`{token_file}` 里已带本次部署的 token
{"（client_token）" if kind == "client" else "（edge_enroll，编译期内嵌进二进制）"}；
编译时无需再传。
{
        ""
        if kind == "client"
        else '''
> edge 的 token 会内嵌进二进制：编译后包内文本文件 grep 该 token
> 必须 0 命中（`tools/build.py` 会校验）。
'''
    }
## 中心端管理页默认账号

首次部署 center 时自动创建：`admin` / `Corerain@coglink2026`（登录后请立即修改）。
本编译包不含账号，它属于 center 的运行数据。

## 不要做的事

- 不要把本包（含 token）转发给客户：对外只交付编译产物。
- 改 token 请改 `ops/packaging/{kind}.yaml` 后重新编译。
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
    parser.add_argument("--token", required=True, help="client_token 或 edge_enroll token")
    parser.add_argument("--center-url", default="", help="如 https://8.160.112.188:10083")
    parser.add_argument(
        "--node-id",
        default=None,
        help="client 节点 id（写进 client.id / knowledge.node_id）",
    )
    parser.add_argument("--out", type=Path, default=None, help="输出目录（默认 dist/<版本>）")
    args = parser.parse_args(argv)

    out = args.out or (ROOT / "dist" / args.version)
    out.mkdir(parents=True, exist_ok=True)
    archive = build_kit(
        args.kind, args.version, args.token, args.center_url, out, node_id=args.node_id
    )
    print(f"已生成：{archive}（{archive.stat().st_size / 1_048_576:.1f} MiB）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
