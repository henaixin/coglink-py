"""知识库相对路径的最小校验（P3-03/P3-04）。

完整的扫描与路径安全属 P3-07；这里只挡住「一进库就明显不合法」的路径，避免草稿与提交
把绝对路径、反斜杠、`..` 或 NUL 写进清单。校验只拒绝、不改写——路径是内容的一部分，
静默规范化会让提交人与审核人看到两份不同的路径。
"""

from __future__ import annotations

from coglink.common.errors import CogLinkError
from coglink.protocol.errors import ErrorCode

__all__ = ["validate_relative_path"]


def validate_relative_path(path: str) -> str:
    """校验并原样返回一个知识库相对路径；非法时抛 `E_INVALID_PATH`。"""
    if not isinstance(path, str) or not path:
        raise _invalid(path, "empty")
    if "\x00" in path:
        raise _invalid(path, "nul")
    if "\\" in path:
        raise _invalid(path, "backslash")
    if path.startswith("/"):
        raise _invalid(path, "absolute")
    if path.endswith("/"):
        raise _invalid(path, "trailing_slash")
    if ":" in path.split("/", 1)[0]:
        raise _invalid(path, "drive_prefix")
    for segment in path.split("/"):
        if segment in {"", ".", ".."}:
            raise _invalid(path, "segment")
    return path


def _invalid(path: object, reason: str) -> CogLinkError:
    return CogLinkError(
        ErrorCode.E_INVALID_PATH,
        "知识库路径不合法",
        hint="路径必须是相对路径，禁止反斜杠、`..`、NUL 与绝对路径",
        details={"path": str(path), "reason": reason},
    )
