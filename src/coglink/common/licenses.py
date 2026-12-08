"""离线第三方依赖清单（`12` §二「版权与合规」）。

数据只来自**已安装包的元数据**（标准库 `importlib.metadata`），不读网络、不读
`pyproject.toml`，因此 PyInstaller onefile 里也能用。依赖闭包从 `coglink` 的
`Requires-Dist` 出发；若运行环境里没有 `coglink` 自身的元数据（冻结产物常见），
退回枚举运行时实际带上的全部发行版——两者都只列真实存在的包。
"""

from __future__ import annotations

import importlib.metadata as metadata
import json
import re
from dataclasses import dataclass
from typing import Final

_UNKNOWN: Final = "UNKNOWN"
_REQUIREMENT: Final = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[([^\]]*)\])?")
_EXTRA_MARKER: Final = re.compile(r"""extra\s*==\s*["']([^"']+)["']""")


@dataclass(frozen=True, slots=True)
class LicenseEntry:
    """一条依赖清单记录。"""

    name: str
    version: str
    license: str


def _canonical(name: str) -> str:
    """PEP 503 归一化；不引入 `packaging`。"""
    return re.sub(r"[-_.]+", "-", name).lower()


def _values(message: metadata.PackageMetadata, key: str) -> list[str]:
    """`PackageMetadata.get_all` 的元素在类型上是 `Any`，这里只留字符串。"""
    raw = message.get_all(key) or []
    return [value for value in raw if isinstance(value, str)]


def _field(message: metadata.PackageMetadata, key: str) -> str | None:
    values = _values(message, key)
    return values[0] if values else None


def _license_of(distribution: metadata.Distribution) -> str:
    message = distribution.metadata
    expression = _field(message, "License-Expression")
    if expression and expression.strip():
        return expression.strip()

    declared = _field(message, "License")
    if declared:
        first = declared.strip().splitlines()[0].strip() if declared.strip() else ""
        if first and first.upper() not in {_UNKNOWN, "NONE"} and len(first) <= 60:
            return first

    for classifier in _values(message, "Classifier"):
        if classifier.startswith("License ::"):
            label = classifier.split("::")[-1].strip()
            if label and label.lower() != "other":
                return label

    if declared and declared.strip():
        first = declared.strip().splitlines()[0].strip()
        if first:
            return first[:80]
    return _UNKNOWN


def _all_distributions() -> dict[str, metadata.Distribution]:
    available: dict[str, metadata.Distribution] = {}
    for distribution in metadata.distributions():
        name = _field(distribution.metadata, "Name")
        if not name:
            continue
        available.setdefault(_canonical(name), distribution)
    return available


def _requirement(requirement: str) -> tuple[str, set[str]] | None:
    match = _REQUIREMENT.match(requirement)
    if match is None:
        return None
    extras = {
        _canonical(item.strip()) for item in (match.group(2) or "").split(",") if item.strip()
    }
    return _canonical(match.group(1)), extras


def _marker_extras(requirement: str) -> set[str]:
    """取 marker 里的 `extra == "..."`；这类依赖只在对应 extra 被请求时生效。"""
    if ";" not in requirement:
        return set()
    marker = requirement.split(";", 1)[1]
    return {_canonical(item) for item in _EXTRA_MARKER.findall(marker)}


def _dependency_closure(
    available: dict[str, metadata.Distribution],
) -> dict[str, metadata.Distribution]:
    try:
        declared = metadata.requires("coglink")
    except metadata.PackageNotFoundError:
        return {}

    selected: dict[str, metadata.Distribution] = {}
    requested_extras: dict[str, set[str]] = {}
    pending: list[str] = []
    for item in declared or []:
        parsed = _requirement(item)
        if parsed is None:
            continue
        name, extras = parsed
        requested_extras.setdefault(name, set()).update(extras)
        pending.append(name)

    while pending:
        key = pending.pop()
        if key in selected:
            continue
        distribution = available.get(key)
        if distribution is None:
            continue
        selected[key] = distribution
        requested = requested_extras.get(key, set())
        for item in distribution.requires or []:
            parsed = _requirement(item)
            if parsed is None:
                continue
            name, extras = parsed
            marker_extras = _marker_extras(item)
            if marker_extras and not (marker_extras & requested):
                continue
            if extras:
                requested_extras.setdefault(name, set()).update(extras)
            if name not in selected:
                pending.append(name)
    return selected


def collect_entries() -> list[LicenseEntry]:
    """返回按包名排序的依赖清单。"""
    available = _all_distributions()
    selected = _dependency_closure(available)
    if not selected:
        selected = {key: dist for key, dist in available.items() if key != "coglink"}

    entries: list[LicenseEntry] = []
    for key in sorted(selected):
        distribution = selected[key]
        entries.append(
            LicenseEntry(
                name=_field(distribution.metadata, "Name") or key,
                version=distribution.version or _UNKNOWN,
                license=_license_of(distribution),
            )
        )
    return entries


def render_table(component: str, entries: list[LicenseEntry]) -> str:
    header = ("包名", "版本", "许可证")
    rows = [(entry.name, entry.version, entry.license) for entry in entries]
    widths = [max(len(row[index]) for row in [header, *rows]) for index in range(3)]

    lines = [f"{component} 第三方依赖（共 {len(entries)} 项，来源：已安装包元数据）", ""]
    lines.append("  ".join(cell.ljust(widths[index]) for index, cell in enumerate(header)).rstrip())
    lines.append("  ".join("-" * widths[index] for index in range(3)))
    for row in rows:
        cells = [cell.ljust(widths[index]) for index, cell in enumerate(row)]
        lines.append("  ".join(cells).rstrip())
    return "\n".join(lines)


def render_json(component: str, entries: list[LicenseEntry]) -> str:
    payload = {
        "schema": "coglink.licenses/v1",
        "component": component,
        "packages": [
            {"name": entry.name, "version": entry.version, "license": entry.license}
            for entry in entries
        ],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def render_notices(
    entries: list[LicenseEntry] | None = None, *, ssh_dir: str | None = None,
) -> str:
    """生成 `THIRD-PARTY-NOTICES.md`；构建期与 `licenses` 共用同一份数据。"""
    rows = entries if entries is not None else collect_entries()
    lines = [
        "# 第三方依赖声明",
        "",
        "本文件由构建流程根据已安装包的元数据（`importlib.metadata`）生成，",
        "列出随本包分发的第三方组件及其许可证标识。",
        "",
        "| 包名 | 版本 | 许可证 |",
        "|---|---|---|",
    ]
    for entry in rows:
        name = entry.name.replace("|", r"\|")
        version = entry.version.replace("|", r"\|")
        license_id = entry.license.replace("|", r"\|")
        lines.append(f"| {name} | {version} | {license_id} |")
    if ssh_dir:
        lines.extend([
            "",
            "## 随包分发的非 Python 组件",
            "",
            "- OpenSSH `10.4.0.0p1-Preview`（BSD）。",
            "- OpenSSL/libcrypto（Microsoft 的 Win32-OpenSSH 构建自带）。",
            "",
            f"版本与许可原文见包内 `{ssh_dir}/LICENSE.txt` 和 `{ssh_dir}/NOTICE.txt`。",
        ])
    return "\n".join(lines) + "\n"


def print_licenses(component: str, *, as_json: bool) -> int:
    entries = collect_entries()
    if as_json:
        print(render_json(component, entries))
    else:
        print(render_table(component, entries))
    return 0
