"""Client Skill tool-contract lint."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from tools import lint_skills

ROOT = Path(__file__).resolve().parents[2]
SKILLS = ROOT / "ops" / "packaging" / "skills"


def _copy_skills(tmp_path: Path) -> Path:
    target = tmp_path / "skills"
    shutil.copytree(SKILLS, target)
    return target


def _append(path: Path, text: str) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(text)


def test_current_tree_passes() -> None:
    assert lint_skills.lint() == []


def test_frontmatter_name_mismatch_fails(tmp_path: Path) -> None:
    root = _copy_skills(tmp_path)
    path = root / "ask" / "SKILL.md"
    path.write_text(
        path.read_text(encoding="utf-8").replace("name: ask", "name: wrong", 1),
        encoding="utf-8",
    )

    errors = lint_skills.lint(root)

    assert any("does not match directory 'ask'" in error for error in errors)


def test_unknown_tool_name_fails(tmp_path: Path) -> None:
    root = _copy_skills(tmp_path)
    _append(root / "coglink" / "SKILL.md", "\n`kb_delete_everything`\n")

    errors = lint_skills.lint(root)

    assert any("unknown tool name `kb_delete_everything`" in error for error in errors)


def test_unknown_action_fails(tmp_path: Path) -> None:
    root = _copy_skills(tmp_path)
    _append(root / "remote" / "SKILL.md", '\nljb_call(action="reboot_everything", args={})\n')

    errors = lint_skills.lint(root)

    assert any("is not one of the 7 actions" in error for error in errors)


def test_reference_unknown_tool_name_fails(tmp_path: Path) -> None:
    root = _copy_skills(tmp_path)
    _append(root / "coglink" / "references" / "flow.md", "\n`kb_delete_everything`\n")

    errors = lint_skills.lint(root)

    assert any("unknown tool name `kb_delete_everything`" in error for error in errors)


def test_reference_unknown_action_fails(tmp_path: Path) -> None:
    root = _copy_skills(tmp_path)
    _append(
        root / "remote" / "references" / "actions.md",
        '\nljb_call(action="reboot_everything", args={})\n',
    )

    errors = lint_skills.lint(root)

    assert any("is not one of the 7 actions" in error for error in errors)


@pytest.mark.parametrize("term", ["四个", "六项"])
def test_action_count_drift_fails(tmp_path: Path, term: str) -> None:
    root = _copy_skills(tmp_path)
    _append(root / "remote" / "SKILL.md", f"\nljb_call 的 action 只有{term}。\n")

    errors = lint_skills.lint(root)

    assert any("stale action count" in error for error in errors)


@pytest.mark.parametrize("term", ["四个", "六项"])
def test_reference_action_count_drift_fails(tmp_path: Path, term: str) -> None:
    root = _copy_skills(tmp_path)
    _append(
        root / "ask" / "references" / "tools.md",
        f"\nljb_call 的 action 只有{term}。\n",
    )

    errors = lint_skills.lint(root)

    assert any("stale action count" in error for error in errors)


def test_skill_over_120_lines_fails(tmp_path: Path) -> None:
    root = _copy_skills(tmp_path)
    _append(root / "ask" / "SKILL.md", "\n" + "<!-- filler -->\n" * 40)

    errors = lint_skills.lint(root)

    assert any("SKILL.md exceeds 120 lines" in error for error in errors)


def test_coglink_sync_download_then_kb_reindex_fails(tmp_path: Path) -> None:
    root = _copy_skills(tmp_path)
    _append(root / "coglink" / "SKILL.md", "\nsync_download()\nkb_reindex()\n")

    errors = lint_skills.lint(root)

    assert any("sync_download must not be followed by kb_reindex" in error for error in errors)


def test_shared_contract_unknown_names_still_fail(tmp_path: Path) -> None:
    root = _copy_skills(tmp_path)
    contract = root / "_shared" / "tool-contract.md"
    _append(
        contract,
        '\n`kb_delete_everything`\n\nljb_call(action="reboot_everything", args={})\n',
    )

    errors = lint_skills.lint(root)

    assert any("unknown tool name `kb_delete_everything`" in error for error in errors)
    assert any("is not one of the 7 actions" in error for error in errors)


def test_contract_missing_serial_action_fails(tmp_path: Path) -> None:
    root = _copy_skills(tmp_path)
    contract = root / "_shared" / "tool-contract.md"
    contract.write_text(
        contract.read_text(encoding="utf-8").replace("- 串口 1：`serial_exec`\n", ""),
        encoding="utf-8",
    )

    errors = lint_skills.lint(root)

    assert any("canonical actions must be exactly 7" in error for error in errors)
