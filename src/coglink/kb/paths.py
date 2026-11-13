"""知识库路径安全（P3-07；`03` §3.4.1、`11` §九）。

工作区扫描、提交、镜像落盘共用同一套判断：路径必须是相对 POSIX 路径，禁止 `..` 段、
绝对路径、NUL、反斜杠、空段与 `.` 段；解析后的真实路径必须仍在根目录内，符号链接
指向根外同样拒绝。这里只校验、不改写——静默规范化会让三个区域看到三个不同的路径。
"""

from __future__ import annotations

from pathlib import Path

from coglink.common.errors import CogLinkError
from coglink.protocol.errors import ErrorCode

__all__ = [
    "MAX_PATH_BYTES",
    "ensure_within_root",
    "is_markdown",
    "is_supported_attachment",
    "validate_kb_path",
]

MAX_PATH_BYTES = 512

_MARKDOWN_SUFFIX = ".md"
_ATTACHMENT_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".svg", ".pdf"})
_INVALID_HINT = "路径必须是相对路径，禁止反斜杠、`..`、NUL、绝对路径与空段"


def validate_kb_path(path: str) -> str:
    """校验并原样返回一个知识库相对路径；非法时抛 `E_INVALID_PATH`。"""
    if not isinstance(path, str) or not path:
        raise _invalid(path, "empty")
    if "\x00" in path:
        raise _invalid(path, "nul")
    if "\\" in path:
        raise _invalid(path, "backslash")
    if path.startswith("/"):
        raise _invalid(path, "absolute")
    if ":" in path.split("/", 1)[0]:
        raise _invalid(path, "drive_prefix")
    if path.endswith("/"):
        raise _invalid(path, "trailing_slash")

    for segment in path.split("/"):
        if segment == "..":
            raise _invalid(path, "traversal")
        if segment in {"", "."}:
            raise _invalid(path, "segment")

    if len(path.encode("utf-8")) > MAX_PATH_BYTES:
        raise _invalid(path, "too_long")
    return path


def ensure_within_root(root: Path, path: str) -> Path:
    """校验相对路径并解析符号链接；真实路径逃出 `root` 即 `E_INVALID_PATH`。

    返回的是**未解析**的候选路径（保留相对路径的大小写与形态），解析只用于安全判断。
    """
    validate_kb_path(path)
    root_real = root.resolve()
    candidate = root_real / path
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root_real):
        raise _invalid(path, "symlink_escape")
    return candidate


def is_markdown(path: str) -> bool:
    return path.lower().endswith(_MARKDOWN_SUFFIX)


def is_supported_attachment(path: str) -> bool:
    return Path(path).suffix.lower() in _ATTACHMENT_SUFFIXES


def _invalid(path: object, reason: str) -> CogLinkError:
    return CogLinkError(
        ErrorCode.E_INVALID_PATH,
        "知识库路径不合法",
        hint=_INVALID_HINT,
        details={"path": str(path)[:MAX_PATH_BYTES], "reason": reason},
    )
