"""P6-05：按 `release-v1.yaml` 把四包装配到 `packs/<包名>/`。

职责边界：
- `release-v1.yaml` 定义包内容来源与白名单，Windows edge 另带同目录的控制台版；
- 本脚本只负责展开 `sources`、复制文件以及生成三件套
  （`install.json` / `checksums.txt` / `manifest.json`）；
- 缺必填项（安装器、清单、二进制、连接配置等）或 `sources` 指向不存在的路径时直接
  非零退出，不静默产出半包。

用法：

    python tools/assemble.py                 # 四包全装（client/edge 用 dist/ 已有二进制）
    python tools/assemble.py --only edge     # 只装一包，可重复给
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from dataclasses import replace
from pathlib import Path
from typing import Final

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
for _path in (ROOT, SRC):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from coglink.common.licenses import render_notices  # noqa: E402
from tools import release_common as rc  # noqa: E402

#: `12` §4.3 的 next_action 枚举；`install.json` 的 `error_codes` 只能映射到这五个值。
NEXT_ACTION_ENUM: Final[frozenset[str]] = frozenset(
    {"rerun_as_root", "install_glibc", "open_outbound", "retry_later", "abort_contact_vendor"}
)
EDGE_CONSOLE_NAME: Final = "coglink-edge-console"
MACOS_CLIENT_CONFIG: Final = "client.yaml"


def windows_edge_spec(spec: rc.PackSpec) -> rc.PackSpec:
    """把 Windows 专用的控制台版加入旧版流水线的装配与门禁白名单。"""
    console = f"bin/{EDGE_CONSOLE_NAME}"
    if rc.EXE_SUFFIX and spec.kind == "edge" and console not in spec.include:
        return replace(spec, include=(*spec.include, console))
    return spec


def macos_client_spec(spec: rc.PackSpec, host: str) -> rc.PackSpec:
    """将 v1 macOS client 的配置落在包根，供装配和校验共用。"""
    if spec.kind != "client" or not host.startswith("macos-"):
        return spec
    config = "config/client.yaml"
    sources = tuple(
        replace(entry, dest=MACOS_CLIENT_CONFIG) if entry.dest == config else entry
        for entry in spec.sources
    )
    if sources == spec.sources:
        return spec
    has_other_configs = any(
        entry.dest == "config" or entry.dest.startswith("config/") for entry in sources
    )
    include = tuple(
        pattern for pattern in spec.include
        if pattern != config and (pattern != "config/**" or has_other_configs)
    )
    return replace(spec, sources=sources, include=(*include, MACOS_CLIENT_CONFIG))


def _add_tree(files: dict[str, Path], root: Path, prefix: str = "") -> None:
    if not root.is_dir():
        return
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        files[f"{prefix}{relative}"] = path


def _dest_prefix(dest: str) -> str:
    if dest in {"", "."}:
        return ""
    return dest.rstrip("/") + "/"


def _notices_source() -> Path:
    """把当前环境的依赖清单写成包内 `THIRD-PARTY-NOTICES.md`（同一份数据供 CLI）。"""
    rc.BUILD.mkdir(parents=True, exist_ok=True)
    path = rc.BUILD / "THIRD-PARTY-NOTICES.md"
    ssh_dir = os.environ.get("COGLINK_BUNDLED_SSH_DIR")
    path.write_text(render_notices(ssh_dir=ssh_dir), encoding="utf-8")
    return path


def _resolve_source(entry: rc.SourceSpec) -> Path:
    """把 `release-v1.yaml` 的 `from` 解析成真实路径；越出仓库根直接拒绝。"""
    candidate = (ROOT / entry.source).resolve()
    if candidate != ROOT and ROOT not in candidate.parents:
        raise SystemExit(f"包内容来源越出仓库根：{entry.source}")
    return candidate


def _sources(spec: rc.PackSpec, binary: Path | None) -> dict[str, Path]:
    """展开配置来源，并从同一构建目录取得 Windows edge 控制台版。"""
    files: dict[str, Path] = {}
    binary_dest = f"bin/coglink-{spec.kind}{rc.EXE_SUFFIX}"
    for entry in spec.sources:
        # Windows: `release-v1.yaml` 写 `bin/coglink-client`，包内必须是 `.exe` 才可执行。
        dest = entry.dest
        if rc.EXE_SUFFIX and dest.startswith("bin/coglink-") and not dest.endswith(rc.EXE_SUFFIX):
            dest = dest + rc.EXE_SUFFIX
        if entry.generated == "notices":
            source = _notices_source()
        elif binary is not None and dest == binary_dest:
            source = binary
        else:
            source = _resolve_source(entry)

        if source.is_dir():
            _add_tree(files, source, _dest_prefix(dest))
            continue
        if not source.is_file() and rc.EXE_SUFFIX:
            # Windows: `release-v1.yaml` 写的是 `dist/coglink-client`，实际产物带 `.exe`。
            suffixed = source.with_name(source.name + rc.EXE_SUFFIX)
            if suffixed.is_file():
                source = suffixed
        if not source.is_file():
            raise SystemExit(f"装配源缺失：{entry.dest} ← {entry.source}")
        files[dest] = source
    if rc.EXE_SUFFIX and spec.kind == "edge":
        console_name = f"{EDGE_CONSOLE_NAME}{rc.EXE_SUFFIX}"
        console = files[binary_dest].with_name(console_name)
        if not console.is_file():
            raise SystemExit(f"装配源缺失：{console}")
        files[f"bin/{console_name}"] = console
    return files


def _service_block(kind: str) -> tuple[dict[str, object] | None, str | None]:
    if kind != "edge":
        return None, None
    return (
        {"name": "coglink-edge.service", "manager": "systemd", "optional": True},
        "coglink-edge.service",
    )


def _install_payload(
    spec: rc.PackSpec,
    version: str,
    built_at: str,
    binary_md5: str,
    os_name: str,
) -> dict[str, object]:
    kind = spec.kind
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
        platform_block = {"os": os_name, "arch": rc.arch()}
        if os_name == "linux":
            platform_block["glibc_min"] = "2.17"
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
        }
    elif kind == "admin":
        install = {
            "system_prefix": "/opt/coglink-admin",
            "user_prefix": "~/.local/share/coglink/admin",
            "state_dir": "~/.local/share/coglink/admin",
            "config": "~/.local/share/coglink/admin/connect/coglink-admin.json",
            "service": None,
        }
        requires = {"python": False, "root": False, "outbound": ["tcp/10083"]}
        platform_block = {"os": "any", "arch": "any"}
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
        error_codes = {}
    elif kind == "center":
        install = {
            "system_prefix": "/opt/coglink-center",
            "user_prefix": "~/.local/share/coglink/center",
            "state_dir": "<prefix>/data",
            "config": "<prefix>/center.yaml",
            "service": None,
        }
        requires = {"docker": True, "python": False, "root": False}
        platform_block = {"os": os_name, "arch": rc.arch()}
        steps = [
            {"id": "check", "cmd": "./install.sh --check", "expect": {"ready": True}},
            {"id": "install", "cmd": "./install.sh"},
            {"id": "verify", "cmd": "./install.sh --verify", "expect": {"ok": True}},
        ]
        error_codes = {}
    else:
        install = {
            "system_prefix": "/opt/coglink-client",
            "user_prefix": "~/.local/lib/coglink-client",
            "state_dir": "~/.local/state/coglink",
            "config": "~/.config/coglink/client.yaml",
            "service": None,
        }
        requires = {"python": False, "root": False, "outbound": ["tcp/443"]}
        platform_block = {"os": os_name, "arch": rc.arch()}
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
        }

    if os_name == "macos" and kind == "edge":
        service_block = None
        install = {
            "state_dir": "~/Library/Application Support/CogLink/edge/state",
            "service": None,
        }
        steps = [
            {"id": "run", "cmd": "./bin/coglink-edge run"},
            {"id": "doctor", "cmd": "./bin/coglink-edge doctor --json"},
        ]
        del error_codes["E_EDGE_GLIBC"]
    elif os_name == "macos" and kind == "client":
        install = {"config": MACOS_CLIENT_CONFIG, "service": None}
        steps = [{
            "id": "doctor",
            "cmd": f"./bin/coglink-client doctor --config {MACOS_CLIENT_CONFIG}",
        }]

    for code, entry in error_codes.items():
        assert isinstance(entry, dict)
        action = entry["next_action"]
        if action not in NEXT_ACTION_ENUM:
            raise SystemExit(f"{code} 的 next_action 不在 `12` §4.3 枚举内：{action}")

    artifacts: list[dict[str, object]] = []
    if kind in {"client", "edge"}:
        artifacts.append(
            {"path": f"bin/coglink-{kind}{rc.EXE_SUFFIX}", "md5": binary_md5, "mode": "0755"}
        )

    return {
        "schema": "coglink.pack/v1",
        "kind": kind,
        "version": version,
        "built_at": built_at,
        "platform": platform_block,
        "requires": requires,
        "artifacts": artifacts,
        "install": install,
        "service": service_block,
        "steps": steps,
        "verify": {"cmd": "./install.sh --verify", "expect": {"ok": True}},
        "rollback": None if kind == "center" else "install.sh --rollback",
        "uninstall": None,
        "error_codes": error_codes,
    }


def _copy_payload(package: Path, files: dict[str, Path]) -> None:
    for relative, source in sorted(files.items()):
        destination = package / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        if relative == "install.sh" or relative.startswith("bin/"):
            destination.chmod(0o755)
        else:
            destination.chmod(0o644)


def _check_required(package: Path, kind: str) -> None:
    missing = [relative for relative in required_files(kind) if not (package / relative).is_file()]
    if missing:
        raise SystemExit(f"{package.name} 缺少必填项：{', '.join(missing)}")


def _filter_whitelist(
    files: dict[str, Path], spec: rc.PackSpec
) -> tuple[dict[str, Path], list[str]]:
    allowed: dict[str, Path] = {}
    rejected: list[str] = []
    for relative, source in files.items():
        # `exclude` 命中是「跳过」，不是「越界」——两者必须分开，否则 __pycache__
        # 这类被排除的文件会被当成白名单外的文件报错。
        if rc.matches_any(relative, spec.exclude):
            continue
        if rc.is_allowed(relative, spec):
            allowed[relative] = source
            continue
        rejected.append(relative)
    if rejected:
        raise SystemExit(
            f"{spec.name} 的装配源不在 include 白名单内：{', '.join(sorted(rejected))}"
        )
    return allowed, rejected


#: 只在该平台有意义的安装/启动文件。跨平台打包时按当前平台裁掉对方那套，
#: 免得 Windows 包里躺着一个跑不了的 `install.sh`（R15 现场反馈）。
_PLATFORM_ONLY_FILES: Final[dict[str, tuple[str, ...]]] = {
    "windows": ("install.sh", "start.sh", "start.cmd"),
    "posix": ("start.cmd",),
    "macos": ("install.ps1", "uninstall.ps1", "start.cmd"),
}


def foreign_platform_files(host: str, kind: str) -> tuple[str, ...]:
    os_name = host.partition("-")[0]
    files = _PLATFORM_ONLY_FILES.get(os_name, _PLATFORM_ONLY_FILES["posix"])
    if os_name == "macos" and kind in {"client", "edge"}:
        return (*files, "install.sh")
    return files


def required_files(kind: str) -> tuple[str, ...]:
    drop = foreign_platform_files(rc.host_platform(), kind)
    return rc.REQUIRED_COMMON + tuple(
        path for path in rc.REQUIRED_BY_KIND.get(kind, ()) if path not in drop
    )


def _drop_foreign_platform_files(package: Path, host: str, kind: str) -> None:
    for name in foreign_platform_files(host, kind):
        target = package / name
        if target.is_file():
            target.unlink()
    # 注意：`install.json` **不能删**——它在 `REQUIRED_COMMON` 里，所有包都必须有。
    # 2026-11-21 的 Windows 构建就是因为它被删而报「缺少必填项：install.json」。


def assemble_pack(
    kind_or_name: str,
    *,
    binary: Path | None = None,
    output_root: Path | None = None,
    release: rc.Release | None = None,
) -> Path:
    """装配一个包，返回 `packs/<包名>/` 路径。"""
    release = release or rc.load_release()
    host = rc.host_platform()
    spec = macos_client_spec(windows_edge_spec(release.spec(kind_or_name)), host)
    kind = spec.kind
    sources = _sources(spec, binary)
    files, _ = _filter_whitelist(sources, spec)

    root = output_root or rc.PACKS
    root.mkdir(parents=True, exist_ok=True)
    package = root / rc.pack_dir_name(spec, release.version)
    if package.exists():
        shutil.rmtree(package)
    package.mkdir(parents=True)

    _copy_payload(package, files)

    built_at = rc.git_commit_time()
    binary_md5 = (
        rc.md5_file(package / f"bin/coglink-{kind}{rc.EXE_SUFFIX}")
        if kind in {"client", "edge"}
        else ""
    )
    os_name = host.partition("-")[0]
    install_payload = _install_payload(spec, release.version, built_at, binary_md5, os_name)
    rc.write_json(package / "install.json", install_payload)

    _drop_foreign_platform_files(package, host, kind)
    present = {p.relative_to(package).as_posix() for p in package.rglob("*") if p.is_file()}
    payload = sorted({*files, "install.json"} & present)
    rc.write_checksums(package, payload)

    manifest_files = payload + ["checksums.txt"]
    manifest = {
        "schema": "coglink.manifest/v1",
        "pack": spec.name,
        "kind": kind,
        "version": release.version,
        "built_at": built_at,
        "platform": {"os": "any", "arch": "any"} if kind == "admin" else {
            "os": os_name, "arch": rc.arch(),
        },
        "reproducible": False,
        "build": {
            "commit": rc.git_commit(),
            "python": rc.python_version(),
            "pyinstaller": rc.pyinstaller_version(),
            "builder": "tools/assemble.py",
        },
        "files": [
            {
                "path": relative,
                "size": (package / relative).stat().st_size,
                "md5": rc.md5_file(package / relative),
                "mode": f"{(package / relative).stat().st_mode & 0o777:04o}",
            }
            for relative in sorted(manifest_files)
        ],
    }
    rc.write_json(package / "manifest.json", manifest)
    _check_required(package, kind)
    return package


def assemble_all(
    *,
    kinds: list[str] | tuple[str, ...] | None = None,
    binaries: dict[str, Path] | None = None,
    output_root: Path | None = None,
    release: rc.Release | None = None,
) -> list[Path]:
    release = release or rc.load_release()
    selected = tuple(kinds) if kinds else release.kinds
    results: list[Path] = []
    for kind in selected:
        spec = release.spec(kind)
        binary = (binaries or {}).get(spec.kind)
        results.append(
            assemble_pack(
                spec.kind,
                binary=binary,
                output_root=output_root,
                release=release,
            )
        )
    return results


def main(argv: list[str] | None = None) -> int:
    release = rc.load_release()
    parser = argparse.ArgumentParser(description="按 release-v1.yaml 装配 CogLink 四包")
    parser.add_argument(
        "--only",
        choices=list(release.kinds),
        action="append",
        help="只装配指定包（可重复给），默认四包",
    )
    parser.add_argument(
        "--packs-root",
        type=Path,
        default=rc.PACKS,
        help="装配输出目录（默认 packs/）",
    )
    args = parser.parse_args(argv)

    packages = assemble_all(kinds=args.only, output_root=args.packs_root, release=release)
    for package in packages:
        print(f"[assemble] {package.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
