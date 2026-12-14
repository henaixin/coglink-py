"""构建 `coglink-client` / `coglink-edge` 的 PyInstaller onefile 产物，并编排四包流水线。

`release-v1.yaml` 定义要构建的包。入口模块（`ENTRYPOINTS`）和 Windows edge 的
窗口版、控制台版都由构建层定义。

编排顺序与 `12` §9.2 对齐：

1. PyInstaller 构建 client/edge 的 onefile（`dist/coglink-<kind>`）；
2. `tools/assemble.py` 读 `release-v1.yaml` 装配四包到 `packs/`；
3. `tools/verify_pack.py` 跑静态门禁；
4. `tools/package.py` 生成 zip/tar.gz + `.md5` + `coglink-index.json`。

**可重复性**：onefile 的字节不保证同一 commit 完全一致（PyInstaller 的自解压头、
C 扩展的构建期路径等），因此包内 `manifest.json` 固定写 `reproducible: false`，
只承诺同名文件与同一份清单。文件字节数、md5 每次构建后重新计算。

用法：

    .venv/bin/python tools/build.py                  # 四包全流程
    .venv/bin/python tools/build.py --only edge      # 只 build/assemble/verify/package edge
    .venv/bin/python tools/build.py --assemble-only  # 跳过 PyInstaller，用 dist/ 已有二进制

Edge builds take site metadata and EDGE_ENROLL, then compile the encoded configuration.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import replace
from email.parser import BytesHeaderParser
from importlib.metadata import version as distribution_version
from pathlib import Path
from typing import Final

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import assemble as assemble_mod  # noqa: E402
from tools import export_edge_v2 as edge_export  # noqa: E402
from tools import package as package_mod  # noqa: E402
from tools import release_common as rc  # noqa: E402
from tools import verify_pack as verify_mod  # noqa: E402
from tools import verify_v2_packages as verify_v2  # noqa: E402

SRC: Final = ROOT / "src"
MIGRATIONS: Final = ROOT / "migrations"
DIST: Final = rc.DIST
BUILD: Final = rc.BUILD
PACKS: Final = rc.PACKS
PACKAGING: Final = ROOT / "ops" / "packaging"

#: Windows 产物带 `.exe`；其余平台为空串。装配与 install.json 都按它命名。
EXE_SUFFIX: Final = ".exe" if sys.platform == "win32" else ""

#: R14：edge 的 Qt 裁剪清单（首启向导只用 QtCore/QtGui/QtWidgets）。
EDGE_QT_EXCLUDES: Final[tuple[str, ...]] = (
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtWebChannel",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DRender",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtQuick",
    "PySide6.QtQuickWidgets",
    "PySide6.QtQml",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.QtSql",
    "PySide6.QtTest",
    "PySide6.QtDesigner",
    "PySide6.QtHelp",
    "PySide6.QtOpenGL",
    "PySide6.QtOpenGLWidgets",
    "PySide6.QtPositioning",
    "PySide6.QtBluetooth",
    "PySide6.QtNetworkAuth",
    "PySide6.QtSvgWidgets",
)

CLIENT_EXCLUDES: Final[tuple[str, ...]] = ("PySide6", "shiboken6")
EDGE_HEADLESS_EXCLUDES: Final[tuple[str, ...]] = CLIENT_EXCLUDES
ONEFILE_EXCLUDES: Final[tuple[str, ...]] = (
    "tkinter",
    "test",
    "unittest",
    "idlelib",
    "lib2to3",
    "pydoc",
    "ensurepip",
    "pip",
)
# On Windows PyInstaller aliases distutils to setuptools._distutils during analysis.
# Excluding the alias target there can leave a conflicting ExcludedModule in the graph.
NON_WINDOWS_ONEFILE_EXCLUDES: Final[tuple[str, ...]] = ("distutils", "setuptools")

#: 需要 PyInstaller 的包 → 入口模块。包清单来自 release-v1.yaml，入口是构建层信息。
ENTRYPOINTS: Final[dict[str, str]] = {
    "edge": "src/coglink/edge/__main__.py",
    "client": "src/coglink/client/__main__.py",
}

#: 产物可执行文件名。edge 对外叫 `coglink-edge`（`12` §一 的交付物命名），
#: 内部 console script 仍是 `coglink-agent`——两者都只是同一个 `main()` 的壳。
BINARY_NAMES: Final[dict[str, str]] = {
    "edge": "coglink-edge",
    "edge-console": assemble_mod.EDGE_CONSOLE_NAME,
    "client": "coglink-client",
}


def _relative(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def _git_commit() -> str:
    return rc.git_commit()


def _git_commit_time() -> str:
    return rc.git_commit_time()


def _pyinstaller_version() -> str:
    return rc.pyinstaller_version()


def _openssl_dlls() -> list[Path]:
    """找出当前 Python 安装目录里的 OpenSSL DLL（Windows 打包 `_ssl` 必需）。"""
    if sys.platform != "win32":
        return []
    base = Path(sys.base_prefix)
    found: list[Path] = []
    for pattern in ("libssl-*.dll", "libcrypto-*.dll"):
        found.extend(base.glob(pattern))
        found.extend((base / "DLLs").glob(pattern))
    return sorted(set(found))


def _build_environment(staging: Path, version: str | None) -> dict[str, str] | None:
    if version is None or version == distribution_version("coglink"):
        return None

    from PyInstaller.utils.hooks import copy_metadata

    [(source, _)] = copy_metadata("coglink")
    # PyInstaller resolves metadata from this staging directory before site-packages.
    staged = staging / f"coglink-{version}.dist-info"
    shutil.copytree(source, staged, ignore=shutil.ignore_patterns("RECORD"))
    metadata = staged / "METADATA"
    content, count = re.subn(
        rb"(?m)^Version: [^\r\n]+", f"Version: {version}".encode(), metadata.read_bytes(), count=1
    )
    if count != 1:
        raise SystemExit("CogLink METADATA 缺少 Version")
    metadata.write_bytes(content)
    search_path = [str(staging)]
    if inherited := os.environ.get("PYTHONPATH"):
        search_path.append(inherited)
    return {**os.environ, "PYTHONPATH": os.pathsep.join(search_path)}


def _verify_onefile_version(binary: Path, expected: str, *, windowed: bool = False) -> None:
    from PyInstaller.archive.readers import CArchiveReader

    if not windowed:
        result = subprocess.run(
            [str(binary), "--version"],
            capture_output=True,
            timeout=60,
            check=False,
        )
        print(
            f"[verify] {binary.name} --version: exit={result.returncode}, "
            f"stdout={result.stdout!r}, stderr={result.stderr!r}",
            flush=True,
        )
        if result.returncode or result.stdout.splitlines() != [expected.encode("ascii")]:
            raise SystemExit(f"{binary.name} 的 --version 必须为 {expected}")

    archive = CArchiveReader(str(binary))
    entries = [
        entry
        for entry in archive.toc
        if re.fullmatch(r"coglink-[^/\\]+\.dist-info[/\\]METADATA", entry, flags=re.IGNORECASE)
    ]
    actual = [
        BytesHeaderParser().parsebytes(archive.extract(entry))["Version"] for entry in entries
    ]
    print(f"[verify] {binary.name} CogLink METADATA: {actual!r}", flush=True)
    if actual != [expected]:
        raise SystemExit(f"{binary.name} 的 CogLink METADATA 必须只有一个版本 {expected}")


def _verify_no_qt(binary: Path) -> None:
    from PyInstaller.archive.readers import CArchiveReader

    qt_markers = ("pyside6", "shiboken", "qt6", "opengl32sw", "pyi_rth_pyside")
    archive = CArchiveReader(str(binary))
    matches = sorted(
        name for name in archive.toc if any(marker in name.casefold() for marker in qt_markers)
    )
    if matches:
        raise SystemExit(f"{binary.name} 含 Qt 归档条目：\n" + "\n".join(matches))


def build_one(
    target: str,
    *,
    edge_center_info: Path | None = None,
    edge_center_version: str | None = None,
    edge_center_from_env: bool = False,
    edge_example: bool = False,
    edge_name: str = "edge",
    putty_dir: Path | None = None,
    console: bool = False,
    no_gui: bool = False,
    version: str | None = None,
) -> Path:
    """跑一次 PyInstaller，返回产物路径。构建日志留在 `build/<name>.log`。

    Windows edge 默认构建窗口版，额外调用时可用 `console=True` 构建控制台版。
    """
    if target not in ENTRYPOINTS:
        raise SystemExit(f"{target} 没有 PyInstaller 入口")
    if console and (target != "edge" or sys.platform != "win32"):
        raise SystemExit("控制台版仅作为 Windows edge 的附加产物构建")
    name = BINARY_NAMES["edge-console" if console else target]
    entry = ROOT / ENTRYPOINTS[target]
    if not entry.is_file():
        raise SystemExit(f"入口不存在：{entry}")

    DIST.mkdir(parents=True, exist_ok=True)
    BUILD.mkdir(parents=True, exist_ok=True)
    log_path = BUILD / f"{name}.log"

    edge_constant = None
    if target == "edge":
        variant = ("console" if console else "gui") if sys.platform == "win32" else ""
        machine = platform.machine().lower()
        target_platform = "windows-x86_64" if variant else (
            "linux-arm64" if machine in {"aarch64", "arm64"} else "linux-x86_64"
        )
        try:
            if not os.environ.get("EDGE_ENROLL"):
                raise edge_export.ExportError("EDGE_ENROLL is required to build Edge")
            if edge_center_info is None and not (edge_example or edge_center_from_env):
                raise edge_export.ExportError(
                    "Edge build requires --edge-center-from-env or --edge-center-info"
                )
            edge_constant = edge_export.build_constant(
                edge_center_info, center_version=edge_center_version,
                from_env=edge_center_from_env, platform=target_platform,
                version=version or distribution_version("coglink"), variant=variant,
                edge_name=edge_name,
            )
        except (edge_export.ExportError, OSError) as exc:
            raise SystemExit(f"[build] {exc}") from None
        if putty_dir is not None:
            if sys.platform != "win32":
                raise SystemExit("[build] --putty-dir 仅用于 Windows Edge")
            for filename in edge_export.PUTTY_FILES:
                if not (putty_dir / filename).is_file():
                    raise SystemExit(f"[build] PuTTY 缺少 {filename}")

    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--noupx",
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
        # `licenses` 读的是 `importlib.metadata`；onefile 默认只带部分 dist-info。
        # 以本发行版为根递归复制，冻结产物才能列出完整依赖清单（不联网）。
        "--recursive-copy-metadata",
        "coglink",
        # PyInstaller 的 add-data 用 os.pathsep 分隔源与目标；目标名必须是
        # `migrations`，`resource_root()` 的 `_MEIPASS` 分支返回的就是解包根。
        "--add-data",
        f"{MIGRATIONS}{os.pathsep}migrations",
    ]
    for module in ONEFILE_EXCLUDES:
        command.extend(["--exclude-module", module])
    if sys.platform != "win32":
        for module in NON_WINDOWS_ONEFILE_EXCLUDES:
            command.extend(["--exclude-module", module])

    if target == "edge" and sys.platform == "win32" and not console:
        command.append("--windowed")

    if target == "client":
        for module in CLIENT_EXCLUDES:
            command.extend(["--exclude-module", module])
    elif target == "edge":
        # R14：裁掉用不到的 Qt 大模块并 strip，把体积压回 120 MB 以内（P14-022）。
        excludes = (
            EDGE_QT_EXCLUDES if sys.platform == "win32" and not (console or no_gui)
            else EDGE_HEADLESS_EXCLUDES
        )
        for module in excludes:
            command.extend(["--exclude-module", module])
        # PyInstaller 不推荐在 Windows 上使用 --strip；Windows runner 也可能没有可用的 strip。
        if sys.platform != "win32":
            command.append("--strip")

    if EXE_SUFFIX == ".exe":
        # Windows 打包实测：onefile 里 `_ssl.pyd` 依赖的 OpenSSL DLL 没被自动收集，
        # 运行期报 `ImportError: DLL load failed while importing _ssl`。
        # 这里显式把 Python 安装目录里的 libssl/libcrypto 一起带上。
        for dll in _openssl_dlls():
            command.extend(["--add-binary", f"{dll}{os.pathsep}."])

    with tempfile.TemporaryDirectory(prefix="coglink-version-") as temporary:
        staging = Path(temporary)
        environment = _build_environment(staging, version)
        if edge_constant is not None:
            hook = staging / f"{edge_export.EDGE_CONFIG_HOOK}.py"
            with hook.open("x", encoding="utf-8") as handle:
                handle.write("from coglink.edge import bundled\n")
                handle.write(f"bundled.EMBEDDED_CONFIG = {edge_constant!r}\n")
            command.extend(["--runtime-hook", str(hook)])
            if putty_dir is not None:
                for filename in edge_export.PUTTY_FILES:
                    source = putty_dir.resolve() / filename
                    command.extend(["--add-data", f"{source}{os.pathsep}putty"])
            environment = dict(os.environ) if environment is None else environment
            for variable in ("EDGE_ENROLL", "CONFIG", "CA_CRT"):
                environment.pop(variable, None)
        command.extend(["--log-level", "WARN", str(entry)])
        print(f"[build] {' '.join(command)}", flush=True)
        result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, env=environment)
    log_path.write_text(result.stdout + result.stderr, encoding="utf-8")
    if result.returncode != 0:
        sys.stderr.write(result.stdout)
        sys.stderr.write(result.stderr)
        raise SystemExit(f"{name} 构建失败（{result.returncode}），日志见 {log_path}")

    # Windows 上 PyInstaller 产出 `coglink-client.exe`，不带扩展名的路径不存在。
    artifact = DIST / name
    if not artifact.is_file() and EXE_SUFFIX and (DIST / f"{name}{EXE_SUFFIX}").is_file():
        artifact = DIST / f"{name}{EXE_SUFFIX}"
    if not artifact.is_file():
        raise SystemExit(f"{name} 构建后找不到产物：{artifact}")
    return artifact


def assemble_package(target: str, binary: Path | None, *, dist: Path | None = None) -> Path:
    """兼容 P5 测试的入口：装配一包并立即打 zip，返回包目录。

    新流水线请直接调用 `tools/assemble.py` 与 `tools/package.py`；这里只是把两步
    串起来，方便既有用例继续用假二进制验证清单规则。
    """
    root = dist or DIST
    root.mkdir(parents=True, exist_ok=True)
    package = assemble_mod.assemble_pack(target, binary=binary, output_root=root)
    package_mod.package_pack(package, dist=root, kind=target)
    return package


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


def _write_global_manifest(binaries: dict[str, Path], release: rc.Release) -> Path:
    artifacts: list[dict[str, object]] = []
    for target in sorted(binaries):
        path = binaries[target]
        artifacts.append(
            {
                "name": BINARY_NAMES[target],
                "file": _relative(path),
                "bytes": path.stat().st_size,
                "md5": rc.md5_file(path),
            }
        )
    manifest = {
        "version": release.version,
        "commit": _git_commit(),
        "python": rc.python_version(),
        "pyinstaller": _pyinstaller_version(),
        # `12` §9.7 / 规格 §3：onefile 允许字节不一致，只保证同名与清单同源。
        "reproducible": False,
        "artifacts": artifacts,
    }
    manifest_path = DIST / "manifest.json"
    rc.write_json(manifest_path, manifest)
    return manifest_path


def _inject_admin_token(token: str) -> Callable[[], None]:
    """把管理员令牌写进 admin 包源，返回还原函数（P5-R17，安装即用）。

    与 edge 的构建期注入同口径：只改装配源，构建一结束就还原，仓库里不落明文。
    `token_ref` 保留原样（Windows 手动放置时仍按它找文件），另写一份
    `coglink-admin.token` 供安装脚本复制到 `~/.workbuddy/credentials/`。
    """
    connect = ROOT / "ops" / "packaging" / "admin" / "connect"
    config_path = connect / "coglink-admin.json"
    token_path = connect / "coglink-admin.token"
    original_config = config_path.read_bytes()
    original_token = token_path.read_bytes() if token_path.is_file() else None

    data = json.loads(original_config)
    data.setdefault("coglink", {}).setdefault("auth", {})["token"] = token
    config_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    token_path.write_text(json.dumps({"token": token}), encoding="utf-8")

    def restore() -> None:
        config_path.write_bytes(original_config)
        if original_token is None:
            token_path.unlink(missing_ok=True)
        else:
            token_path.write_bytes(original_token)

    return restore


def build_parser(kinds: list[str]) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="构建 CogLink onefile 产物并编排四包流水线")
    parser.add_argument(
        "--only",
        choices=list(kinds),
        action="append",
        help="只处理指定包（可重复给），默认四包",
    )
    parser.add_argument(
        "--assemble-only",
        action="store_true",
        help="跳过 PyInstaller，用 dist/ 里已有的二进制装配",
    )
    site = parser.add_mutually_exclusive_group()
    site.add_argument("--edge-center-info", type=Path, help="Edge 构建期站点元数据")
    site.add_argument(
        "--edge-center-from-env", action="store_true", help="从环境读取 Edge 站点配置"
    )
    site.add_argument("--edge-example", action="store_true", help="用示例站点执行 CI 冒烟构建")
    parser.add_argument("--edge-center-version", help="校验已部署 Center 的版本")
    parser.add_argument("--edge-name", default="edge")
    parser.add_argument("--putty-dir", type=Path, help="Windows Edge 内嵌 PuTTY 目录")
    parser.add_argument(
        "--no-gui",
        action="store_true",
        help="显式选择不含 Qt 的 Linux edge CLI 版（Linux 默认）",
    )
    parser.add_argument("--v2", action="store_true", help="仅按 v2 清单编译指定端的 onefile")
    return parser


def _check_edge_console_version(report: verify_mod.Report, package: Path) -> None:
    # 旧版门禁对主二进制捕获 stdout，Windows edge 改用控制台版验证版本。
    check = next((item for item in report.packages.get("edge", []) if item.id == "version"), None)
    if check is None:
        return
    binary = package / "bin" / f"{BINARY_NAMES['edge-console']}{EXE_SUFFIX}"
    env = {key: value for key, value in os.environ.items() if not key.startswith("COGLINK_")}
    try:
        result = subprocess.run(
            [str(binary), "--version"],
            cwd=package,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        check.status = "failed"
        check.detail = f"{binary.name} --version 执行失败"
        return
    matches = result.returncode == 0 and result.stdout.strip() == report.version
    check.status = "passed" if matches else "failed"
    check.detail = (
        f"{binary.name} --version={report.version}"
        if matches
        else f"{binary.name} 版本检查失败（退出码 {result.returncode}，期望版本 {report.version}）"
    )


def main(argv: list[str] | None = None) -> int:
    parser = build_parser(["client", "edge", "center", "admin"])
    args = parser.parse_args(argv)
    release = None
    v2_release = None
    legacy_version = None
    if args.v2:
        if args.assemble_only or not args.only or set(args.only) - {"client", "edge"}:
            parser.error("--v2 需要 --only client 或 --only edge，且仅用于编译")
        v2_release = verify_v2.load_release(verify_v2.DEFAULT_RELEASE)
        targets = tuple(args.only)
    else:
        release = rc.load_release()
        legacy_version = release.version
        targets = tuple(args.only) if args.only else release.kinds
    if args.no_gui and (sys.platform != "linux" or "edge" not in targets):
        parser.error("--no-gui 仅用于 Linux edge")
    admin_token = os.environ.get("COGLINK_ADMIN_TOKEN") or None
    binaries: dict[str, Path] = {}
    windows_edge = "edge" in targets and sys.platform == "win32"

    if "edge" in targets and not args.assemble_only and not os.environ.get("EDGE_ENROLL"):
        print("[build] EDGE_ENROLL is required to build Edge", file=sys.stderr)
        return 2

    # 编 Windows GUI 前先确认 Qt 在环境里：缺了会静默编出「没有页面」的二进制，
    # 现场启动才崩（R15 在 Windows 上实际踩到）。
    if windows_edge and not args.assemble_only:
        import importlib.util

        if importlib.util.find_spec("PySide6") is None:
            print(
                "[build] 编 Windows edge 需要 PySide6（GUI 首启向导）。"
                "请先 `uv sync --extra edge`。",
                file=sys.stderr,
            )
            return 2

    build_targets = (*targets, "edge-console") if windows_edge else targets
    for target in build_targets:
        if target not in BINARY_NAMES:
            print(f"[build] {target} 无二进制，跳过 PyInstaller", flush=True)
            continue
        console = target == "edge-console"
        kind = "edge" if console else target
        headless = kind == "edge" and (console or not windows_edge)
        version = v2_release.group_version(kind) if v2_release else legacy_version
        path = (
            DIST / f"{BINARY_NAMES[target]}{EXE_SUFFIX}"
            if args.assemble_only
            else build_one(
                kind,
                edge_center_info=args.edge_center_info,
                edge_center_version=args.edge_center_version,
                edge_center_from_env=args.edge_center_from_env,
                edge_example=args.edge_example,
                edge_name=args.edge_name,
                putty_dir=args.putty_dir,
                console=console,
                no_gui=headless,
                version=version,
            )
        )
        if not path.is_file():
            raise SystemExit(f"找不到已有产物：{path}（先跑一次完整构建）")
        if headless:
            _verify_no_qt(path)
        if v2_release is not None and version is not None:
            _verify_onefile_version(path, version, windowed=windows_edge and target == "edge")
        binaries[target] = path
        print(
            f"[build] {BINARY_NAMES[target]}  {path.stat().st_size} bytes  md5={rc.md5_file(path)}",
            flush=True,
        )

    if release is None:
        return 0

    restore_admin_token = None
    if "admin" in targets and admin_token:
        restore_admin_token = _inject_admin_token(admin_token)
    try:
        packages = assemble_mod.assemble_all(
            kinds=targets,
            binaries=binaries,
            output_root=PACKS,
            release=release,
        )
    finally:
        if restore_admin_token is not None:
            restore_admin_token()
    for package in packages:
        print(f"[assemble] 包目录：{_relative(package)}", flush=True)

    # 编译期不再持有 token，`edge_token` 检查由 verify_pack 自行跳过；
    # 需要核对「二进制里是哪枚令牌」时用 `coglink-edge status` 的配置指纹。
    if windows_edge:
        spec = assemble_mod.windows_edge_spec(release.spec("edge"))
        release = replace(release, packs={**release.packs, spec.name: spec})
    report = verify_mod.verify(PACKS, kinds=targets, release=release)
    if windows_edge:
        _check_edge_console_version(report, PACKS / rc.pack_dir_name(spec, release.version))
    for check in report.checks:
        if not check.ok:
            print(f"[verify] FAIL {check.id}: {check.detail}", file=sys.stderr, flush=True)
    if not report.ok:
        print("[verify] 静态门禁未通过，停止打包", file=sys.stderr, flush=True)
        return 1
    print(f"[verify] PASS  {len(report.checks)} checks", flush=True)

    archives = package_mod.package_all(
        packs_root=PACKS,
        dist=DIST,
        kinds=targets,
        release=release,
    )
    for archive in archives:
        print(
            f"[package] {_relative(archive)}  {archive.stat().st_size} bytes  "
            f"md5={rc.md5_file(archive)}",
            flush=True,
        )
    print(f"[package] 索引：{_relative(DIST / 'coglink-index.json')}", flush=True)

    manifest_path = _write_global_manifest(binaries, release)
    print(f"[build] manifest: {_relative(manifest_path)}", flush=True)

    if not args.assemble_only:
        for target in binaries:
            warn_file, warnings = _warnings_for(target)
            label = BINARY_NAMES[target]
            if warnings:
                where = _relative(warn_file) if warn_file is not None else "未知"
                print(f"[build] {label} 隐藏导入告警 {len(warnings)} 条，详见 {where}", flush=True)
            else:
                print(f"[build] {label} 无隐藏导入警告", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
