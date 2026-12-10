"""Client Skill tool-contract lint."""

from __future__ import annotations

import re
import shlex
import shutil
from pathlib import Path

import pytest
from tools import lint_skills

ROOT = Path(__file__).resolve().parents[2]
SKILLS = ROOT / "ops" / "packaging" / "skills"
ROUTING = SKILLS / "_shared" / "routing.md"
SKILL_NAMES = ("coglink", "ask", "remote", "crip", "sync-data")


def _copy_skills(tmp_path: Path) -> Path:
    target = tmp_path / "skills"
    shutil.copytree(SKILLS, target)
    return target


def _append(path: Path, text: str) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(text)


def _scenario_rows(text: str) -> list[list[str]]:
    rows: list[list[str]] = []
    in_table = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "## 场景路由表":
            in_table = True
            continue
        if not in_table:
            continue
        if stripped.startswith("## "):
            break
        if not stripped.startswith("|"):
            continue
        if set(stripped) <= {"|", "-", ":", " "}:
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        cells[0] = cells[0].strip("`").strip()
        if cells[0] != "Primary skill":
            rows.append(cells)
    return rows


def test_current_tree_passes() -> None:
    assert lint_skills.lint() == []


def _assert_pscp_transfer_examples(text: str) -> None:
    examples = re.findall(r"^```cmd\n[^\n]*\.\\pscp\.exe ([^;\n]+);[^\n]*\n```$", text, re.M)
    assert len(examples) == 2, "expected one pscp upload and one download"

    directions = []
    for invocation in examples:
        args = shlex.split(invocation)
        for flag in ("-batch", "-pwfile", "-hostkey"):
            assert flag in args, f"pscp example is missing {flag}"
        directions.append(tuple("@" in operand for operand in args[-2:]))
    assert sorted(directions) == [(False, True), (True, False)]


@pytest.mark.parametrize("document", ["SKILL.md", "references/actions.md"])
def test_remote_skill_documents_pscp_transfer(document: str) -> None:
    text = (SKILLS / "remote" / document).read_text(encoding="utf-8")
    _assert_pscp_transfer_examples(text)


def test_pscp_transfer_example_requires_batch() -> None:
    text = (SKILLS / "remote" / "SKILL.md").read_text(encoding="utf-8")
    without_batch = text.replace(" -batch ", " ", 1)

    with pytest.raises(AssertionError, match="pscp example is missing -batch"):
        _assert_pscp_transfer_examples(without_batch)


def test_coglink_crip_handoff_is_required(tmp_path: Path) -> None:
    root = _copy_skills(tmp_path)
    (root / "coglink" / "references" / "crip-handoff.md").unlink()

    errors = lint_skills.lint(root)

    assert any("coglink crip handoff reference is missing" in error for error in errors)


def test_coglink_skill_requires_on_demand_crip_loading(tmp_path: Path) -> None:
    root = _copy_skills(tmp_path)
    path = root / "coglink" / "SKILL.md"
    path.write_text(
        path.read_text(encoding="utf-8").replace("按需加载", "加载"),
        encoding="utf-8",
    )

    errors = lint_skills.lint(root)

    assert any("must mention on-demand CRIP loading" in error for error in errors)


@pytest.mark.parametrize("action", sorted(lint_skills.CRIP_ACTIONS))
def test_coglink_skill_requires_both_crip_actions(tmp_path: Path, action: str) -> None:
    root = _copy_skills(tmp_path)
    path = root / "coglink" / "SKILL.md"
    path.write_text(
        path.read_text(encoding="utf-8").replace(action, f"{action}_x"),
        encoding="utf-8",
    )

    errors = lint_skills.lint(root)

    assert any(f"'{action}' missing" in error for error in errors)


@pytest.mark.parametrize("marker", ["/usm/camera/list", "/vam/stream/job/list"])
def test_crip_handoff_rejects_copied_endpoint_tables(
    tmp_path: Path, marker: str
) -> None:
    root = _copy_skills(tmp_path)
    _append(
        root / "coglink" / "references" / "crip-handoff.md",
        f"\n| 表格 | `GET {marker}` |\n",
    )

    errors = lint_skills.lint(root)

    assert any("must not copy platform field tables" in error for error in errors)


def test_crip_handoff_requires_skill_and_fields(tmp_path: Path) -> None:
    root = _copy_skills(tmp_path)
    path = root / "coglink" / "references" / "crip-handoff.md"
    path.write_text(
        path.read_text(encoding="utf-8")
        .replace("../", "")
        .replace("fields.md", "field-doc.md"),
        encoding="utf-8",
    )

    errors = lint_skills.lint(root)

    assert any("must reference ../crip/SKILL.md" in error for error in errors)
    assert any("must reference fields.md" in error for error in errors)


def test_routing_requires_coglink_crip_on_demand(tmp_path: Path) -> None:
    root = _copy_skills(tmp_path)
    path = root / "_shared" / "routing.md"
    path.write_text(
        path.read_text(encoding="utf-8").replace("按需加载", "加载"),
        encoding="utf-8",
    )

    errors = lint_skills.lint(root)

    assert any("on-demand CRIP loading for coglink + CRIP" in error for error in errors)


def test_routing_covers_coglink_crip_persist_scenario() -> None:
    text = ROUTING.read_text(encoding="utf-8")

    assert "查库+CRIP+沉淀" in text
    assert "按需加载" in text


def test_routing_guide_covers_all_skills_and_scenarios() -> None:
    assert ROUTING.is_file()
    rows = _scenario_rows(ROUTING.read_text(encoding="utf-8"))

    assert len(rows) >= 15
    assert {row[0] for row in rows} == set(SKILL_NAMES)
    assert all(row[0] in SKILL_NAMES for row in rows)
    assert all(len(row) >= 3 and row[2] for row in rows)


def test_routing_missing_skill_fails(tmp_path: Path) -> None:
    root = _copy_skills(tmp_path)
    routing = root / "_shared" / "routing.md"
    text = routing.read_text(encoding="utf-8")
    routing.write_text(
        re.sub(r"(?<![A-Za-z0-9_-])ask(?![A-Za-z0-9_-])", "help", text),
        encoding="utf-8",
    )

    errors = lint_skills.lint(root)

    assert any("routing guide is missing skill 'ask'" in error for error in errors)


def test_routing_unknown_tool_name_fails(tmp_path: Path) -> None:
    root = _copy_skills(tmp_path)
    _append(root / "_shared" / "routing.md", "\n`kb_delete_everything`\n")

    errors = lint_skills.lint(root)

    assert any("unknown tool name `kb_delete_everything`" in error for error in errors)


def test_routing_unknown_action_name_fails(tmp_path: Path) -> None:
    root = _copy_skills(tmp_path)
    routing = root / "_shared" / "routing.md"
    text = routing.read_text(encoding="utf-8")
    routing.write_text(
        text.replace(
            "`kb_status` → `kb_search` | 纯知识只读",
            "`reboot_everything` | 纯知识只读",
            1,
        ),
        encoding="utf-8",
    )

    errors = lint_skills.lint(root)

    assert any("unknown action name `reboot_everything`" in error for error in errors)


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
