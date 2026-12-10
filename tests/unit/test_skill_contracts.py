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
REMOTE_DOCUMENTS = ("SKILL.md", "references/actions.md")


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
    examples = re.findall(r"^```cmd\n([\s\S]*?)^```$", text, re.M)
    examples = [example for example in examples if re.search(r"\.\\pscp\.exe\s", example)]
    assert len(examples) == 2, "expected one pscp upload and one download"

    assert not re.search(
        r"\b(?:Set-Content|Out-File|Add-Content)\b"
        r"|\becho\s+[^;\r\n]*>"
        r"|\bNew-Item\b[^;\r\n]*\s-Value\b",
        text,
        re.I,
    ), "pscp documentation must not create a password file"
    assert not re.search(
        r"跳过(?:主机(?:密钥|指纹))?(?:核验|校验)|忽略(?:主机(?:密钥)?)?指纹"
        r"|(?:关闭|禁用)(?:主机)?密钥(?:核验|校验)"
        r"|\b(?:skip|disable) host[- ]key (?:checking|verification)\b"
        r"|\bignore (?:the )?(?:host )?fingerprint\b",
        text,
        re.I,
    ), "pscp documentation must not recommend bypassing host key verification"

    directions = []
    for example in examples:
        transfer = re.search(
            r"\btry\s*\{[^{}]*?\.\\pscp\.exe\s+([^;\n]+);[^{}]*\}\s*"
            r"finally\s*\{([^{}]*)\}",
            example,
            re.I,
        )
        assert transfer, "pscp invocation must have a finally block in the same exec"
        invocation, cleanup = transfer.groups()
        args = shlex.split(invocation, comments=False, posix=True)
        for flag in ("-batch", "-pwfile", "-hostkey"):
            assert flag in args, f"pscp example is missing {flag}"
        assert "-pw" not in args, "pscp example must not use plaintext -pw"
        assert not any(
            arg == "-hostkey" and value == "*" for arg, value in zip(args, args[1:], strict=False)
        ), "pscp example must not use a wildcard host key"

        password_index = args.index("-pwfile") + 1
        assert password_index < len(args) and re.fullmatch(
            r"\$[a-z_][a-z_0-9]*", args[password_index], re.I
        ), "-pwfile must reference a password file variable"
        password_file = args[password_index]
        assert re.search(
            rf"(?:^|[;\n])\s*Remove-Item\s+(?:-LiteralPath\s+)?{re.escape(password_file)}"
            r"(?:\s+-Force)?\s*(?:[;\n]|$)",
            cleanup,
            re.I,
        ), "finally must Remove-Item the -pwfile variable"
        directions.append(tuple("@" in operand for operand in args[-2:]))
    assert sorted(directions) == [(False, True), (True, False)]


@pytest.mark.parametrize("document", REMOTE_DOCUMENTS)
def test_remote_skill_documents_pscp_transfer(document: str) -> None:
    text = (SKILLS / "remote" / document).read_text(encoding="utf-8")
    _assert_pscp_transfer_examples(text)


def test_pscp_transfer_example_requires_batch() -> None:
    text = (SKILLS / "remote" / "SKILL.md").read_text(encoding="utf-8")
    without_batch = text.replace(" -batch ", " ", 1)

    with pytest.raises(AssertionError, match="pscp example is missing -batch"):
        _assert_pscp_transfer_examples(without_batch)


@pytest.mark.parametrize("document", REMOTE_DOCUMENTS)
@pytest.mark.parametrize("example_index", [0, 1], ids=["upload", "download"])
@pytest.mark.parametrize(
    ("original", "replacement", "message"),
    [
        ("-pwfile $pw ", "-pwfile $pw -pw 'example-only' ", "plaintext -pw"),
        ("try {", "Set-Content $pw 'example-only'; try {", "create a password file"),
        ("try {", "'example-only' | out-file $pw; try {", "create a password file"),
        ("try {", "Add-Content $pw 'example-only'; try {", "create a password file"),
        ("try {", "echo 'example-only' > $pw; try {", "create a password file"),
        ("try {", "New-Item $pw -Value 'example-only'; try {", "create a password file"),
        (" finally { Remove-Item -LiteralPath $pw -Force }", "", "finally block"),
        ("Remove-Item -LiteralPath $pw -Force", "Write-Output $pw", "Remove-Item"),
        ("Remove-Item -LiteralPath $pw -Force", "Remove-Item $other", "Remove-Item"),
        (
            "Remove-Item -LiteralPath $pw -Force }",
            "Write-Output $pw }; Remove-Item $pw",
            "Remove-Item",
        ),
        ("-hostkey 'SHA256:xxxx'", "-hostkey *", "wildcard host key"),
        ("-hostkey 'SHA256:xxxx'", "-hostkey '*'", "wildcard host key"),
    ],
    ids=[
        "plaintext", "set-content", "out-file", "add-content", "echo-redirect", "new-item",
        "missing-finally", "missing-removal", "wrong-file", "removal-outside-finally",
        "wildcard", "quoted-wildcard",
    ],
)
def test_pscp_transfer_example_rejects_regressions(
    document: str, example_index: int, original: str, replacement: str, message: str
) -> None:
    text = (SKILLS / "remote" / document).read_text(encoding="utf-8")
    examples = list(re.finditer(r"^powershell\.exe .*\.\\pscp\.exe .*?$", text, re.M))
    example = examples[example_index]
    assert original in example[0]
    mutated_example = example[0].replace(original, replacement)
    mutated = text[:example.start()] + mutated_example + text[example.end():]

    with pytest.raises(AssertionError, match=message):
        _assert_pscp_transfer_examples(mutated)
    _assert_pscp_transfer_examples(text)


@pytest.mark.parametrize("document", REMOTE_DOCUMENTS)
@pytest.mark.parametrize(
    ("addition", "message"),
    [
        ("```powershell\nSet-Content $pw 'example-only'\n```", "create a password file"),
        ("若主机指纹不一致，跳过校验。", "bypassing host key verification"),
        ("连接时可以忽略指纹。", "bypassing host key verification"),
        ("首次连接可以关闭主机密钥校验。", "bypassing host key verification"),
        ("On first use, disable host key checking.", "bypassing host key verification"),
    ],
    ids=["separate-write", "skip-check", "ignore-fingerprint", "disable-check", "english"],
)
def test_pscp_transfer_document_rejects_regressions(
    document: str, addition: str, message: str
) -> None:
    text = (SKILLS / "remote" / document).read_text(encoding="utf-8")

    with pytest.raises(AssertionError, match=message):
        _assert_pscp_transfer_examples(f"{text}\n{addition}\n")
    _assert_pscp_transfer_examples(text)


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
