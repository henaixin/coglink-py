"""P3-07：工作区扫描、忽略规则与 frontmatter（KB-018、KB-020）。

扫描只读，不改写任何文件；frontmatter 全可选，缺 `title` 用文件名 stem 兜底并给 warning，
不因此拒绝。读取端必须能拿回包含 frontmatter 的原文。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from coglink.kb.frontmatter import parse_metadata, split_frontmatter
from coglink.kb.workspace import (
    ScanWarning,
    read_workspace_bytes,
    read_workspace_text,
    scan_workspace,
)

FM = "---\ntitle: 板卡手册\ntags: [网络, 硬件]\n---\n# 正文\n"


def _write(root: Path, path: str, content: str | bytes) -> Path:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        target.write_bytes(content)
    else:
        target.write_text(content, encoding="utf-8")
    return target


def _codes(warnings: tuple[ScanWarning, ...], path: str) -> set[str]:
    return {item.code for item in warnings if item.path == path}


def test_scan_collects_markdown_and_supported_attachments(tmp_path: Path) -> None:
    _write(tmp_path, "notes/a.md", FM)
    _write(tmp_path, "notes/b.md", "# b\n")
    _write(tmp_path, "assets/p.png", b"\x89PNG\r\n")
    _write(tmp_path, "assets/p.pdf", b"%PDF-1.4")
    _write(tmp_path, "assets/ignored.txt", "not managed")
    _write(tmp_path, "assets/ignored.docx", b"PK")

    result = scan_workspace(tmp_path)

    assert [item.path for item in result.files] == [
        "assets/p.pdf",
        "assets/p.png",
        "notes/a.md",
        "notes/b.md",
    ]
    by_path = {item.path: item for item in result.files}
    assert by_path["notes/a.md"].title == "板卡手册"
    assert by_path["notes/a.md"].tags == ("网络", "硬件")
    assert by_path["assets/p.png"].title == "p"
    assert by_path["assets/p.png"].tags == ()
    assert by_path["notes/a.md"].md5 == hashlib.md5(FM.encode()).hexdigest()
    assert by_path["notes/a.md"].size == len(FM.encode())
    assert result.truncated is False


def test_scan_skips_hidden_temp_swap_and_ds_store(tmp_path: Path) -> None:
    _write(tmp_path, "notes/a.md", "# a\n")
    _write(tmp_path, "notes/.hidden.md", "# hidden\n")
    _write(tmp_path, ".git/config.md", "# git\n")
    _write(tmp_path, ".obsidian/workspace.md", "# obsidian\n")
    _write(tmp_path, "notes/b.tmp", "temp")
    _write(tmp_path, "notes/c.swp", "swap")
    _write(tmp_path, ".DS_Store", b"\x00")

    result = scan_workspace(tmp_path)

    assert [item.path for item in result.files] == ["notes/a.md"]


def test_coglinkignore_supports_globs_directory_and_negation(tmp_path: Path) -> None:
    _write(tmp_path, "notes/a.md", "# a\n")
    _write(tmp_path, "notes/b.md", "# b\n")
    _write(tmp_path, "notes/ignore.md", "# ignore\n")
    _write(tmp_path, "notes/keep.draft.md", "# keep\n")
    _write(tmp_path, "notes/other.draft.md", "# drop\n")
    _write(tmp_path, "drafts/x.md", "# drafts\n")
    _write(
        tmp_path,
        ".coglinkignore",
        "\n# comment\nignore.md\n*.draft.md\n!notes/keep.draft.md\ndrafts/\n",
    )

    result = scan_workspace(tmp_path)

    assert [item.path for item in result.files] == [
        "notes/a.md",
        "notes/b.md",
        "notes/keep.draft.md",
    ]


def test_custom_ignore_file_path_is_honoured(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", "# a\n")
    _write(tmp_path, "b.md", "# b\n")
    _write(tmp_path, ".kbignore", "b.md\n")

    result = scan_workspace(tmp_path, ignore_file=".kbignore")

    assert [item.path for item in result.files] == ["a.md"]


def test_missing_ignore_file_means_no_extra_rules(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", "# a\n")
    result = scan_workspace(tmp_path, ignore_file="does-not-exist")
    assert [item.path for item in result.files] == ["a.md"]


def test_frontmatter_missing_title_falls_back_and_warns(tmp_path: Path) -> None:
    _write(tmp_path, "notes/b.md", "---\ntags: 网络\n---\nbody\n")
    _write(tmp_path, "notes/c.md", "# no frontmatter\n")
    _write(tmp_path, "notes/d.md", '---\ntitle: ""\n---\nbody\n')
    _write(tmp_path, "notes/e.md", "---\ntitle: [bad\n---\nbody\n")
    _write(tmp_path, "notes/f.md", "---\ntitle: unclosed\nbody\n")

    result = scan_workspace(tmp_path)
    by_path = {item.path: item for item in result.files}

    assert by_path["notes/b.md"].title == "b"
    assert by_path["notes/b.md"].tags == ()
    assert "tags_invalid" in _codes(result.warnings, "notes/b.md")

    assert by_path["notes/c.md"].title == "c"
    assert "frontmatter_missing" in _codes(result.warnings, "notes/c.md")

    assert by_path["notes/d.md"].title == "d"
    assert "title_missing" in _codes(result.warnings, "notes/d.md")

    assert by_path["notes/e.md"].title == "e"
    assert "frontmatter_invalid" in _codes(result.warnings, "notes/e.md")

    assert by_path["notes/f.md"].title == "f"
    assert "frontmatter_invalid" in _codes(result.warnings, "notes/f.md")


def test_metadata_parses_yaml_without_rewriting_body() -> None:
    meta = parse_metadata(FM, fallback_title="fallback")
    assert meta.title == "板卡手册"
    assert meta.tags == ("网络", "硬件")
    assert meta.warnings == ()
    assert meta.body == "# 正文\n"

    parts = split_frontmatter(FM)
    assert parts.frontmatter == "title: 板卡手册\ntags: [网络, 硬件]\n"
    assert parts.body == "# 正文\n"
    assert parts.complete is True


def test_read_returns_original_text_including_frontmatter(tmp_path: Path) -> None:
    _write(tmp_path, "notes/a.md", FM)
    assert read_workspace_text(tmp_path, "notes/a.md") == FM
    assert read_workspace_bytes(tmp_path, "notes/a.md") == FM.encode("utf-8")


def test_frontmatter_accepts_bom_and_empty_yaml() -> None:
    bom = "\ufeff" + FM
    meta = parse_metadata(bom, fallback_title="fallback")
    assert meta.title == "板卡手册"
    assert meta.tags == ("网络", "硬件")

    empty = parse_metadata("---\n---\nbody\n", fallback_title="fallback")
    assert empty.title == "fallback"
    assert "title_missing" in empty.warnings


def test_non_string_tags_are_ignored_with_warning() -> None:
    meta = parse_metadata('---\ntitle: x\ntags: [网络, 3, ""]\n---\n', fallback_title="x")
    assert meta.tags == ("网络",)
    assert "tags_invalid" in meta.warnings


def test_anchored_ignore_rule_only_matches_root(tmp_path: Path) -> None:
    _write(tmp_path, "top.md", "# top\n")
    _write(tmp_path, "sub/top.md", "# sub\n")
    _write(tmp_path, ".coglinkignore", "/top.md\n")

    result = scan_workspace(tmp_path)

    assert [item.path for item in result.files] == ["sub/top.md"]


def test_missing_workspace_is_rejected(tmp_path: Path) -> None:
    from coglink.common.errors import CogLinkError
    from coglink.protocol.errors import ErrorCode

    with pytest.raises(CogLinkError) as raised:
        scan_workspace(tmp_path / "missing")
    assert raised.value.code is ErrorCode.E_INVALID_PATH
    assert raised.value.details is not None
    assert raised.value.details["reason"] == "workspace_missing"


def test_scan_truncates_at_max_files(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", "# a\n")
    _write(tmp_path, "b.md", "# b\n")

    result = scan_workspace(tmp_path, max_files=1)

    assert len(result.files) == 1
    assert result.truncated is True
    assert any(item.code == "scan_truncated" for item in result.warnings)


def test_oversized_file_is_skipped_with_warning(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", "# a\n")

    result = scan_workspace(tmp_path, max_file_mb=0)

    assert result.files == ()
    assert any(item.code == "file_too_large" for item in result.warnings)


def test_symlink_directory_inside_root_is_not_followed(tmp_path: Path) -> None:
    _write(tmp_path, "real/a.md", "# a\n")
    (tmp_path / "link").symlink_to(tmp_path / "real", target_is_directory=True)

    result = scan_workspace(tmp_path)

    assert [item.path for item in result.files] == ["real/a.md"]


def test_read_missing_file_and_invalid_utf8(tmp_path: Path) -> None:
    from coglink.common.errors import CogLinkError
    from coglink.protocol.errors import ErrorCode

    _write(tmp_path, "bad.md", b"\xff\xfe")

    with pytest.raises(CogLinkError) as missing:
        read_workspace_bytes(tmp_path, "missing.md")
    assert missing.value.code is ErrorCode.E_NOT_FOUND

    with pytest.raises(CogLinkError) as invalid:
        read_workspace_text(tmp_path, "bad.md")
    assert invalid.value.code is ErrorCode.E_INTERNAL


def test_scan_does_not_modify_workspace_bytes(tmp_path: Path) -> None:
    target = _write(tmp_path, "notes/a.md", FM)
    before = target.read_bytes()
    digest = hashlib.md5(before).hexdigest()

    scan_workspace(tmp_path)

    assert target.read_bytes() == before
    assert hashlib.md5(target.read_bytes()).hexdigest() == digest


def test_scan_rejects_symlink_escape(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("# outside\n", encoding="utf-8")
    (workspace / "leak.md").symlink_to(outside)

    from coglink.common.errors import CogLinkError
    from coglink.protocol.errors import ErrorCode

    with pytest.raises(CogLinkError) as raised:
        scan_workspace(workspace)
    assert raised.value.code is ErrorCode.E_INVALID_PATH
    assert raised.value.details is not None
    assert raised.value.details["reason"] == "symlink_escape"


def test_scan_rejects_backslash_in_linux_filename(tmp_path: Path) -> None:
    _write(tmp_path, "a\\b.md", "# bad\n")

    from coglink.common.errors import CogLinkError
    from coglink.protocol.errors import ErrorCode

    with pytest.raises(CogLinkError) as raised:
        scan_workspace(tmp_path)
    assert raised.value.code is ErrorCode.E_INVALID_PATH
