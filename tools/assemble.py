"""P6-05：按 `release.yaml` 把四包装配到 `packs/<包名>/`。

职责边界：
- **包内容清单只来自 `release.yaml`**（include 白名单 / exclude 排除项）；
- 本脚本只负责「从仓库里哪个源文件搬过来」以及生成三件套
  （`install.json` / `checksums.txt` / `manifest.json`）；
- 缺必填项（安装器、清单、二进制、连接配置等）直接非零退出，不静默产出半包。

用法：

    python tools/assemble.py                 # 四包全装（client/edge 用 dist/ 已有二进制）
    python tools/assemble.py --only edge     # 只装一包，可重复给
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path
from typing import Final

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
for _path in (ROOT, SRC):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from coglink.common.licenses import render_notices  # noqa: E402
from tools import release_common as rc  # noqa: E402

PACKAGING: Final = ROOT / "ops" / "packaging"
DOCKER: Final = ROOT / "ops" / "docker"
SYSTEMD: Final = ROOT / "ops" / "systemd"

#: `12` §4.3 的 next_action 枚举；`install.json` 的 `error_codes` 只能映射到这五个值。
NEXT_ACTION_ENUM: Final[frozenset[str]] = frozenset(
    {"rerun_as_root", "install_glibc", "open_outbound", "retry_later", "abort_contact_vendor"}
)


def _require_file(files: dict[str, Path], relative: str, source: Path) -> None:
    if not source.is_file():
        raise SystemExit(f"装配源缺失：{relative} ← {source}")
    files[relative] = source


def _add_tree(files: dict[str, Path], root: Path, prefix: str = "") -> None:
    if not root.is_dir():
        return
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        files[f"{prefix}{relative}"] = path


def _client_sources(binary: Path | None) -> dict[str, Path]:
    files: dict[str, Path] = {}
    _require_file(files, "bin/coglink-client", binary or rc.DIST / "coglink-client")
    _require_file(files, "install.sh", PACKAGING / "install.sh")
    _require_file(files, "config/client.example.yaml", ROOT / "ops" / "examples" / "client.yaml")
    _add_tree(files, PACKAGING / "mcp", "mcp/")
    # P6-06：四个 Skill 与 `_shared/` 一起进 client 包（`12` §3.1 / §8）。
    _add_tree(files, PACKAGING / "skills", "skills/")
    return files


def _edge_sources(binary: Path | None) -> dict[str, Path]:
    files: dict[str, Path] = {}
    _require_file(files, "bin/coglink-edge", binary or rc.DIST / "coglink-edge")
    _require_file(files, "install.sh", PACKAGING / "install.sh")
    _require_file(files, "config/edge.example.yaml", PACKAGING / "edge.example.yaml")
    # edge 也带同一份四个 Skill（`12:728` 要求四包合计含四个 Skill）。
    _add_tree(files, PACKAGING / "skills", "skills/")
    _add_tree(files, PACKAGING / "edge")
    for name in ("coglink-edge.service", "coglink-edge.initd", "install-task.ps1"):
        source = SYSTEMD / name
        if source.is_file():
            files[f"service/{name}"] = source
    return files


def _center_sources() -> dict[str, Path]:
    files: dict[str, Path] = {}
    for name in ("Dockerfile", "compose.yaml", "center.yaml", "README.md", "install.sh"):
        _require_file(files, name, DOCKER / name)
    return files


def _admin_sources() -> dict[str, Path]:
    files: dict[str, Path] = {}
    _add_tree(files, PACKAGING / "admin")
    _require_file(files, "install.sh", PACKAGING / "install.sh")
    return files


def _notices_source() -> Path:
    """把当前环境的依赖清单写成包内 `THIRD-PARTY-NOTICES.md`（同一份数据供 CLI）。"""
    rc.BUILD.mkdir(parents=True, exist_ok=True)
    path = rc.BUILD / "THIRD-PARTY-NOTICES.md"
    path.write_text(render_notices(), encoding="utf-8")
    return path


def _sources(kind: str, binary: Path | None) -> dict[str, Path]:
    if kind == "client":
        files = _client_sources(binary)
    elif kind == "edge":
        files = _edge_sources(binary)
    elif kind == "center":
        files = _center_sources()
    elif kind == "admin":
        files = _admin_sources()
    else:
        raise SystemExit(f"未知包类型：{kind}")
    # 四包都带同一份专有许可证（`12` §二 / R6 注 8）。
    _require_file(files, "LICENSE", ROOT / "LICENSE")
    files["THIRD-PARTY-NOTICES.md"] = _notices_source()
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
        platform_block = {"os": "linux", "arch": rc.arch(), "glibc_min": "2.17"}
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
        requires = {"python": False, "root": False, "outbound": ["tcp/443"]}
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
        platform_block = {"os": "linux", "arch": rc.arch()}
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
        platform_block = {"os": "linux", "arch": rc.arch()}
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

    for code, entry in error_codes.items():
        assert isinstance(entry, dict)
        action = entry["next_action"]
        if action not in NEXT_ACTION_ENUM:
            raise SystemExit(f"{code} 的 next_action 不在 `12` §4.3 枚举内：{action}")

    artifacts: list[dict[str, object]] = []
    if kind in {"client", "edge"}:
        artifacts.append({"path": f"bin/coglink-{kind}", "md5": binary_md5, "mode": "0755"})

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
    required = rc.REQUIRED_COMMON + rc.REQUIRED_BY_KIND.get(kind, ())
    missing = [relative for relative in required if not (package / relative).is_file()]
    if missing:
        raise SystemExit(f"{package.name} 缺少必填项：{', '.join(missing)}")


def _filter_whitelist(
    files: dict[str, Path], spec: rc.PackSpec
) -> tuple[dict[str, Path], list[str]]:
    allowed: dict[str, Path] = {}
    rejected: list[str] = []
    for relative, source in files.items():
        if rc.matches_any(relative, spec.exclude):
            continue
        if not rc.matches_any(relative, spec.include):
            rejected.append(relative)
            continue
        allowed[relative] = source
    if rejected:
        raise SystemExit(
            f"{spec.name} 的装配源不在 include 白名单内：{', '.join(sorted(rejected))}"
        )
    return allowed, rejected


def assemble_pack(
    kind_or_name: str,
    *,
    binary: Path | None = None,
    output_root: Path | None = None,
    release: rc.Release | None = None,
) -> Path:
    """装配一个包，返回 `packs/<包名>/` 路径。"""
    release = release or rc.load_release()
    spec = release.spec(kind_or_name)
    kind = spec.kind
    sources = _sources(kind, binary)
    files, _ = _filter_whitelist(sources, spec)

    root = output_root or rc.PACKS
    root.mkdir(parents=True, exist_ok=True)
    package = root / rc.pack_dir_name(spec, release.version)
    if package.exists():
        shutil.rmtree(package)
    package.mkdir(parents=True)

    _copy_payload(package, files)

    built_at = rc.git_commit_time()
    binary_md5 = rc.md5_file(package / f"bin/coglink-{kind}") if kind in {"client", "edge"} else ""
    install_payload = _install_payload(spec, release.version, built_at, binary_md5)
    rc.write_json(package / "install.json", install_payload)

    payload = sorted(files) + ["install.json"]
    rc.write_checksums(package, payload)

    manifest_files = payload + ["checksums.txt"]
    manifest = {
        "schema": "coglink.manifest/v1",
        "pack": spec.name,
        "kind": kind,
        "version": release.version,
        "built_at": built_at,
        "platform": (
            {"os": "any", "arch": "any"} if kind == "admin" else {"os": "linux", "arch": rc.arch()}
        ),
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
    parser = argparse.ArgumentParser(description="按 release.yaml 装配 CogLink 四包")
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
