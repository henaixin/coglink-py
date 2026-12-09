"""P6-05：`release-v1.yaml` 的读取、白名单匹配与发布层公共工具。

四个流水线脚本（build / assemble / verify_pack / package）共用这一份定义，
避免「包内容清单」在脚本里再抄一遍。这里不导入 `coglink`，只依赖标准库 + pyyaml，
因此可以在没有安装业务包的环境里单独跑校验。
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import platform
import subprocess
import sys
import sysconfig
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import yaml

ROOT: Final = Path(__file__).resolve().parents[1]
RELEASE_PATH: Final = ROOT / "release-v1.yaml"
#: 跨平台构建时覆盖 `release-v1.yaml` 的 platforms（例如 windows-x86_64）。
BUILD_PLATFORM_ENV: Final = "COGLINK_BUILD_PLATFORM"

PACKS: Final = ROOT / "packs"
DIST: Final = ROOT / "dist"
BUILD: Final = ROOT / "build"

#: 产物名后缀：只有带二进制/平台差异的包才带 `-linux-x86_64`（`12` §一）。
_PLATFORM_SUFFIXED: Final[frozenset[str]] = frozenset({"client", "edge"})

#: Windows 上产物与包内二进制带 `.exe`；其余平台为空串。
EXE_SUFFIX: Final = ".exe" if sys.platform == "win32" else ""

_ARCH_ALIASES: Final[dict[str, str]] = {
    "x86_64": "x86_64",
    "amd64": "x86_64",
    "aarch64": "aarch64",
    "arm64": "aarch64",
}

#: 四包都必须有的结构件；缺一个就说明装配不完整。
#: `install.sh` 不在其中：client 包改为只带 `AGENT-INSTALL.md`（Agent 自装），
#: 需要安装脚本的包在 `REQUIRED_BY_KIND` 里单独声明。
REQUIRED_COMMON: Final[tuple[str, ...]] = (
    "install.json",
    "checksums.txt",
    "manifest.json",
    "LICENSE",
    "THIRD-PARTY-NOTICES.md",
)

#: client 包携带的四个 Skill 与 `_shared/` 文档（`12` §3.1 / §8，R6 注 5 归属）。
#: 只进 client；admin 带自己的 `coglink-admin`，edge / center 不带任何 Skill。
_SKILL_FILES: Final[tuple[str, ...]] = (
    "skills/coglink/SKILL.md",
    "skills/ask/SKILL.md",
    "skills/remote/SKILL.md",
    "skills/remote/references/serial.md",
    "skills/sync-data/SKILL.md",
    "skills/crip/SKILL.md",
    "skills/crip/references/endpoints.md",
    "skills/crip/references/fields.md",
    "skills/crip/references/playbooks.md",
    "skills/crip/references/scenarios.md",
    "skills/_shared/knowledge-flow.md",
    "skills/_shared/remote-flow.md",
    "skills/_shared/sync-flow.md",
)

#: 各包的额外必填项。镜像本身不入包（`12` §5 / R6 注 7）。
REQUIRED_BY_KIND: Final[dict[str, tuple[str, ...]]] = {
    "client": (
        f"bin/coglink-client{EXE_SUFFIX}",
        "AGENT-INSTALL.md",
        "certs/coglink-center-ca.crt",
        "mcp/coglink.mcp.json",
        "mcp/coglink.mcp.toml",
        "mcp/targets.json",
        "mcp/trae-work.snippet.json",
        *_SKILL_FILES,
    ),
    "edge": (
        f"bin/coglink-edge{EXE_SUFFIX}",
        "certs/coglink-center-ca.crt",
        # 安装/启动脚本按平台二选一：装配时裁掉对方那套
        # （见 assemble._drop_foreign_platform_files）
        *(() if sys.platform == "win32" else ("install.sh", "start.sh")),
    ),
    "center": (
        "Dockerfile",
        "compose.yaml",
        "center.yaml",
        "README.md",
        "pyproject.toml",
        "src/coglink/center/__main__.py",
        "src/coglink/common/db.py",
        "migrations/center_forward/0001_v1.sql",
    ),
    "admin": ("connect/coglink-admin.json", "skills/coglink-admin/SKILL.md"),
}


@dataclass(frozen=True, slots=True)
class SourceSpec:
    """`release-v1.yaml` 里的一条「包内容来源」。

    `from` 是仓库内路径（目录会整棵展开），`to` 是包内落点。
    只有 `generated: notices` 是构建期生成物，其余都必须真实存在。
    """

    source: str
    dest: str
    generated: str | None = None


@dataclass(frozen=True, slots=True)
class PackSpec:
    """一个交付包在 `release-v1.yaml` 里的声明。"""

    name: str
    platforms: tuple[str, ...]
    include: tuple[str, ...]
    exclude: tuple[str, ...]
    sources: tuple[SourceSpec, ...]

    @property
    def kind(self) -> str:
        return self.name.removeprefix("coglink-")


@dataclass(frozen=True, slots=True)
class Release:
    version: str
    packs: dict[str, PackSpec]

    def spec(self, kind_or_name: str) -> PackSpec:
        key = kind_or_name if kind_or_name.startswith("coglink-") else f"coglink-{kind_or_name}"
        try:
            return self.packs[key]
        except KeyError as exc:
            raise SystemExit(f"release-v1.yaml 里没有包：{kind_or_name}") from exc

    @property
    def kinds(self) -> tuple[str, ...]:
        return tuple(spec.kind for spec in self.packs.values())


def load_release(path: Path | None = None) -> Release:
    source = path or RELEASE_PATH
    try:
        loaded = yaml.safe_load(source.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SystemExit(f"读不到 release-v1.yaml：{source}（{exc}）") from exc
    if not isinstance(loaded, dict):
        raise SystemExit(f"release-v1.yaml 顶层不是对象：{source}")

    version = loaded.get("version")
    if not isinstance(version, str) or not version:
        raise SystemExit("release-v1.yaml 缺少非空 version")

    raw_packs = loaded.get("packs")
    if not isinstance(raw_packs, dict) or not raw_packs:
        raise SystemExit("release-v1.yaml 缺少 packs 段")

    packs: dict[str, PackSpec] = {}
    for name, raw in raw_packs.items():
        if not isinstance(name, str) or not name.startswith("coglink-"):
            raise SystemExit(f"release-v1.yaml 的包名不规范：{name!r}")
        if not isinstance(raw, dict):
            raise SystemExit(f"release-v1.yaml 的 {name} 不是对象")
        platforms = _string_list(raw.get("platforms"), f"{name}.platforms")
        include = _string_list(raw.get("include"), f"{name}.include")
        exclude = _string_list(raw.get("exclude"), f"{name}.exclude", allow_empty=True)
        sources = _sources_list(raw.get("sources"), f"{name}.sources")
        if not platforms:
            raise SystemExit(f"release-v1.yaml 的 {name}.platforms 不能为空")
        # 跨平台构建：`COGLINK_BUILD_PLATFORM` 覆盖声明，避免构建脚本改 `release-v1.yaml`
        # （PowerShell 5.1 按 ANSI 读写会让中文注释损坏，进而毁掉 YAML）。
        override = os.environ.get(BUILD_PLATFORM_ENV)
        if override:
            platforms = [override]
        packs[name] = PackSpec(
            name=name,
            platforms=tuple(platforms),
            include=tuple(include),
            exclude=tuple(exclude),
            sources=tuple(sources),
        )
    return Release(version=version, packs=packs)


def _sources_list(value: object, label: str) -> list[SourceSpec]:
    """解析 `<pack>.sources`：每项必须有非空 `from` / `to`。"""
    if not isinstance(value, list) or not value:
        raise SystemExit(f"release-v1.yaml 的 {label} 必须是非空列表")
    sources: list[SourceSpec] = []
    for item in value:
        if not isinstance(item, dict):
            raise SystemExit(f"release-v1.yaml 的 {label} 条目必须是对象")
        source = item.get("from")
        dest = item.get("to")
        generated = item.get("generated")
        if not isinstance(source, str) or not source:
            raise SystemExit(f"release-v1.yaml 的 {label} 条目缺少非空 from")
        if not isinstance(dest, str) or not dest:
            raise SystemExit(f"release-v1.yaml 的 {label} 条目缺少非空 to")
        if generated is not None and generated != "notices":
            raise SystemExit(f"release-v1.yaml 的 {label} 不支持 generated={generated!r}")
        sources.append(SourceSpec(source=source, dest=dest, generated=generated))
    return sources


def _string_list(value: object, label: str, *, allow_empty: bool = False) -> list[str]:
    if value is None and allow_empty:
        return []
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise SystemExit(f"release-v1.yaml 的 {label} 必须是字符串列表")
    if not value and not allow_empty:
        raise SystemExit(f"release-v1.yaml 的 {label} 不能为空")
    return list(value)


def matches_any(relative: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(relative, pattern) for pattern in patterns)


def strip_platform_suffix(relative: str) -> str:
    """去掉平台后缀：Windows 包内是 `bin/coglink-client.exe`，`release-v1.yaml` 写的是无后缀名。"""
    if EXE_SUFFIX and relative.endswith(EXE_SUFFIX):
        return relative[: -len(EXE_SUFFIX)]
    return relative


def is_allowed(relative: str, spec: PackSpec) -> bool:
    """`exclude` 优先于 `include`（`12` §9.3 / §9.4 白名单）。

    带平台后缀的文件（Windows 的 `.exe`）按「有后缀」与「无后缀」两种形态各匹配一次，
    否则 `bin/coglink-client.exe` 会被判成白名单外。
    """
    candidates = (relative, strip_platform_suffix(relative))
    if any(matches_any(candidate, spec.exclude) for candidate in candidates):
        return False
    return any(matches_any(candidate, spec.include) for candidate in candidates)


def host_platform() -> str:
    """当前机器的平台标识，如 `windows-x86_64` / `linux-x86_64`。"""
    machine = platform.machine().lower()
    arch = {"amd64": "x86_64", "x86-64": "x86_64", "arm64": "arm64"}.get(machine, machine)
    if sys.platform == "win32":
        return f"windows-{arch}"
    if sys.platform == "linux":
        return f"linux-{arch}"
    raise SystemExit(f"不支持的构建平台：{sys.platform}/{arch}")


def platform_for(spec: PackSpec) -> str:
    """包名里的平台段。

    `client` / `edge` 的产物与本机架构相关，**默认按当前机器命名**（在 Windows 上
    编译就该叫 `windows-x86_64`，不能沿用 `release-v1.yaml` 里的 linux）。
    交叉构建时用 `COGLINK_TARGET_PLATFORM` 显式指定。
    """
    override = os.environ.get("COGLINK_TARGET_PLATFORM", "").strip()
    if override:
        return override
    if spec.kind in _PLATFORM_SUFFIXED:
        return host_platform()
    return spec.platforms[0]


def pack_dir_name(spec: PackSpec, version: str) -> str:
    if spec.kind in _PLATFORM_SUFFIXED:
        return f"{spec.name}-{version}-{platform_for(spec)}"
    return f"{spec.name}-{version}"


def artifact_name(spec: PackSpec, version: str) -> str:
    suffix = ".tar.gz" if spec.kind == "center" else ".zip"
    return f"{pack_dir_name(spec, version)}{suffix}"


def md5_file(path: Path) -> str:
    """`12` §9.6：交付包只用 MD5（32 位小写 hex）。"""
    digest = hashlib.md5()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )


def iter_files(root: Path) -> list[str]:
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())


def write_checksums(package: Path, files: list[str]) -> Path:
    """`12` §9.4：`md5  文件名`，32 位小写，两空格分隔。"""
    path = package / "checksums.txt"
    lines = [f"{md5_file(package / relative)}  {relative}" for relative in sorted(files)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def git_commit() -> str:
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


def git_commit_time() -> str:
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


def pyinstaller_version() -> str:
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


def arch() -> str:
    machine = platform.machine().lower()
    return _ARCH_ALIASES.get(machine, machine or "unknown")


def python_version() -> str:
    return sysconfig.get_python_version()
