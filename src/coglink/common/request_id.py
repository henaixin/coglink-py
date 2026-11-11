"""`request_id` 的生成与透传（`03` §1.2、`05` §六、§七.2）。

规则只有三条，全部来自文档：

1. 入口生成：`request_id` 由 local-client 入口生成，形态是 `req-` + ULID（`03` §1.2 示例）。
2. 不得改写：center 不得改写，edge-agent 只透传（`05` §七.2）。因此合法值一律原样返回。
3. 未带则生成：请求可带 `X-Request-ID`，未带则服务端生成，响应必须回写（`05` §六）。

格式不合法的值按「未带」处理——它不是一个 `request_id`，无从透传；同时**不回显**原值，
避免把调用方可控的任意字符串带进错误对象与日志。
"""

from __future__ import annotations

from coglink.common.ids import new_request_id

__all__ = ["REQUEST_ID_HEADER", "coerce_request_id", "is_request_id", "new_request_id"]

#: `05` §六：请求头与响应头的字段名。
REQUEST_ID_HEADER = "X-Request-ID"

_PREFIX = "req-"
_ULID_LENGTH = 26
#: Crockford Base32，去掉 I / L / O / U（与 `common/ids.py` 同一张表）。
_ALPHABET = frozenset("0123456789ABCDEFGHJKMNPQRSTVWXYZ")


def is_request_id(value: str | None) -> bool:
    """是否是合法的 `req-<ULID>`。

    只做形态校验：前缀小写、后缀 26 位 Crockford Base32 大写字母与数字。
    """
    if not isinstance(value, str):
        return False
    if not value.startswith(_PREFIX):
        return False
    suffix = value[len(_PREFIX) :]
    if len(suffix) != _ULID_LENGTH:
        return False
    return all(char in _ALPHABET for char in suffix)


def coerce_request_id(raw: str | None) -> str:
    """取用调用方给的 `request_id`；缺失或格式非法时生成一个新的。"""
    if raw is not None and is_request_id(raw):
        return raw
    return new_request_id()
