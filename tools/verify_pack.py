"""P6-05：`12` §9.4 的静态门禁——对 `packs/` 里的四包做「缺一即失败」检查。

检查项：
- 白名单：包内每个文件都能被 `release-v1.yaml` 的 `include` 匹配，`exclude` 命中即失败；
- 结构：`install.sh` / `install.json` / `checksums.txt` / `manifest.json` 与各包必填项齐全；
- 版本：目录名、`manifest.json`、wheel 元数据、`--version` 输出四处，
  都与 `release-v1.yaml` 的 version 一致；
- 哈希：`checksums.txt` / `manifest.json` / `install.json` 的 md5 都是
  32 位小写 hex，且无 `sha256`；
- 敏感文件：无 `.env` / `*.pem` / 日志 / `__pycache__` / 测试夹具 / state；
- MCP：只有 client 有 `mcp/` 与 `mcpServers`，edge / center / admin 一处都不得出现；
- Skill：client 带四个 Skill + `_shared`，admin 只带 `coglink-admin`；
  edge / center 不得出现 `skills/`；
- 内置 token：只有 edge 允许内置；提供 `COGLINK_EDGE_TOKEN` 时对全部文本文件做零命中扫描；
- `install.json` 的 `error_codes` ⊆ 已登记码表，`next_action` 在枚举内。

输出：JSON 报告（默认 `packs/verify-report.json`）+ 非零退出码。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Final, TextIO

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import release_common as rc  # noqa: E402

#: `12` §4.4 已登记的错误码（edge 六条 + client 权限一条）。
REGISTERED_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {
        "E_EDGE_GLIBC",
        "E_EDGE_PERM",
        "E_EDGE_NET",
        "E_EDGE_TOKEN",
        "E_EDGE_ENROLL_RATE",
        "E_EDGE_ENROLL_CONFLICT",
        "E_CLIENT_PERM",
    }
)

NEXT_ACTIONS: Final[frozenset[str]] = frozenset(
    {"rerun_as_root", "install_glibc", "open_outbound", "retry_later", "abort_contact_vendor"}
)

MD5_LINE = re.compile(r"^([0-9a-f]{32})  (\S.*)$")
MD5_HEX = re.compile(r"^[0-9a-f]{32}$")
TEXT_SUFFIXES: Final[frozenset[str]] = frozenset(
    {".json", ".yaml", ".yml", ".sh", ".md", ".txt", ".toml", ".py", ".cfg", ".ini"}
)
EDGE_TOKEN_ASSIGNMENT = re.compile(
    r"""(?i)edge[_-]token["']?\s*[:=]\s*["']?([A-Za-z0-9][A-Za-z0-9_.-]{7,})"""
)

#: 各包允许的 `skills/` 子目录（R6 注 5）：五个 Skill 只给 client，admin 只带自己的。
SKILLS_BY_KIND: Final[dict[str, tuple[str, ...]]] = {
    "client": ("coglink", "ask", "crip", "remote", "sync-data", "_shared"),
    "admin": ("coglink-admin",),
    "edge": (),
    "center": (),
}
SHARED_SKILL_DOCS: Final[tuple[str, ...]] = (
    "knowledge-flow.md",
    "remote-flow.md",
    "sync-flow.md",
)


@dataclass(slots=True)
class Check:
    pack: str
    id: str
    status: str
    detail: str

    @property
    def ok(self) -> bool:
        """只有 `passed` 才算 ok；`skipped` 明确不计为通过。"""
        return self.status == "passed"

    def as_dict(self) -> dict[str, object]:
        return {
            "pack": self.pack,
            "id": self.id,
            "status": self.status,
            "ok": self.ok,
            "detail": self.detail,
        }


