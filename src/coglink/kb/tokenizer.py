"""FTS5 的正文预处理（P3-08；`11` §3.4）。

SQLite 的 `unicode61` 把连续汉字当成一个 token，直接拿「板卡」查不到「这块板卡支持网络」。
因此入库前把每段连续汉字展开成**原文 + 单字 + 双字 + 三字**，用空格分隔；查询侧只取
单字/双字（长查询取双字组合），这样两字词不依赖 trigram 的最短长度，也不会因为
长词里多出的三字组合把结果卡死。
"""

from __future__ import annotations

import re

__all__ = ["build_match_query", "tokenize_for_index", "tokenize_for_query"]

_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_LATIN = re.compile(r"[0-9A-Za-z]+")


def tokenize_for_index(text: str) -> list[str]:
    """入库 token：中文原文/单字/双字/三字，英文与数字按 unicode61 的词。"""
    tokens: list[str] = []
    cursor = 0
    for matched in _CJK.finditer(text):
        tokens.extend(_latin_tokens(text[cursor : matched.start()]))
        run = matched.group(0)
        tokens.append(run)
        tokens.extend(run)
        for size in (2, 3):
            tokens.extend(run[index : index + size] for index in range(len(run) - size + 1))
        cursor = matched.end()
    tokens.extend(_latin_tokens(text[cursor:]))
    return _dedupe(tokens)


def tokenize_for_query(text: str) -> list[str]:
    """查询 token：中文单字/双字，英文与数字保持整词。"""
    tokens: list[str] = []
    cursor = 0
    for matched in _CJK.finditer(text):
        tokens.extend(_latin_tokens(text[cursor : matched.start()]))
        run = matched.group(0)
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[index : index + 2] for index in range(len(run) - 1))
        cursor = matched.end()
    tokens.extend(_latin_tokens(text[cursor:]))
    return _dedupe(tokens)


def build_match_query(text: str) -> str | None:
    """把用户输入变成 FTS5 查询串；每个 token 加引号，避免 MATCH 语法注入。"""
    tokens = tokenize_for_query(text)
    if not tokens:
        return None
    return " ".join(_quote(token) for token in tokens)


def _latin_tokens(fragment: str) -> list[str]:
    return [token.lower() for token in _LATIN.findall(fragment)]


def _quote(token: str) -> str:
    return '"' + token.replace('"', '""') + '"'


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            ordered.append(value)
    return ordered
