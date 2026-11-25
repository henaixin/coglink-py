#!/usr/bin/env python3
"""Lint the client Skill tool contract across entries, references, and shared docs."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Final

import yaml

ROOT: Final = Path(__file__).resolve().parents[1]
DEFAULT_SKILLS_ROOT: Final = ROOT / "ops" / "packaging" / "skills"
MAX_SKILL_LINES: Final = 120

KB_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "kb_search",
        "kb_outline",
        "kb_read",
        "kb_backlinks",
        "kb_status",
        "kb_extract",
        "kb_reindex",
    }
)
LJB_TOOLS: Final[frozenset[str]] = frozenset(
    {"ljb_devices", "ljb_connect", "ljb_call", "ljb_session", "ljb_disconnect"}
)
SYNC_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "sync_status",
        "sync_submit",
        "sync_download",
        "sync_list_submissions",
        "sync_get_submission",
    }
)
ALL_TOOLS: Final[frozenset[str]] = KB_TOOLS | LJB_TOOLS | SYNC_TOOLS
ACTIONS: Final[frozenset[str]] = frozenset(
    {
        "tcp_probe",
        "exec",
        "ssh_exec",
        "http_request",
        "crip_scan",
        "crip_call",
        "serial_exec",
    }
)
SKILL_NAMES: Final[tuple[str, ...]] = (
    "coglink",
    "ask",
    "remote",
    "crip",
    "sync-data",
)
COGLINK_SKILL: Final = Path("coglink") / "SKILL.md"
COGLINK_CRIP_HANDOFF: Final = Path("coglink") / "references" / "crip-handoff.md"
CRIP_ACTIONS: Final[frozenset[str]] = frozenset({"crip_scan", "crip_call"})
CRIP_ENDPOINT_MARKERS: Final[tuple[str, ...]] = ("/usm/", "/vam/")

_FRONTMATTER_RE: Final = re.compile(r"\A---\r?\n(?P<body>.*?)\r?\n---\r?\n", re.DOTALL)
_BACKTICK_RE: Final = re.compile(r"`([^`\n]+)`")
_TOOL_RE: Final = re.compile(r"(?<![A-Za-z0-9_])((?:kb|ljb|sync)_[a-z0-9_]+)")
_ACTION_CALL_RE: Final = re.compile(
    r"""ljb_call\s*\(\s*action\s*=\s*["']([^"']+)["']"""
)
_SIMPLE_NAME_RE: Final = re.compile(r"[A-Za-z0-9_]+")
_STALE_COUNTS: Final = ("四个", "四项", "五个", "五项", "六个", "六项")
_NEGATIONS: Final = (
    "不要",
    "不得",
    "禁止",
    "无需",
    "不再",
    "不需要",
    "别再",
    "别调",
    "别执行",
)


def _label(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _line_count(text: str) -> int:
    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


def _check_frontmatter(label: str, path: Path, text: str, errors: list[str]) -> None:
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        errors.append(f"{label}:1: missing YAML frontmatter")
        return
    try:
        data = yaml.safe_load(match.group("body"))
    except yaml.YAMLError as exc:
        errors.append(f"{label}:1: invalid YAML frontmatter ({exc})")
        return
    if not isinstance(data, dict):
        errors.append(f"{label}:1: frontmatter must be a mapping")
        return
    name = data.get("name")
    name_line = next(
        (
            number
            for number, line in enumerate(text.splitlines(), 1)
            if line.startswith("name:")
        ),
        1,
    )
    if not isinstance(name, str) or not name.strip():
        errors.append(f"{label}:{name_line}: frontmatter name must be a non-empty string")
        return
    if name != path.parent.name:
        errors.append(
            f"{label}:{name_line}: frontmatter name {name!r} "
            f"does not match directory {path.parent.name!r}"
        )


def _check_skill_line_limit(label: str, text: str, errors: list[str]) -> None:
    count = _line_count(text)
    if count > MAX_SKILL_LINES:
        errors.append(
            f"{label}:1: SKILL.md exceeds {MAX_SKILL_LINES} lines (found {count})"
        )


def _check_tool_names(label: str, text: str, errors: list[str]) -> None:
    for match in _TOOL_RE.finditer(text):
        name = match.group(1)
        if name not in ALL_TOOLS:
            line = _line_of(text, match.start(1))
            errors.append(f"{label}:{line}: unknown tool name `{name}`")


def _check_actions(label: str, text: str, errors: list[str]) -> None:
    for match in _ACTION_CALL_RE.finditer(text):
        action = match.group(1)
        if _SIMPLE_NAME_RE.fullmatch(action) is None:
            continue
        if action not in ACTIONS:
            line = _line_of(text, match.start(1))
            errors.append(
                f"{label}:{line}: ljb_call action {action!r} is not one of the 7 actions"
            )


def _check_action_counts(label: str, text: str, errors: list[str]) -> None:
    for number, line in enumerate(text.splitlines(), 1):
        if "action" not in line.lower():
            continue
        for term in _STALE_COUNTS:
            if term in line:
                errors.append(f"{label}:{number}: stale action count {term!r} near 'action'")


def _check_sync_download_policy(label: str, text: str, errors: list[str]) -> None:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if "sync_download" not in line or line.lstrip().startswith("#"):
            continue
        for candidate in lines[index + 1 : index + 4]:
            if "kb_reindex" not in candidate:
                continue
            if any(negation in candidate for negation in _NEGATIONS):
                continue
            errors.append(
                f"{label}:{index + 1}: sync_download must not be followed by kb_reindex"
            )
            break


def _find_section(text: str, heading_pattern: str) -> tuple[int, int] | None:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.startswith("## ") and re.search(heading_pattern, line):
            for end in range(index + 1, len(lines)):
                if lines[end].startswith("## "):
                    return index + 1, end
            return index + 1, len(lines)
    return None


def _collect_backticked(text: str, start: int, end: int) -> list[tuple[str, int]]:
    lines = text.splitlines()
    found: list[tuple[str, int]] = []
    for index in range(start, end):
        for span in _BACKTICK_RE.finditer(lines[index]):
            found.append((span.group(1).strip(), index + 1))
    return found


def _check_contract(label: str, text: str, errors: list[str]) -> None:
    tools_section = _find_section(text, r"17\s*个工具")
    if tools_section is None:
        errors.append(f"{label}:1: missing canonical '17 个工具' section")
    else:
        start, end = tools_section
        names = [
            name
            for value, _line in _collect_backticked(text, start, end)
            for name in _TOOL_RE.findall(value)
        ]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        missing = sorted(ALL_TOOLS - set(names))
        extra = sorted(set(names) - ALL_TOOLS)
        if len(names) != len(ALL_TOOLS) or set(names) != ALL_TOOLS:
            errors.append(
                f"{label}:{start + 1}: canonical tools must be exactly 17 "
                f"(found {len(names)}, missing {missing}, extra {extra}, duplicates {duplicates})"
            )

    action_section = _find_section(text, r"7\s*个.*action")
    if action_section is None:
        errors.append(f"{label}:1: missing canonical '7 个 ljb_call action' section")
    else:
        start, end = action_section
        names = [
            value
            for value, _line in _collect_backticked(text, start, end)
            if _SIMPLE_NAME_RE.fullmatch(value) is not None
        ]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        missing = sorted(ACTIONS - set(names))
        extra = sorted(set(names) - ACTIONS)
        if len(names) != len(ACTIONS) or set(names) != ACTIONS:
            errors.append(
                f"{label}:{start + 1}: canonical actions must be exactly 7 "
                f"(found {len(names)}, missing {missing}, extra {extra}, duplicates {duplicates})"
            )


def _contains_skill_name(text: str, skill: str) -> bool:
    pattern = rf"(?<![A-Za-z0-9_-]){re.escape(skill)}(?![A-Za-z0-9_-])"
    return re.search(pattern, text) is not None


def _check_routing(label: str, text: str, errors: list[str]) -> None:
    for skill in SKILL_NAMES:
        if not _contains_skill_name(text, skill):
            errors.append(f"{label}:1: routing guide is missing skill {skill!r}")

    routed: set[str] = set()
    lines = text.splitlines()
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#") and any(
            _contains_skill_name(stripped, skill) for skill in SKILL_NAMES
        ):
            routed.update(skill for skill in SKILL_NAMES if _contains_skill_name(stripped, skill))

    cards = _find_section(text, r"Skill\s*路由卡|Skill\s*routing\s*cards?")
    if cards is not None:
        start, end = cards
        for line in lines[start:end]:
            stripped = line.strip()
            if not stripped.startswith("|"):
                continue
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if not cells:
                continue
            first = cells[0].strip("`").strip()
            if first in SKILL_NAMES:
                routed.add(first)

    for skill in SKILL_NAMES:
        if skill not in routed:
            errors.append(
                f"{label}:1: routing guide has no routing row or section for skill {skill!r}"
            )


def _check_routing_actions(label: str, text: str, errors: list[str]) -> None:
    scenario = _find_section(text, r"场景路由表|Scenario\s+routing")
    if scenario is None:
        return
    start, end = scenario
    lines = text.splitlines()
    action_column: int | None = None
    for line_number, line in enumerate(lines[start:end], start=start + 1):
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if action_column is None:
            for index, cell in enumerate(cells):
                lowered = cell.lower()
                if "首个动作" in cell or "first action" in lowered:
                    action_column = index
                    break
            continue
        if set(stripped) <= {"|", "-", ":", " "} or action_column >= len(cells):
            continue
        for token in _SIMPLE_NAME_RE.findall(cells[action_column]):
            if token in ALL_TOOLS or token in ACTIONS or token in {"action", "args"}:
                continue
            errors.append(
                f"{label}:{line_number}: unknown action name `{token}` in routing table"
            )


def _check_coglink_crip_gate(label: str, text: str, errors: list[str]) -> None:
    if "按需加载" not in text or "crip" not in text.lower():
        errors.append(
            f"{label}:1: coglink SKILL.md must mention on-demand CRIP loading "
            "('按需加载')"
        )
    for action in sorted(CRIP_ACTIONS):
        if re.search(
            rf"(?<![A-Za-z0-9_]){re.escape(action)}(?![A-Za-z0-9_])", text
        ) is None:
            errors.append(
                f"{label}:1: coglink SKILL.md must mention both crip actions "
                f"('{action}' missing)"
            )


def _check_crip_handoff(label: str, text: str, errors: list[str]) -> None:
    if "../crip/SKILL.md" not in text:
        errors.append(f"{label}:1: crip handoff must reference ../crip/SKILL.md")
    if "fields.md" not in text:
        errors.append(f"{label}:1: crip handoff must reference fields.md")
    for marker in CRIP_ENDPOINT_MARKERS:
        offset = text.find(marker)
        if offset < 0:
            continue
        errors.append(
            f"{label}:{_line_of(text, offset)}: crip handoff must not copy "
            f"platform field tables (found {marker})"
        )


def _check_routing_crip_on_demand(label: str, text: str, errors: list[str]) -> None:
    lowered = text.lower()
    if "按需加载" not in text or "coglink" not in lowered or "crip" not in lowered:
        errors.append(
            f"{label}:1: routing guide must mention on-demand CRIP loading "
            "for coglink + CRIP"
        )


def _read_markdown(path: Path, label: str, errors: list[str]) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        errors.append(f"{label}:1: cannot read skill file ({exc})")
        return None


def lint(skills_root: Path = DEFAULT_SKILLS_ROOT, contract: Path | None = None) -> list[str]:
    """Return every contract violation as a `file:line: message` string."""
    errors: list[str] = []
    skills_root = Path(skills_root)
    contract_path = (
        Path(contract)
        if contract is not None
        else skills_root / "_shared" / "tool-contract.md"
    )
    routing_path = skills_root / "_shared" / "routing.md"

    if not skills_root.is_dir():
        return [f"{skills_root}:1: skills root does not exist"]
    markdown_files = sorted(skills_root.rglob("*.md"))
    skill_files = [path for path in markdown_files if path.name == "SKILL.md"]
    if not skill_files:
        errors.append(f"{skills_root}:1: no SKILL.md files found")
    if not markdown_files:
        errors.append(f"{skills_root}:1: no Markdown files found")

    for path in markdown_files:
        label = _label(path, skills_root.parent)
        text = _read_markdown(path, label, errors)
        if text is None:
            continue
        if path.name == "SKILL.md":
            _check_frontmatter(label, path, text, errors)
            _check_skill_line_limit(label, text, errors)
        _check_tool_names(label, text, errors)
        _check_actions(label, text, errors)
        _check_action_counts(label, text, errors)
        _check_sync_download_policy(label, text, errors)

    coglink_skill_path = skills_root / COGLINK_SKILL
    coglink_skill_label = _label(coglink_skill_path, skills_root.parent)
    if not coglink_skill_path.is_file():
        errors.append(f"{coglink_skill_label}:1: coglink SKILL.md is missing")
    else:
        coglink_skill_text = _read_markdown(
            coglink_skill_path, coglink_skill_label, errors
        )
        if coglink_skill_text is not None:
            _check_coglink_crip_gate(
                coglink_skill_label, coglink_skill_text, errors
            )

    handoff_path = skills_root / COGLINK_CRIP_HANDOFF
    handoff_label = _label(handoff_path, skills_root.parent)
    if not handoff_path.is_file():
        errors.append(f"{handoff_label}:1: coglink crip handoff reference is missing")
    else:
        handoff_text = _read_markdown(handoff_path, handoff_label, errors)
        if handoff_text is not None:
            _check_crip_handoff(handoff_label, handoff_text, errors)

    contract_label = _label(contract_path, skills_root.parent)
    contract_text: str | None
    if not contract_path.is_file():
        errors.append(f"{contract_label}:1: canonical tool contract is missing")
        contract_text = None
    else:
        if contract_path.resolve() not in {path.resolve() for path in markdown_files}:
            contract_text = _read_markdown(contract_path, contract_label, errors)
            if contract_text is not None:
                _check_tool_names(contract_label, contract_text, errors)
                _check_actions(contract_label, contract_text, errors)
                _check_action_counts(contract_label, contract_text, errors)
                _check_sync_download_policy(contract_label, contract_text, errors)
        else:
            contract_text = contract_path.read_text(encoding="utf-8")
        if contract_text is not None:
            _check_contract(contract_label, contract_text, errors)

    routing_label = _label(routing_path, skills_root.parent)
    if not routing_path.is_file():
        errors.append(f"{routing_label}:1: canonical routing guide is missing")
    else:
        routing_text = _read_markdown(routing_path, routing_label, errors)
        if routing_text is not None:
            _check_routing(routing_label, routing_text, errors)
            _check_routing_actions(routing_label, routing_text, errors)
            _check_routing_crip_on_demand(routing_label, routing_text, errors)
            if routing_path.resolve() not in {path.resolve() for path in markdown_files}:
                _check_tool_names(routing_label, routing_text, errors)
                _check_actions(routing_label, routing_text, errors)
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skills-root", type=Path, default=DEFAULT_SKILLS_ROOT)
    parser.add_argument("--contract", type=Path, default=None)
    args = parser.parse_args(argv)

    errors = lint(args.skills_root, args.contract)
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        print(f"skill contract lint failed: {len(errors)} error(s)", file=sys.stderr)
        return 1
    print(
        "skill contract lint passed: 17 tools, 7 actions, "
        f"all SKILL.md <= {MAX_SKILL_LINES} lines"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
