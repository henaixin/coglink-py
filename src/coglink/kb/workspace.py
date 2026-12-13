"""工作区扫描与忽略规则（P3-07；`03` §3.4.1、`11` §2.1/§九）。

只读扫描 `workspace/**`：`.md` 与受支持附件（`.png .jpg .jpeg .gif .svg .pdf`）。
忽略隐藏文件/目录、`.DS_Store`、`*.tmp`、`*.swp`，以及 `ignore_file` 命中的路径。
忽略文件按 gitignore 的常用子集解释：注释、空行、`!` 反选、目录尾斜杠、`*`/`?` 通配。

扫描不写任何文件；MD5 与元数据只用于快照和索引。符号链接指向根外时拒绝，
指向根内时按普通文件收录（目录链接不跟随，避免环路）。
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from coglink.common.errors import CogLinkError
from coglink.common.time import to_rfc3339
from coglink.kb.frontmatter import parse_metadata, stem_of
from coglink.kb.paths import (
    ensure_within_root,
    is_markdown,
    is_supported_attachment,
    validate_kb_path,
)
from coglink.protocol.errors import ErrorCode

__all__ = [
    "DEFAULT_MAX_FILES",
    "DEFAULT_MAX_TOTAL_BYTES",
    "ScanResult",
    "ScanWarning",
    "ScannedFile",
    "document_id",
    "read_workspace_bytes",
    "read_workspace_text",
    "scan_workspace",
]

DEFAULT_MAX_FILES = 20_000
DEFAULT_MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
_DEFAULT_MAX_FILE_MB = 5
_TEMP_SUFFIXES = frozenset({".tmp", ".swp"})
_SKIP_FILE_NAMES = frozenset({".DS_Store"})


@dataclass(frozen=True, slots=True)
class ScanWarning:
    path: str
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class ScannedFile:
    path: str
    size: int
    md5: str
    mtime: str
    title: str
    tags: tuple[str, ...]
    kind: str


@dataclass(frozen=True, slots=True)
class ScanResult:
    files: tuple[ScannedFile, ...]
    warnings: tuple[ScanWarning, ...]
    total_files: int
    total_bytes: int
    truncated: bool


@dataclass(frozen=True, slots=True)
class _IgnoreRule:
    pattern: str
    negated: bool
    directory_only: bool
    anchored: bool
    has_slash: bool

    def matches(self, relative: str, *, is_dir: bool) -> bool:
        if self.directory_only and not is_dir:
            return False
        if self.anchored:
            return fnmatch.fnmatchcase(relative, self.pattern)
        if self.has_slash:
            return fnmatch.fnmatchcase(relative, self.pattern)
        name = relative.rsplit("/", 1)[-1]
        return fnmatch.fnmatchcase(name, self.pattern)


class _IgnoreRules:
    def __init__(self, rules: Sequence[_IgnoreRule]) -> None:
        self._rules = tuple(rules)

    @classmethod
    def load(cls, path: Path) -> _IgnoreRules:
        if not path.is_file():
            return cls(())
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return cls(())
        return cls(_parse_ignore_lines(text.splitlines()))

    def ignored(self, relative: str, *, is_dir: bool) -> bool:
        decision = False
        for rule in self._rules:
            if rule.matches(relative, is_dir=is_dir):
                decision = not rule.negated
        return decision


def scan_workspace(
    root: str | Path,
    *,
    ignore_file: str = ".coglinkignore",
    max_files: int = DEFAULT_MAX_FILES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    max_file_mb: int = _DEFAULT_MAX_FILE_MB,
) -> ScanResult:
    """扫描工作区；返回确定排序的文件元数据与 warning，不写文件。"""
    workspace = Path(root).resolve()
    if not workspace.is_dir():
        raise CogLinkError(
            ErrorCode.E_INVALID_PATH,
            "工作区目录不存在",
            details={"path": str(root), "reason": "workspace_missing"},
        )

    ignore_path = Path(ignore_file)
    if not ignore_path.is_absolute():
        ignore_path = workspace / ignore_path
    rules = _IgnoreRules.load(ignore_path)

    files: list[ScannedFile] = []
    warnings: list[ScanWarning] = []
    total_bytes = 0
    truncated = False
    max_file_bytes = max_file_mb * 1024 * 1024

    for directory, dirnames, filenames in os.walk(workspace, topdown=True, followlinks=False):
        directory_path = Path(directory)
        dirnames[:] = sorted(
            name for name in dirnames if _should_descend(workspace, directory_path, name, rules)
        )
        for name in sorted(filenames):
            relative = _relative_posix(workspace, directory_path / name)
            validate_kb_path(relative)
            if _skip_file(name, relative, rules):
                continue
            if not (is_markdown(relative) or is_supported_attachment(relative)):
                continue

            try:
                target = ensure_within_root(workspace, relative)
                stat = target.stat()
            except OSError:
                warnings.append(ScanWarning(relative, "unreadable", "无法读取文件元数据"))
                continue
            if not target.is_file():
                continue
            if stat.st_size > max_file_bytes:
                warnings.append(
                    ScanWarning(
                        relative,
                        "file_too_large",
                        f"文件超过 {max_file_mb} MiB，已跳过",
                    )
                )
                continue
            if len(files) >= max_files or total_bytes + stat.st_size > max_total_bytes:
                truncated = True
                warnings.append(
                    ScanWarning(
                        relative,
                        "scan_truncated",
                        "工作区超过 20,000 个文件或 2 GB，已按上限截断",
                    )
                )
                break

            try:
                content = target.read_bytes()
            except OSError:
                warnings.append(ScanWarning(relative, "unreadable", "无法读取文件内容"))
                continue

            title, tags, metadata_warnings = _metadata_of(relative, content)
            warnings.extend(
                ScanWarning(relative, code, _warning_message(code)) for code in metadata_warnings
            )
            files.append(
                ScannedFile(
                    path=relative,
                    size=len(content),
                    md5=hashlib.md5(content).hexdigest(),
                    mtime=_mtime_of(stat.st_mtime),
                    title=title,
                    tags=tags,
                    kind="markdown" if is_markdown(relative) else "attachment",
                )
            )
            total_bytes += len(content)
        if truncated:
            break

    files.sort(key=lambda item: item.path.encode("utf-8"))
    return ScanResult(
        files=tuple(files),
        warnings=tuple(warnings),
        total_files=len(files),
        total_bytes=total_bytes,
        truncated=truncated,
    )


def document_id(origin: str, path: str) -> str:
    """用来源和完整相对路径计算稳定文档 ID。"""
    return hashlib.md5(f"{origin}\x00{path}".encode()).hexdigest()


def read_workspace_bytes(root: str | Path, path: str) -> bytes:
    """读取工作区文件原始字节；路径穿越与符号链接逃逸一律拒绝。"""
    workspace = Path(root).resolve()
    target = ensure_within_root(workspace, path)
    if not target.is_file():
        raise CogLinkError(
            ErrorCode.E_NOT_FOUND,
            "工作区文件不存在",
            details={"resource": "document", "path": path},
        )
    try:
        return target.read_bytes()
    except OSError as exc:
        raise CogLinkError(
            ErrorCode.E_INTERNAL,
            "读取工作区文件失败",
            details={"path": path, "reason": str(exc)},
        ) from exc


def read_workspace_text(root: str | Path, path: str) -> str:
    """读取原文（含 frontmatter）；非法 UTF-8 不做有损解码。"""
    raw = read_workspace_bytes(root, path)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CogLinkError(
            ErrorCode.E_INTERNAL,
            "工作区文件不是合法 UTF-8",
            details={"path": path, "reason": "invalid_utf8"},
        ) from exc


def _should_descend(workspace: Path, directory: Path, name: str, rules: _IgnoreRules) -> bool:
    if name.startswith("."):
        return False
    relative = _relative_posix(workspace, directory / name)
    if rules.ignored(relative, is_dir=True):
        return False
    candidate = directory / name
    if candidate.is_symlink():
        # 目录符号链接不跟随；先确保它没有指向根外。
        ensure_within_root(workspace, relative)
        return False
    return True


def _skip_file(name: str, relative: str, rules: _IgnoreRules) -> bool:
    if name.startswith(".") or name in _SKIP_FILE_NAMES:
        return True
    if PurePosixPath(name).suffix.lower() in _TEMP_SUFFIXES:
        return True
    return rules.ignored(relative, is_dir=False)


def _relative_posix(workspace: Path, path: Path) -> str:
    return path.relative_to(workspace).as_posix()


def _metadata_of(path: str, content: bytes) -> tuple[str, tuple[str, ...], list[str]]:
    title = stem_of(path)
    if not is_markdown(path):
        return title, (), []
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        text = content.decode("utf-8", errors="replace")
    meta = parse_metadata(text, fallback_title=title)
    return meta.title, meta.tags, list(meta.warnings)


def _mtime_of(timestamp: float) -> str:
    return to_rfc3339(datetime.fromtimestamp(timestamp, tz=UTC))


def _warning_message(code: str) -> str:
    messages = {
        "frontmatter_missing": "缺少 frontmatter，使用文件名作为标题",
        "frontmatter_invalid": "frontmatter 无法解析，使用文件名作为标题",
        "title_missing": "frontmatter 缺少 title，使用文件名作为标题",
        "tags_invalid": "frontmatter 的 tags 不是字符串数组，已忽略非法项",
    }
    return messages.get(code, code)


def _parse_ignore_lines(lines: Sequence[str]) -> list[_IgnoreRule]:
    rules: list[_IgnoreRule] = []
    for raw in lines:
        line = raw.rstrip("\r\n")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        line = line.strip()
        negated = line.startswith("!")
        if negated:
            line = line[1:]
        if not line:
            continue
        directory_only = line.endswith("/")
        if directory_only:
            line = line[:-1]
        anchored = line.startswith("/")
        if anchored:
            line = line[1:]
        if not line:
            continue
        rules.append(
            _IgnoreRule(
                pattern=line,
                negated=negated,
                directory_only=directory_only,
                anchored=anchored,
                has_slash="/" in line,
            )
        )
    return rules