class Report:
    def __init__(self, *, version: str) -> None:
        self.version = version
        self.checks: list[Check] = []
        self.packages: dict[str, list[Check]] = {}

    def add(self, pack: str, check_id: str, ok: bool | str, detail: str) -> None:
        if isinstance(ok, bool):
            status = "passed" if ok else "failed"
        else:
            if ok not in {"passed", "failed", "skipped"}:
                raise ValueError(f"未知检查状态：{ok}")
            status = ok
        item = Check(pack=pack, id=check_id, status=status, detail=detail)
        self.checks.append(item)
        self.packages.setdefault(pack, []).append(item)

    @property
    def failed(self) -> int:
        return sum(1 for item in self.checks if item.status == "failed")

    @property
    def skipped(self) -> int:
        return sum(1 for item in self.checks if item.status == "skipped")

    @property
    def ok(self) -> bool:
        """门禁通过 = 没有 failed。`skipped` 单独计数并显式告警，不混入 passed。"""
        return self.failed == 0

    @property
    def fully_passed(self) -> bool:
        return all(item.status == "passed" for item in self.checks)

    def package_ok(self, pack: str) -> bool:
        return all(item.status != "failed" for item in self.packages.get(pack, []))

    def payload(self) -> dict[str, object]:
        passed = sum(1 for item in self.checks if item.status == "passed")
        return {
            "schema": "coglink.verify-pack/v1",
            "version": self.version,
            "ok": self.ok,
            "full": self.fully_passed,
            "summary": {
                "total": len(self.checks),
                "passed": passed,
                "failed": self.failed,
                "skipped": self.skipped,
            },
            "packages": {
                pack: {
                    "ok": self.package_ok(pack),
                    "checks": [item.as_dict() for item in items],
                }
                for pack, items in self.packages.items()
            },
            "checks": [item.as_dict() for item in self.checks],
        }


def _read_json(path: Path) -> dict[str, object]:
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError(f"{path} 顶层不是对象")
    return {str(key): value for key, value in loaded.items()}


def _text_files(pack_dir: Path) -> list[Path]:
    return [
        path
        for path in pack_dir.rglob("*")
        if path.is_file() and path.suffix.lower() in TEXT_SUFFIXES
    ]


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _check_required(pack_dir: Path, spec: rc.PackSpec, report: Report) -> None:
    required = rc.REQUIRED_COMMON + rc.REQUIRED_BY_KIND.get(spec.kind, ())
    missing = [relative for relative in required if not (pack_dir / relative).is_file()]
    report.add(
        spec.kind,
        "required",
        not missing,
        "齐全" if not missing else f"缺少：{', '.join(missing)}",
    )


def _check_whitelist(pack_dir: Path, spec: rc.PackSpec, report: Report) -> None:
    extras = [relative for relative in rc.iter_files(pack_dir) if not rc.is_allowed(relative, spec)]
    report.add(
        spec.kind,
        "whitelist",
        not extras,
        f"白名单外文件 {len(extras)} 个" + (f"：{', '.join(extras)}" if extras else ""),
    )


