"""ID 生成（`07` §2.3、`11` §一）。

全系统 ID 用 ULID；禁止用时间戳单独作为主键。前缀形式取自 `11` §一 与 `05` §3.1.1。
ULID 用标准库实现（Crockford Base32，48 位毫秒时间 + 80 位随机），不引第三方依赖。
"""

from __future__ import annotations

import secrets
import time

#: Crockford Base32，去掉 I / L / O / U。
_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_TIMESTAMP_BITS = 48
_RANDOM_BITS = 80
_ENCODED_LENGTH = 26


def _encode(value: int, length: int) -> str:
    chars = [""] * length
    for index in range(length - 1, -1, -1):
        chars[index] = _ALPHABET[value & 0x1F]
        value >>= 5
    return "".join(chars)


def new_ulid(timestamp_ms: int | None = None) -> str:
    """生成 26 字符 ULID。

    `timestamp_ms` 只用于测试与回放，业务代码一律用当前时间。
    """
    if timestamp_ms is None:
        timestamp_ms = int(time.time() * 1000)
    if not 0 <= timestamp_ms < (1 << _TIMESTAMP_BITS):
        raise ValueError(f"时间戳超出 ULID 的 48 位范围：{timestamp_ms}")
    randomness = secrets.randbits(_RANDOM_BITS)
    return _encode((timestamp_ms << _RANDOM_BITS) | randomness, _ENCODED_LENGTH)


def ulid_timestamp_ms(value: str) -> int:
    """从 ULID 取回毫秒时间戳（测试与排查用）。"""
    if len(value) != _ENCODED_LENGTH:
        raise ValueError(f"ULID 长度必须是 {_ENCODED_LENGTH}：{value!r}")
    decoded = 0
    for char in value.upper():
        index = _ALPHABET.find(char)
        if index < 0:
            raise ValueError(f"ULID 含非法字符：{char!r}")
        decoded = (decoded << 5) | index
    return decoded >> _RANDOM_BITS


def new_request_id() -> str:
    """`05` §一.4：一次调用的全链路关联 ID，由 local-client 入口生成。"""
    return f"req-{new_ulid()}"


def new_task_id() -> str:
    return f"task-{new_ulid()}"


def new_conn_id() -> str:
    return f"conn-{new_ulid()}"


def new_release_id() -> str:
    """`11` §一：release 用 `rel_` 前缀。"""
    return f"rel_{new_ulid()}"


def new_submission_id() -> str:
    """`11` §一：submission 用 `sub_` 前缀。"""
    return f"sub_{new_ulid()}"


def new_device_id() -> str:
    """`05` §3.1.1：`dev-` + 32 位小写 hex（不是 ULID）。"""
    return f"dev-{secrets.token_hex(16)}"


#: `05` §3.1.1：`device_code` 是 3 组 4 位 Crockford Base32（60 bit）。
_DEVICE_CODE_GROUPS = 3
_DEVICE_CODE_GROUP_SIZE = 4


def new_device_code() -> str:
    """生成人读的设备码 `XXXX-XXXX-XXXX`（`05` §3.1.1）。

    字母表与 ULID 共用一份（都已去掉 I/L/O/U）：现场报障靠口述与抄写，
    `0/O`、`1/I/L` 混淆是真实的故障源。唯一性不靠这里，靠 `principal.device_code`
    的 UNIQUE 约束——撞码由调用方重新生成再插。
    """
    size = _DEVICE_CODE_GROUPS * _DEVICE_CODE_GROUP_SIZE
    chars = "".join(secrets.choice(_ALPHABET) for _ in range(size))
    step = _DEVICE_CODE_GROUP_SIZE
    return "-".join(chars[index : index + step] for index in range(0, size, step))
