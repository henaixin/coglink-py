"""Markdown frontmatter 解析（P3-07；`03` §3.4.1、`11` §九、R3 注 7）。

frontmatter **全可选**：缺整个块、缺 `title`、`tags` 类型不对，都不能拒绝文档。
缺 `title` 用文件名 stem 兜底并给 warning；`tags` 只收字符串数组，非法值记 warning
后忽略。正文保持原文，本模块只解析、不重写。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

import yaml

__all__ = [
    "DocumentMeta",
    "FrontmatterParts",
    "WARNING_FRONTMATTER_INVALID",
    "WARNING_FRONTMATTER_MISSING",
    "WARNING_TAGS_INVALID",
    "WARNING_TITLE_MISSING",
    "parse_metadata",
    "split_frontmatter",
    "stem_of",
    "wiki_links",
]

WARNING_FRONTMATTER_MISSING = "frontmatter_missing"
WARNING_FRONTMATTER_INVALID = "frontmatter_invalid"
WARNING_TITLE_MISSING = "title_missing"
WARNING_TAGS_INVALID = "tags_invalid"

_WIKI_LINK = re.compile(r"(?<!!)\[\[([^\]]+)\]\]")
_BOM = "\ufeff"
_DELIMITERS = frozenset({"---", "..."})


@dataclass(frozen=True, slots=True)
class FrontmatterParts:
    """frontmatter 原文与正文；`complete=False` 表示有起始分隔线但没闭合。"""

    frontmatter: str | None
    body: str
    has_frontmatter: bool
    complete: bool


@dataclass(frozen=True, slots=True)
class DocumentMeta:
    """索引与提交需要的元数据；`body` 只用于索引，不落盘。"""

    title: str
    tags: tuple[str, ...]
    warnings: tuple[str, ...]
    body: str
    has_frontmatter: bool


def split_frontmatter(text: str) -> FrontmatterParts:
    """按行切出 frontmatter 与正文；不修改正文内容。

    只认文件第一行的 `---`；闭合行可以是 `---` 或 `...`（YAML 文档结束符）。
    起始行存在但未闭合时返回 `complete=False`，由 `parse_metadata` 记 warning。
    """
    if text.startswith(_BOM):
        text = text[len(_BOM) :]
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return FrontmatterParts(frontmatter=None, body=text, has_frontmatter=False, complete=False)

    for index in range(1, len(lines)):
        if lines[index].strip() in _DELIMITERS:
            return FrontmatterParts(
                frontmatter="".join(lines[1:index]),
                body="".join(lines[index + 1 :]),
                has_frontmatter=True,
                complete=True,
            )
    return FrontmatterParts(frontmatter=None, body=text, has_frontmatter=True, complete=False)


def parse_metadata(text: str, *, fallback_title: str) -> DocumentMeta:
    """解析 frontmatter；任何异常都降级为 warning，不用它拒绝文档。"""
    parts = split_frontmatter(text)
    warnings: list[str] = []

    if not parts.has_frontmatter:
        warnings.append(WARNING_FRONTMATTER_MISSING)
        return DocumentMeta(
            title=fallback_title,
            tags=(),
            warnings=tuple(warnings),
            body=parts.body,
            has_frontmatter=False,
        )
    if not parts.complete:
        warnings.append(WARNING_FRONTMATTER_INVALID)
        return DocumentMeta(
            title=fallback_title,
            tags=(),
            warnings=tuple(warnings),
            body=parts.body,
            has_frontmatter=True,
        )

    assert parts.frontmatter is not None
    loaded = _load_yaml(parts.frontmatter)
    if loaded is None:
        data: dict[str, object] = {}
    elif isinstance(loaded, dict):
        data = {str(key): value for key, value in loaded.items()}
    else:
        warnings.append(WARNING_FRONTMATTER_INVALID)
        data = {}

    title, title_warning = _title_of(data.get("title"), fallback_title)
    if title_warning is not None:
        warnings.append(title_warning)
    tags, tags_warning = _tags_of(data.get("tags"))
    if tags_warning is not None:
        warnings.append(tags_warning)

    return DocumentMeta(
        title=title,
        tags=tags,
        warnings=tuple(_dedupe(warnings)),
        body=parts.body,
        has_frontmatter=True,
    )


def _load_yaml(raw: str) -> object:
    try:
        return yaml.safe_load(raw)
    except yaml.YAMLError:
        return _InvalidYaml


class _InvalidYamlType:
    """safe_load 失败时的哨兵，避免把 `None` 与「解析失败」混为一谈。"""


_InvalidYaml = _InvalidYamlType()


def _title_of(raw: object, fallback: str) -> tuple[str, str | None]:
    if isinstance(raw, str) and raw.strip():
        return raw.strip(), None
    return fallback, WARNING_TITLE_MISSING


def _tags_of(raw: object) -> tuple[tuple[str, ...], str | None]:
    if raw is None:
        return (), None
    if not isinstance(raw, list):
        return (), WARNING_TAGS_INVALID

    tags: list[str] = []
    invalid = False
    for item in raw:
        if isinstance(item, str) and item.strip():
            tags.append(item.strip())
        else:
            invalid = True
    return tuple(tags), (WARNING_TAGS_INVALID if invalid else None)


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            ordered.append(value)
    return ordered


def stem_of(path: str) -> str:
    """文件名 stem；`notes/a.md` → `a`，附件也按同一规则兜底。"""
    return PurePosixPath(path).stem


def wiki_links(text: str) -> list[tuple[int, str, str | None]]:
    links: list[tuple[int, str, str | None]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for matched in _WIKI_LINK.finditer(line):
            raw = matched.group(1)
            target, _, alias = raw.partition("|")
            target = target.split("#", 1)[0].strip()
            if not target:
                continue
            links.append((line_no, target, alias.strip() or None))
    return links
