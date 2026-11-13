"""P3-07：知识库路径安全（KB-018）。

`../x`、绝对路径、NUL、反斜杠全部返回 `E_INVALID_PATH`；扫描时符号链接逃逸同样拒绝。
路径只校验、不改写——静默规范化会让工作区、提交与镜像看到三个不同的路径。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coglink.common.errors import CogLinkError
from coglink.kb.paths import (
    ensure_within_root,
    is_markdown,
    is_supported_attachment,
    validate_kb_path,
)
from coglink.protocol.errors import ErrorCode


@pytest.mark.parametrize(
    "path",
    [
        "a.md",
        "notes/a.md",
        "知识库/网络/板卡.md",
        "assets/图片.png",
        "a/b/c/d.pdf",
    ],
)
def test_valid_paths_are_returned_unchanged(path: str) -> None:
    assert validate_kb_path(path) == path


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("../x", "traversal"),
        ("a/../b", "traversal"),
        ("/etc/passwd", "absolute"),
        ("C:/Windows/x.md", "drive_prefix"),
        ("a\x00b.md", "nul"),
        ("a\\b.md", "backslash"),
        ("", "empty"),
        ("a//b.md", "segment"),
        ("./a.md", "segment"),
        ("a/", "trailing_slash"),
        (".", "segment"),
        ("..", "traversal"),
    ],
)
def test_invalid_paths_raise_e_invalid_path(path: str, reason: str) -> None:
    with pytest.raises(CogLinkError) as raised:
        validate_kb_path(path)
    assert raised.value.code is ErrorCode.E_INVALID_PATH
    assert raised.value.details is not None
    assert raised.value.details["reason"] == reason


def test_path_longer_than_512_bytes_is_rejected() -> None:
    with pytest.raises(CogLinkError) as raised:
        validate_kb_path("a" * 510 + ".md")
    assert raised.value.code is ErrorCode.E_INVALID_PATH
    assert raised.value.details is not None
    assert raised.value.details["reason"] == "too_long"


def test_bytes_limit_is_measured_in_utf8_not_characters() -> None:
    # 171 个汉字 = 513 字节，字符数远小于 512，但按 `11` §九 的字节口径已经超限。
    with pytest.raises(CogLinkError) as raised:
        validate_kb_path("知" * 171 + ".md")
    assert raised.value.details is not None
    assert raised.value.details["reason"] == "too_long"


def test_ensure_within_root_returns_normal_path(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    assert ensure_within_root(root, "notes/a.md") == root / "notes" / "a.md"


def test_ensure_within_root_rejects_symlink_escape(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("secret", encoding="utf-8")
    link = root / "leak.md"
    link.symlink_to(outside)

    with pytest.raises(CogLinkError) as raised:
        ensure_within_root(root, "leak.md")
    assert raised.value.code is ErrorCode.E_INVALID_PATH
    assert raised.value.details is not None
    assert raised.value.details["reason"] == "symlink_escape"


def test_supported_suffixes_follow_the_snapshot_rules() -> None:
    for suffix in (".png", ".jpg", ".jpeg", ".gif", ".svg", ".pdf"):
        assert is_supported_attachment(f"assets/a{suffix}")
    assert is_supported_attachment("assets/A.PNG")
    assert not is_supported_attachment("assets/a.txt")
    assert is_markdown("notes/a.md")
    assert is_markdown("notes/A.MD")
    assert not is_markdown("notes/a.markdown")
