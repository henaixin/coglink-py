"""构建 `coglink-edge` / `coglink-client` 的 PyInstaller onefile 产物，并组装交付包。

产物落 `dist/`，`migrations/` 以数据目录形式放进包内（`_MEIPASS/migrations`），
这样 `common/resources.py` 的第二优先级在打包形态下就能命中，不需要改动四态判定。

组装步骤（P5-PKG-07/09/10）在 `dist/coglink-<kind>-<version>-linux-<arch>/` 下产出：

- `bin/coglink-<kind>`：onefile 产物
- `install.sh`：`ops/packaging/install.sh`
- `config/<kind>.example.yaml`：配置样例
- `manifest.json` / `checksums.txt` / `install.json`：清单三件套
- 同名 `.zip` 与 `.zip.md5`（Python `zipfile`，不依赖主机 `zip`）

**可重复性**：onefile 的字节不保证同一 commit 完全一致（PyInstaller 的自解压头、
C 扩展的构建期路径等），因此包内 `manifest.json` 固定写 `reproducible: false`，
只承诺同名文件与同一份清单。文件字节数、md5 每次构建后重新计算。

用法：

    .venv/bin/python tools/build.py              # 两个产物都打并组装
    .venv/bin/python tools/build.py --only edge  # 只打 edge
    .venv/bin/python tools/build.py --assemble-only  # 跳过 PyInstaller，用 dist/ 已有二进制组装
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import sysconfig
import zipfile
from pathlib import Path
from typing import Final

from coglink import __version__

ROOT: Final = Path(__file__).resolve().parents[1]
SRC: Final = ROOT / "src"
MIGRATIONS: Final = ROOT / "migrations"
DIST: Final = ROOT / "dist"
BUILD: Final = ROOT / "build"
PACKAGING: Final = ROOT / "ops" / "packaging"

#: 产物名 → 作为 PyInstaller 入口的模块文件。
TARGETS: Final[dict[str, str]] = {
    "edge": "src/coglink/edge/__main__.py",
    "client": "src/coglink/client/__main__.py",
}

#: 可组装的包：`admin` 是纯 Skill + HTTP 配置，没有二进制（`12` §6）。
ASSEMBLY_TARGETS: Final[tuple[str, ...]] = ("edge", "client", "admin")

#: client 包内的 MCP 片段模板（安装时由 `coglink-client install-mcp` 重写为真实路径）。
MCP_SOURCE: Final = PACKAGING / "mcp"
#: admin 包的内容根：Skill 目录 + HTTP 连接配置样例，无代码、无 MCP。
ADMIN_SOURCE: Final = PACKAGING / "admin"

#: 产物可执行文件名。edge 对外叫 `coglink-edge`（`12` §一 的交付物命名），
#: 内部 console script 仍是 `coglink-agent`——两者都只是同一个 `main()` 的壳。
BINARY_NAMES: Final[dict[str, str]] = {
    "edge": "coglink-edge",
    "client": "coglink-client",
}

#: 配置样例来源。edge 用打包专用样例（落点已按 `12` §4.4 对齐），
#: client 直接复用 `ops/examples/client.yaml`（落点本就是 `~/.config/coglink/client.yaml`）。
CONFIG_SAMPLES: Final[dict[str, Path]] = {
    "edge": PACKAGING / "edge.example.yaml",
    "client": ROOT / "ops" / "examples" / "client.yaml",
}

#: `12` §4.3 的 next_action 枚举；`install.json` 的 `error_codes` 只能映射到这五个值。
NEXT_ACTION_ENUM: Final[frozenset[str]] = frozenset(
    {"rerun_as_root", "install_glibc", "open_outbound", "retry_later", "abort_contact_vendor"}
)

_ARCH_ALIASES: Final[dict[str, str]] = {
    "x86_64": "x86_64",
    "amd64": "x86_64",
    "aarch64": "aarch64",
    "arm64": "aarch64",
}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def md5_file(path: Path) -> str:
    """`12` §9.6：交付包只用 MD5（32 位小写 hex）。"""
    return hashlib.md5(path.read_bytes()).hexdigest()


def _arch() -> str:
    machine = platform.machine().lower()
    return _ARCH_ALIASES.get(machine, machine or "unknown")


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


def _git_commit_time() -> str:
    """用 commit 时间做 `built_at`：同一 commit 的清单不随口喊「现在」而漂移。"""
    try:
        result = subprocess.run(
            ["git", "show", "-s", "--format=%cI", "HEAD"],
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


def package_dir_name(kind: str) -> str:
    # `12` §6.1：admin 是跨平台目录包，不带 `-linux-<arch>` 后缀。
    if kind == "admin":
        return f"coglink-admin-{__version__}"
    return f"coglink-{kind}-{__version__}-linux-{_arch()}"


def _write_json(path: Path, payload: dict[str, object]) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _relative_files(root: Path) -> list[str]:
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())


def write_checksums(package: Path, files: list[str]) -> Path:
    """`12` §9.4：`md5  文件名`，32 位小写，两空格分隔。"""
    path = package / "checksums.txt"
    lines = [f"{md5_file(package / relative)}  {relative}" for relative in sorted(files)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _service_block(kind: str) -> tuple[dict[str, object] | None, str | None]:
    if kind != "edge":
        return None, None
    return (
        {"name": "coglink-edge.service", "manager": "systemd", "optional": True},
        "coglink-edge.service",
    )


def _install_payload(kind: str, built_at: str, binary_md5: str) -> dict[str, object]:
    service_block, service_name = _service_block(kind)
    platform_block: dict[str, object]
    requires: dict[str, object]
    install: dict[str, object]
    steps: list[dict[str, object]]
    error_codes: dict[str, object]

    if kind == "edge":
        install = {
            "system_prefix": "/opt/coglink-edge",
            "user_prefix": "~/.local/lib/coglink-edge",
            "state_dir": "/var/lib/coglink-edge",
            "config": "/etc/coglink-edge/edge.yaml",
            "service": service_name,
        }
        requires = {"python": False, "root": False, "outbound": ["tcp/443", "tcp/10080"]}
        platform_block = {"os": "linux", "arch": _arch(), "glibc_min": "2.17"}
        steps = [
            {"id": "check", "cmd": "./install.sh --check", "expect": {"ready": True}},
            {"id": "install", "cmd": "./install.sh"},
            {"id": "verify", "cmd": "./install.sh --verify", "expect": {"ok": True}},
            {
                "id": "enroll",
                "cmd": "<prefix>/bin/coglink-edge enroll",
                "expect": {"registered": True},
            },
            {
                "id": "doctor",
                "cmd": "<prefix>/bin/coglink-edge doctor --json",
                "expect": {"status": "ok"},
            },
        ]
        error_codes = {
            "E_EDGE_GLIBC": {
                "next_action": "install_glibc",
                "message": "目标系统 glibc 低于 2.17，需改用其他构建或升级系统",
            },
            "E_EDGE_PERM": {
                "next_action": "rerun_as_root",
                "message": "目标目录不可写，改用 --prefix 指定可写目录",
            },
            "E_EDGE_NET": {
                "next_action": "open_outbound",
                "message": "无法出站访问 center，检查 443/10080",
            },
            "E_EDGE_TOKEN": {
                "next_action": "abort_contact_vendor",
                "message": "内置登记令牌无效、已吊销或超出批次上限——联系供方换包",
            },
            "E_EDGE_ENROLL_RATE": {
                "next_action": "retry_later",
                "message": "登记请求被限流，稍后重试",
            },
            "E_EDGE_ENROLL_CONFLICT": {
                "next_action": "abort_contact_vendor",
                "message": "设备码连续撞码，联系供方重建批次",
            },
            "E_PACKAGE": {
                "next_action": "abort_contact_vendor",
                "message": "包内文件缺失或清单损坏，请重新获取交付包",
            },
            "E_VERIFY": {
                "next_action": "abort_contact_vendor",
                "message": "安装后校验失败，按回执点名的文件排查或重新获取交付包",
            },
        }
    elif kind == "admin":
        install = {
            "system_prefix": "/opt/coglink-admin",
            "user_prefix": "~/.local/share/coglink/admin",
            "state_dir": "~/.local/share/coglink/admin",
            "config": "~/.local/share/coglink/admin/connect/coglink-admin.json",
            "service": None,
        }
        requires = {"python": False, "root": False, "outbound": ["tcp/443"]}
        platform_block = {"os": "linux", "arch": _arch()}
        steps = [
            {"id": "check", "cmd": "./install.sh --check", "expect": {"ready": True}},
            {"id": "install", "cmd": "./install.sh"},
            {"id": "verify", "cmd": "./install.sh --verify", "expect": {"ok": True}},
            {
                "id": "read_skill",
                "cmd": "<prefix>/skills/coglink-admin/SKILL.md",
                "expect": {"exists": True},
            },
        ]
        error_codes = {
            "E_PACKAGE": {
                "next_action": "abort_contact_vendor",
                "message": "包内文件缺失或清单损坏，请重新获取交付包",
            },
            "E_VERIFY": {
                "next_action": "abort_contact_vendor",
                "message": "安装后校验失败，按回执点名的文件排查或重新获取交付包",
            },
        }
    else:
        install = {
            "system_prefix": "/opt/coglink-client",
            "user_prefix": "~/.local/lib/coglink-client",
            "state_dir": "~/.local/state/coglink",
            "config": "~/.config/coglink/client.yaml",
            "service": None,
        }
        requires = {"python": False, "root": False, "outbound": ["tcp/443"]}
        platform_block = {"os": "linux", "arch": _arch()}
        steps = [
            {"id": "check", "cmd": "./install.sh --check", "expect": {"ready": True}},
            {"id": "install", "cmd": "./install.sh"},
            {"id": "verify", "cmd": "./install.sh --verify", "expect": {"ok": True}},
            {
                "id": "doctor",
                "cmd": "<prefix>/bin/coglink-client doctor",
                "expect": {"status": "ok"},
            },
        ]
        error_codes = {
            "E_CLIENT_PERM": {
                "next_action": "rerun_as_root",
                "message": "目标目录不可写，改用 --prefix 指定可写目录",
            },
            "E_CLIENT_CONFIG": {
                "next_action": "retry_later",
                "message": "配置不可读或不可写，修正后重试",
            },
            "E_PACKAGE": {
                "next_action": "abort_contact_vendor",
                "message": "包内文件缺失或清单损坏，请重新获取交付包",
            },
            "E_VERIFY": {
                "next_action": "abort_contact_vendor",
                "message": "安装后校验失败，按回执点名的文件排查或重新获取交付包",
            },
        }

    for code, entry in error_codes.items():
        assert isinstance(entry, dict)
        action = entry["next_action"]
        if action not in NEXT_ACTION_ENUM:
            raise SystemExit(f"{code} 的 next_action 不在 `12` §4.3 枚举内：{action}")

    artifacts: list[dict[str, object]] = []
    if kind != "admin":
        artifacts.append({"path": f"bin/{BINARY_NAMES[kind]}", "md5": binary_md5, "mode": "0755"})

    return {
        "schema": "coglink.pack/v1",
        "kind": kind,
        "version": __version__,
        "built_at": built_at,
        "platform": platform_block,
        "requires": requires,
        "artifacts": artifacts,
        "install": install,
        "service": service_block,
        "steps": steps,
        "verify": {"cmd": "./install.sh --verify", "expect": {"ok": True}},
        "rollback": None,
        "uninstall": None,
        "error_codes": error_codes,
    }


def _copy_tree(source: Path, target: Path) -> list[str]:
    """把一棵只读资源树拷进包，返回相对路径列表（保留可执行位）。"""
    copied: list[str] = []
    for path in sorted(source.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(source)
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, destination)
        copied.append(relative.as_posix())
    return copied


def assemble_package(target: str, binary: Path | None, *, dist: Path | None = None) -> Path:
    """把二进制、安装器、配置样例与三件套组装成一个可解压即装的目录。

    `admin` 没有二进制（纯 Skill + HTTP 连接配置），`binary` 传 `None`。
    """
    kind = target
    if kind not in ASSEMBLY_TARGETS:
        raise SystemExit(f"未知包类型：{kind}")
    install_sh = PACKAGING / "install.sh"
    if not install_sh.is_file():
        raise SystemExit(f"找不到安装器：{install_sh}")

    dist_dir = dist or DIST
    package = dist_dir / package_dir_name(kind)
    if package.exists():
        shutil.rmtree(package)
    package.mkdir(parents=True)

    payload: list[str]
    binary_md5 = ""
    if kind == "admin":
        if not ADMIN_SOURCE.is_dir():
            raise SystemExit(f"找不到 admin 包内容：{ADMIN_SOURCE}")
        payload = _copy_tree(ADMIN_SOURCE, package)
    else:
        binary_name = BINARY_NAMES[kind]
        sample = CONFIG_SAMPLES[kind]
        if binary is None or not binary.is_file():
            raise SystemExit(f"找不到二进制：{binary}")
        if not sample.is_file():
            raise SystemExit(f"找不到配置样例：{sample}")
        payload = []
        (package / "bin").mkdir()
        (package / "config").mkdir()
        bin_target = package / "bin" / binary_name
        shutil.copy2(binary, bin_target)
        bin_target.chmod(0o755)
        payload.append(f"bin/{binary_name}")
        sample_target = package / "config" / f"{kind}.example.yaml"
        shutil.copy2(sample, sample_target)
        sample_target.chmod(0o644)
        payload.append(f"config/{kind}.example.yaml")
        if kind == "client":
            if not MCP_SOURCE.is_dir():
                raise SystemExit(f"找不到 MCP 片段模板：{MCP_SOURCE}")
            payload.extend(
                f"mcp/{relative}" for relative in _copy_tree(MCP_SOURCE, package / "mcp")
            )
        binary_md5 = md5_file(bin_target)

    installer_target = package / "install.sh"
    shutil.copy2(install_sh, installer_target)
    installer_target.chmod(0o755)
    payload.append("install.sh")

    built_at = _git_commit_time()
    _write_json(package / "install.json", _install_payload(kind, built_at, binary_md5))
    payload.append("install.json")

    write_checksums(package, payload)

    manifest_files = payload + ["checksums.txt"]
    manifest = {
        "schema": "coglink.manifest/v1",
        "pack": f"coglink-{kind}",
        "kind": kind,
        "version": __version__,
        "built_at": built_at,
        "platform": {"os": "linux", "arch": _arch()},
        "reproducible": False,
        "build": {
            "commit": _git_commit(),
            "python": sysconfig.get_python_version(),
            "pyinstaller": _pyinstaller_version(),
            "builder": "tools/build.py",
        },
        "files": [
            {
                "path": relative,
                "size": (package / relative).stat().st_size,
                "md5": md5_file(package / relative),
                "mode": f"{stat.S_IMODE((package / relative).stat().st_mode):04o}",
            }
            for relative in sorted(manifest_files)
        ],
    }
    _write_json(package / "manifest.json", manifest)
    _write_zip(package)
    return package


def _write_zip(package: Path) -> tuple[Path, Path]:
    """用标准库打 zip；固定时间戳，非 ASCII 名置 UTF-8 标志位（`12` §二 规约 7）。"""
    archive = package.parent / f"{package.name}.zip"
    if archive.exists():
        archive.unlink()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        for relative in _relative_files(package):
            source = package / relative
            info = zipfile.ZipInfo(relative, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (stat.S_IFREG | stat.S_IMODE(source.stat().st_mode)) << 16
            if any(ord(character) > 127 for character in relative):
                info.flag_bits |= 0x800
            bundle.writestr(info, source.read_bytes())
    sidecar = archive.with_name(f"{archive.name}.md5")
    sidecar.write_text(f"{md5_file(archive)}  {archive.name}\n", encoding="utf-8")
    return archive, sidecar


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
    parser = argparse.ArgumentParser(description="构建 CogLink 的 onefile 产物并组装交付包")
    parser.add_argument(
        "--only",
        choices=sorted(ASSEMBLY_TARGETS),
        action="append",
        help="只构建指定产物（可重复给），默认全部",
    )
    parser.add_argument(
        "--assemble-only",
        action="store_true",
        help="跳过 PyInstaller，用 dist/ 里已有的二进制组装包目录与 zip",
    )
    args = parser.parse_args(argv)

    targets = args.only or list(ASSEMBLY_TARGETS)
    artifacts: list[dict[str, object]] = []

    for target in targets:
        if target == "admin":
            package = assemble_package(target, None)
            print(f"[build] 包目录：{package.relative_to(ROOT)}", flush=True)
            print(
                f"[build] zip：{package.name}.zip + .md5  "
                f"({(package.parent / (package.name + '.zip')).stat().st_size} bytes)",
                flush=True,
            )
            continue
        path = DIST / BINARY_NAMES[target] if args.assemble_only else build_one(target)
        if not path.is_file():
            raise SystemExit(f"找不到已有产物：{path}（先跑一次完整构建）")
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

        package = assemble_package(target, path)
        print(f"[build] 包目录：{package.relative_to(ROOT)}", flush=True)
        print(
            f"[build] zip：{package.name}.zip + .md5  "
            f"({(package.parent / (package.name + '.zip')).stat().st_size} bytes)",
            flush=True,
        )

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

    if not args.assemble_only:
        for target in targets:
            if target == "admin":
                continue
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