def _check_manifest_and_checksums(
    pack_dir: Path, spec: rc.PackSpec, report: Report, actual: set[str]
) -> None:
    manifest_path = pack_dir / "manifest.json"
    try:
        manifest = _read_json(manifest_path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        report.add(spec.kind, "manifest", False, f"manifest.json 不可读：{exc}")
        report.add(spec.kind, "checksums", False, "前置 manifest 不可读")
        return

    problems: list[str] = []
    if manifest.get("schema") != "coglink.manifest/v1":
        problems.append(f"schema={manifest.get('schema')!r}")
    if manifest.get("pack") != spec.name:
        problems.append(f"pack={manifest.get('pack')!r}")
    if manifest.get("kind") != spec.kind:
        problems.append(f"kind={manifest.get('kind')!r}")
    if manifest.get("version") != report.version:
        problems.append(f"version={manifest.get('version')!r}")
    if manifest.get("reproducible") is not False:
        problems.append("reproducible 必须为 false")

    files = manifest.get("files")
    listed: dict[str, dict[str, object]] = {}
    if not isinstance(files, list):
        problems.append("files 不是列表")
    else:
        for entry in files:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                problems.append("files 条目格式不对")
                continue
            listed[str(entry["path"])] = {str(key): value for key, value in entry.items()}

    expected = actual - {"manifest.json"}
    if set(listed) != expected:
        extra = sorted(set(listed) - expected)
        missing = sorted(expected - set(listed))
        problems.append(f"清单与文件不一致：多 {extra} 缺 {missing}")
    for relative, entry in listed.items():
        target = pack_dir / relative
        if not target.is_file():
            continue
        if entry.get("size") != target.stat().st_size:
            problems.append(f"{relative} size 不符")
        if entry.get("md5") != rc.md5_file(target):
            problems.append(f"{relative} md5 不符")
        md5_value = entry.get("md5")
        if not isinstance(md5_value, str) or not MD5_HEX.fullmatch(md5_value):
            problems.append(f"{relative} md5 不是 32 位小写 hex")

    if "sha256" in _read_text(manifest_path).lower():
        problems.append("manifest.json 出现 sha256")
    report.add(
        spec.kind,
        "manifest",
        not problems,
        "一致" if not problems else "；".join(problems[:8]),
    )

    checksums_path = pack_dir / "checksums.txt"
    try:
        lines = checksums_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        report.add(spec.kind, "checksums", False, f"checksums.txt 不可读：{exc}")
        return
    checksum_problems: list[str] = []
    sums: dict[str, str] = {}
    for line in lines:
        if not line:
            continue
        match = MD5_LINE.fullmatch(line)
        if match is None:
            checksum_problems.append(f"格式不对：{line!r}")
            continue
        digest, relative = match.groups()
        sums[relative] = digest
        target = pack_dir / relative
        if not target.is_file():
            checksum_problems.append(f"缺文件：{relative}")
        elif rc.md5_file(target) != digest:
            checksum_problems.append(f"md5 不符：{relative}")
    expected_sums = expected - {"checksums.txt"}
    if set(sums) != expected_sums:
        extra = sorted(set(sums) - expected_sums)
        missing = sorted(expected_sums - set(sums))
        checksum_problems.append(f"覆盖不一致：多 {extra} 缺 {missing}")
    if "sha256" in checksums_path.read_text(encoding="utf-8").lower():
        checksum_problems.append("出现 sha256")
    report.add(
        spec.kind,
        "checksums",
        not checksum_problems,
        f"{len(sums)} 行" if not checksum_problems else "；".join(checksum_problems[:8]),
    )


def _check_install_json(pack_dir: Path, spec: rc.PackSpec, report: Report) -> None:
    try:
        install = _read_json(pack_dir / "install.json")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        report.add(spec.kind, "install_json", False, f"install.json 不可读：{exc}")
        return

    problems: list[str] = []
    if install.get("schema") != "coglink.pack/v1":
        problems.append(f"schema={install.get('schema')!r}")
    if install.get("kind") != spec.kind:
        problems.append(f"kind={install.get('kind')!r}")
    if install.get("version") != report.version:
        problems.append(f"version={install.get('version')!r}")

    artifacts = install.get("artifacts")
    if isinstance(artifacts, list):
        for artifact in artifacts:
            if not isinstance(artifact, dict):
                problems.append("artifacts 条目格式不对")
                continue
            relative = artifact.get("path")
            digest = artifact.get("md5")
            if not isinstance(relative, str) or not isinstance(digest, str):
                problems.append("artifacts 缺 path/md5")
                continue
            target = pack_dir / relative
            if not target.is_file():
                problems.append(f"artifacts 缺文件：{relative}")
            elif rc.md5_file(target) != digest:
                problems.append(f"artifacts md5 不符：{relative}")

    error_codes = install.get("error_codes")
    if not isinstance(error_codes, dict):
        problems.append("error_codes 不是对象")
    else:
        unknown = sorted(set(error_codes) - REGISTERED_ERROR_CODES)
        if unknown:
            problems.append(f"未登记错误码：{unknown}")
        for code, entry in error_codes.items():
            if not isinstance(entry, dict):
                problems.append(f"{code} 条目不是对象")
                continue
            if entry.get("next_action") not in NEXT_ACTIONS:
                problems.append(f"{code} next_action 不在枚举内")
            if not isinstance(entry.get("message"), str) or not entry["message"]:
                problems.append(f"{code} 缺少 message")

    report.add(
        spec.kind,
        "install_json",
        not problems,
        "一致" if not problems else "；".join(problems[:8]),
    )


def _wheel_version(path: Path) -> str | None:
    try:
        with zipfile.ZipFile(path) as bundle:
            for name in bundle.namelist():
                if name.endswith(".dist-info/METADATA"):
                    for line in bundle.read(name).decode("utf-8", "replace").splitlines():
                        if line.startswith("Version:"):
                            return line.split(":", 1)[1].strip()
    except (OSError, zipfile.BadZipFile):
        return None
    return None


def _check_versions(pack_dir: Path, spec: rc.PackSpec, report: Report) -> None:
    expected_name = rc.pack_dir_name(spec, report.version)
    problems: list[str] = []
    if pack_dir.name != expected_name:
        problems.append(f"目录名 {pack_dir.name!r} != {expected_name!r}")

    for wheel in sorted(pack_dir.rglob("*.whl")):
        version = _wheel_version(wheel)
        if version != report.version:
            problems.append(f"wheel {wheel.name} 版本 {version!r}")

    binary = pack_dir / "bin" / f"coglink-{spec.kind}{rc.EXE_SUFFIX}"
    if binary.is_file():
        env = {key: value for key, value in os.environ.items() if not key.startswith("COGLINK_")}
        try:
            result = subprocess.run(
                [str(binary), "--version"],
                cwd=pack_dir,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            problems.append(f"--version 执行失败：{exc}")
        else:
            output = result.stdout.strip()
            if result.returncode != 0 or output != report.version:
                problems.append(
                    f"--version exit={result.returncode} output={output!r}"
                    f" stderr={(result.stderr or '').strip()[:300]!r}"
                    f" 期望={report.version!r}"
                )
        detail_suffix = f"；--version={report.version}"
    else:
        detail_suffix = "；无二进制（跳过 --version）"

    report.add(
        spec.kind,
        "version",
        not problems,
        ("一致" if not problems else "；".join(problems[:8])) + detail_suffix,
    )


def _check_sensitive_files(pack_dir: Path, spec: rc.PackSpec, report: Report) -> None:
    bad: list[str] = []
    for relative in rc.iter_files(pack_dir):
        path = Path(relative)
        parts = path.parts
        name = path.name
        suffix = path.suffix.lower()
        if (
            name == ".env"
            or suffix == ".pem"
            or "__pycache__" in parts
            or suffix == ".pyc"
            or suffix in {".log", ".jsonl"}
            or any(part in {"tests", "fixtures"} for part in parts)
            or "state" in parts
            or name in {"device.json", "install_id"}
        ):
            bad.append(relative)
    report.add(
        spec.kind,
        "sensitive",
        not bad,
        "无敏感文件" if not bad else f"命中 {len(bad)} 个：{', '.join(bad[:10])}",
    )


def _check_mcp(pack_dir: Path, spec: rc.PackSpec, report: Report) -> None:
    if spec.kind == "client":
        mcp_dir = pack_dir / "mcp"
        problems: list[str] = []
        if not mcp_dir.is_dir():
            problems.append("缺 mcp/ 目录")
        else:
            found_servers = False
            for path in sorted(mcp_dir.glob("*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    problems.append(f"{path.name} 无法解析：{exc}")
                    continue
                if not isinstance(data, dict) or "mcpServers" not in data:
                    continue
                found_servers = True
                servers = data.get("mcpServers")
                if not isinstance(servers, dict):
                    problems.append(f"{path.name} mcpServers 不是对象")
                    continue
                for name, entry in servers.items():
                    if not isinstance(entry, dict):
                        problems.append(f"{path.name}/{name} 条目格式不对")
                        continue
                    command = entry.get("command")
                    if not isinstance(command, str) or not command.startswith("/"):
                        problems.append(f"{path.name}/{name} command 不是绝对路径")
                    elif " " in command:
                        problems.append(f"{path.name}/{name} command 含空格")
            if not found_servers:
                problems.append("mcp/*.json 里没有 mcpServers 条目")
        report.add(
            spec.kind,
            "mcp",
            not problems,
            "仅 client 有 MCP 片段" if not problems else "；".join(problems[:8]),
        )
        return

    hits: list[str] = []
    for relative in rc.iter_files(pack_dir):
        parts = Path(relative).parts
        if "mcp" in parts:
            hits.append(relative)
    for path in _text_files(pack_dir):
        if "mcpServers" in _read_text(path):
            hits.append(path.relative_to(pack_dir).as_posix())
    report.add(
        spec.kind,
        "mcp",
        not hits,
        "无 MCP 痕迹" if not hits else f"命中：{', '.join(sorted(set(hits))[:10])}",
    )


def _check_skills(pack_dir: Path, spec: rc.PackSpec, report: Report) -> None:
    expected = SKILLS_BY_KIND.get(spec.kind, ())
    hits = [
        path.relative_to(pack_dir).as_posix()
        for path in pack_dir.rglob("*")
        if "skills" in path.relative_to(pack_dir).parts
    ]
    if not expected:
        report.add(
            spec.kind,
            "skills",
            not hits,
            "无 skills/" if not hits else f"不该带 skills/：{', '.join(hits[:8])}",
        )
        return

    problems: list[str] = []
    skills = pack_dir / "skills"
    if not skills.is_dir():
        problems.append("缺 skills/ 目录")
    else:
        actual = sorted(path.name for path in skills.iterdir() if path.is_dir())
        if actual != sorted(expected):
            problems.append(f"skills 目录为 {actual}，期望 {list(expected)}")
        for name in expected:
            if name == "_shared":
                missing = [doc for doc in SHARED_SKILL_DOCS if not (skills / name / doc).is_file()]
            else:
                missing = [] if (skills / name / "SKILL.md").is_file() else ["SKILL.md"]
            if missing:
                problems.append(f"skills/{name} 缺 {', '.join(missing)}")
    report.add(
        spec.kind,
        "skills",
        not problems,
        "落点正确" if not problems else "；".join(problems[:8]),
    )


def _check_declared(pack_dir: Path, spec: rc.PackSpec, report: Report) -> None:
    """R6-01：`release-v1.yaml` 里声明的 include 项必须在包里有落点。

    白名单只能证明「包里没有多余文件」，不能证明「声明的东西真的进包」。
    这一条把后者补上：`service/**` 这类只写在 yaml、装配器却静默跳过的声明会点名失败。
    """
    actual = [rc.strip_platform_suffix(relative) for relative in rc.iter_files(pack_dir)]
    # 平台专属的安装/启动脚本按当前平台裁掉对方那套，不算「缺失」。
    foreign = {"windows": {"install.sh", "start.sh", "start.cmd"}, "posix": {"start.cmd"}}[
        "windows" if rc.host_platform().startswith("windows") else "posix"
    ]
    missing = [
        pattern
        for pattern in spec.include
        if pattern not in foreign
        and not any(rc.matches_any(relative, (pattern,)) for relative in actual)
    ]
    report.add(
        spec.kind,
        "declared",
        not missing,
        "声明项均已落包" if not missing else f"声明了但包里没有：{', '.join(missing)}",
    )


def _check_center_context(pack_dir: Path, spec: rc.PackSpec, report: Report) -> None:
    """R6-02：center 包自包含——构建上下文不越出包根、不引用开发机绝对路径。"""
    if spec.kind != "center":
        return

    problems: list[str] = []
    for name in ("Dockerfile", "compose.yaml", "README.md"):
        text = _read_text(pack_dir / name)
        if "/home/" in text:
            problems.append(f"{name} 含 /home/ 绝对路径")
        if name != "README.md" and "../" in text:
            problems.append(f"{name} 含 ../ 越界引用")

    compose_path = pack_dir / "compose.yaml"
    try:
        compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        problems.append(f"compose.yaml 不可解析：{exc}")
        compose = None
    if isinstance(compose, dict):
        services = compose.get("services")
        center = services.get("center") if isinstance(services, dict) else None
        build = center.get("build") if isinstance(center, dict) else None
        if not isinstance(build, dict):
            problems.append("compose.yaml 缺少 services.center.build")
        else:
            if build.get("context") != ".":
                problems.append(f"build.context={build.get('context')!r}，应为 '.'")
            if build.get("dockerfile") != "Dockerfile":
                problems.append(f"build.dockerfile={build.get('dockerfile')!r}，应为 'Dockerfile'")

    for raw in _read_text(pack_dir / "Dockerfile").splitlines():
        line = raw.strip()
        if not line.upper().startswith("COPY "):
            continue
        parts = [part for part in line.split()[1:] if not part.startswith("--")]
        if len(parts) < 2:
            continue
        for source in parts[:-1]:
            if not (pack_dir / source).exists():
                problems.append(f"Dockerfile COPY 源不在包内：{source}")

    report.add(
        spec.kind,
        "center_context",
        not problems,
        "构建上下文自包含" if not problems else "；".join(problems[:8]),
    )


def _binary_contains(path: Path, needle: bytes) -> bool:
    """二进制里是否含 `needle`。

    onefile 的内置资源被 PyInstaller 压缩进 CArchive，裸字节 grep 找不到，
    所以先看原始字节，再解归档逐个成员比对（构建期有 PyInstaller 可用）。
    """
    data = path.read_bytes()
    if needle in data:
        return True
    try:
        from PyInstaller.archive.readers import CArchiveReader
    except Exception:  # noqa: BLE001 - 没有 PyInstaller 时只能按裸字节判
        return False
    try:
        reader = CArchiveReader(str(path))
        for name in reader.toc:
            try:
                entry = reader.extract(name)
            except Exception:  # noqa: BLE001 - 单个成员解不开不该中断
                continue
            if isinstance(entry, bytes) and needle in entry:
                return True
    except Exception:  # noqa: BLE001 - 不是 onefile 就退回裸字节结论
        return False
    return False


def _check_edge_token(
    pack_dir: Path,
    spec: rc.PackSpec,
    report: Report,
    edge_token: str | None,
) -> None:
    if spec.kind != "edge":
        if not edge_token:
            report.add(
                spec.kind,
                "edge_token",
                "skipped",
                "未提供 COGLINK_EDGE_TOKEN，无法扫描是否混入 token（本轮未验证）",
            )
            return
        needle = edge_token.encode("utf-8")
        hits = [
            path.relative_to(pack_dir).as_posix()
            for path in pack_dir.rglob("*")
            if path.is_file() and needle in path.read_bytes()
        ]
        report.add(
            spec.kind,
            "edge_token",
            not hits,
            "不含内置 token" if not hits else f"命中 token：{', '.join(hits[:10])}",
        )
        return

    text_hits: list[str] = []
    for path in _text_files(pack_dir):
        text = _read_text(path)
        if edge_token and edge_token in text:
            text_hits.append(path.relative_to(pack_dir).as_posix())
        match = EDGE_TOKEN_ASSIGNMENT.search(text)
        if match is not None:
            text_hits.append(f"{path.relative_to(pack_dir).as_posix()}（{match.group(0)[:40]}）")

    problems: list[str] = []
    if text_hits:
        problems.append(f"文本面命中 token：{', '.join(text_hits[:8])}")
    binary = pack_dir / "bin" / f"coglink-edge{rc.EXE_SUFFIX}"
    if edge_token:
        if not binary.is_file():
            problems.append("缺 edge 二进制，无法确认 token 注入")
        elif not _binary_contains(binary, edge_token.encode("utf-8")):
            problems.append("二进制里没有找到内置 token")

    if problems:
        report.add(spec.kind, "edge_token", "failed", "；".join(problems[:8]))
    elif not edge_token:
        report.add(
            spec.kind,
            "edge_token",
            "skipped",
            "未提供 COGLINK_EDGE_TOKEN，二进制注入与文本面均未验证（本轮未验证）",
        )
    else:
        report.add(spec.kind, "edge_token", "passed", "令牌只在二进制")


def verify(
    packs_root: Path | None = None,
    *,
    kinds: list[str] | tuple[str, ...] | None = None,
    release: rc.Release | None = None,
    edge_token: str | None = None,
) -> Report:
    release = release or rc.load_release()
    root = packs_root or rc.PACKS
    selected = tuple(kinds) if kinds else release.kinds
    report = Report(version=release.version)

    for kind in selected:
        spec = release.spec(kind)
        pack_dir = root / rc.pack_dir_name(spec, release.version)
        if not pack_dir.is_dir():
            report.add(spec.kind, "discover", False, f"找不到包目录：{pack_dir}")
            continue
        report.add(spec.kind, "discover", True, str(pack_dir))
        actual = set(rc.iter_files(pack_dir))
        _check_required(pack_dir, spec, report)
        _check_declared(pack_dir, spec, report)
        _check_whitelist(pack_dir, spec, report)
        _check_manifest_and_checksums(pack_dir, spec, report, actual)
        _check_install_json(pack_dir, spec, report)
        _check_versions(pack_dir, spec, report)
        _check_sensitive_files(pack_dir, spec, report)
        _check_mcp(pack_dir, spec, report)
        _check_skills(pack_dir, spec, report)
        _check_center_context(pack_dir, spec, report)
        _check_edge_token(pack_dir, spec, report, edge_token)
    return report


def _print_summary(report: Report, json_path: str, *, file: TextIO = sys.stdout) -> None:
    print("CogLink 四包静态门禁（P6-05）", file=file)
    for pack, items in report.packages.items():
        print(f"\n[{pack}]", file=file)
        for item in items:
            status = {"passed": "ok  ", "failed": "FAIL", "skipped": "SKIP"}[item.status]
            detail = " ".join(item.detail.split())
            print(f"  [{status}] {item.id:<14} {detail}", file=file)
    passed = sum(1 for item in report.checks if item.status == "passed")
    verdict = "PASS" if report.ok else "FAIL"
    suffix = ""
    if report.skipped:
        suffix = f"，{report.skipped} skipped（不计为 ok）"
    print(f"\nJSON: {json_path}", file=file)
    print(
        f"RESULT: {verdict}  {passed}/{len(report.checks)} checks passed"
        f"，{report.failed} failed{suffix}",
        file=file,
    )
    if report.skipped:
        print(
            f"WARNING: {report.skipped} 项未验证（skipped）。"
            "设置 COGLINK_EDGE_TOKEN 后重跑，才能确认 edge token 门禁成立。",
            file=file,
        )


def main(argv: list[str] | None = None) -> int:
    release = rc.load_release()
    parser = argparse.ArgumentParser(description="校验 packs/ 下四包的静态门禁")
    parser.add_argument(
        "--packs-root",
        type=Path,
        default=rc.PACKS,
        help="包目录根（默认 packs/）",
    )
    parser.add_argument(
        "--json",
        dest="json_path",
        default=None,
        help="JSON 报告路径（默认 <packs-root>/verify-report.json；'-' 表示 stdout）",
    )
    parser.add_argument(
        "--only",
        choices=list(release.kinds),
        action="append",
        help="只校验指定包（可重复给），默认四包",
    )
    parser.add_argument(
        "--edge-token",
        default=None,
        help="构建期注入的 edge 令牌；默认读 COGLINK_EDGE_TOKEN",
    )
    args = parser.parse_args(argv)

    packs_root = args.packs_root
    json_path = args.json_path or str(packs_root / "verify-report.json")
    token = args.edge_token or os.environ.get("COGLINK_EDGE_TOKEN") or None
    report = verify(packs_root, kinds=args.only, release=release, edge_token=token)

    payload = report.payload()
    if json_path == "-":
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        _print_summary(report, "stdout", file=sys.stderr)
    else:
        path = Path(json_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _print_summary(report, str(path))
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
