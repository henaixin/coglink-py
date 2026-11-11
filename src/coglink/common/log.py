"""结构化日志（`08` §八）：JSON Lines、固定字段、出口统一脱敏。

`08` §八 只给了一张表，逐条落到这里：

| 约定 | 落法 |
|---|---|
| JSON Lines | `JsonFormatter` 一行一个对象，`separators=(",",":")` |
| 八个固定字段 | `ts` / `level` / `component` / `message` 恒有，四个上下文按需出现 |
| 轮转单文件 20 MiB、保留 5 份 | `RotatingFileHandler(maxBytes=20 MiB, backupCount=5)` |
| 级别 `debug/info/warning/error` | `configure_logging(level=...)`，四个名字之外一律拒绝 |
| 排障按 `request_id` 串联 | `bind_context(request_id=...)`，HTTP 中间件与 WS 各绑一次 |

两个刻意的取舍：

1. **上下文用 `ContextVar` 而不是往 `LogRecord` 里塞全局**：同一进程里并发处理多台设备时，
   `request_id` 必须跟着当前协程走，否则日志会串线。
2. **没有上下文字段就整键省略，不写 `null`**：`task_id` 只在任务链路存在，
   塞 `"task_id": null` 会让「按字段存在与否」的检索失效。
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Final

from coglink.common.redact import redact, redact_text
from coglink.common.time import to_rfc3339

__all__ = [
    "CONTEXT_FIELDS",
    "DEFAULT_BACKUP_COUNT",
    "DEFAULT_MAX_BYTES",
    "FIELDS_ATTR",
    "LEVELS",
    "LOGGER_NAME",
    "StructuredLogger",
    "bind_context",
    "configure_logging",
    "current_context",
    "get_logger",
]

#: `08` §八：单文件 20 MiB，保留 5 份。
DEFAULT_MAX_BYTES: Final = 20 * 1024 * 1024
DEFAULT_BACKUP_COUNT: Final = 5

#: 本项目所有 logger 的公共前缀：`configure_logging` 只挂这一个 handler，
#: 各模块用 `get_logger(__name__)` 取子 logger，天然继承级别与 handler。
LOGGER_NAME: Final = "coglink"

#: `LogRecord` 上承载结构化字段的属性名。用独立键而不是散在 record 上，
#: 是为了不与 `LogRecord` 自带属性（`module` / `name` / `args`…）撞名。
FIELDS_ATTR: Final = "coglink_fields"

#: `08` §八 表格里除 `ts/level/component/message` 之外的四个上下文字段。
CONTEXT_FIELDS: Final[tuple[str, ...]] = ("request_id", "task_id", "device_id", "code")

#: 四个级别名 → 标准库级别。`08` §八 只允许这四个。
LEVELS: Final[Mapping[str, int]] = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}

_HANDLER_MARK: Final = "_coglink_owned"

_context: ContextVar[Mapping[str, object] | None] = ContextVar("coglink_log_context", default=None)
_component: ContextVar[str] = ContextVar("coglink_log_component", default="coglink")


def current_context() -> dict[str, object]:
    """当前协程绑定的上下文字段（副本，调用方改了也不影响其它协程）。"""
    return dict(_context.get() or {})


@contextmanager
def bind_context(**fields: object) -> Iterator[None]:
    """在块内给所有日志附加字段；退出即恢复，异常路径也恢复。

    用 `ContextVar.set/reset` 而不是手工赋值：`reset` 会精确回到进入时的快照，
    嵌套绑定（WS 注册里再绑 device_id）不会把外层的 `request_id` 丢掉。
    """
    token = _context.set({**(_context.get() or {}), **fields})
    try:
        yield
    finally:
        _context.reset(token)


class JsonFormatter(logging.Formatter):
    """把 `LogRecord` 压成一行 JSON，并在出口统一脱敏。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": to_rfc3339(datetime.fromtimestamp(record.created, tz=UTC)),
            "level": record.levelname.lower(),
            "component": _component.get(),
        }
        context = _context.get() or {}
        for name in CONTEXT_FIELDS:
            # 记录自带的同名字段优先（`extra={"request_id": ...}`），其次才是上下文。
            value = getattr(record, name, None)
            if value is None:
                value = context.get(name)
            if value is not None:
                payload[name] = redact(value, key=name)
        payload["message"] = redact_text(record.getMessage())

        fields = getattr(record, FIELDS_ATTR, None)
        if isinstance(fields, Mapping):
            for key, value in fields.items():
                payload[str(key)] = redact(value, key=str(key))

        if record.exc_info is not None and not isinstance(record.exc_info, bool):
            # 堆栈同样过一遍文本脱敏：异常消息里经常带着连接串或 Authorization。
            payload["error"] = redact_text(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


class StructuredLogger:
    """`logger.info("msg", device_id=..., code=...)` 的薄封装。

    只做三件事：级别预检、字段塞进 `extra`、出口脱敏。不做字符串拼接——
    一旦允许 `f"token={token}"`，脱敏就只能靠运气。
    """

    __slots__ = ("_name",)

    def __init__(self, name: str) -> None:
        self._name = name

    def debug(self, message: str, **fields: object) -> None:
        self._log(logging.DEBUG, message, fields, exc_info=False)

    def info(self, message: str, **fields: object) -> None:
        self._log(logging.INFO, message, fields, exc_info=False)

    def warning(self, message: str, **fields: object) -> None:
        self._log(logging.WARNING, message, fields, exc_info=False)

    def error(self, message: str, **fields: object) -> None:
        self._log(logging.ERROR, message, fields, exc_info=False)

    def exception(self, message: str, **fields: object) -> None:
        """在 `except` 块里用：附带当前异常的堆栈（`error` 字段）。"""
        self._log(logging.ERROR, message, fields, exc_info=True)

    def _log(
        self, level: int, message: str, fields: Mapping[str, object], *, exc_info: bool
    ) -> None:
        logger = logging.getLogger(self._name)
        if not logger.isEnabledFor(level):
            return
        logger.log(
            level,
            message,
            # `exc_info=False` 会被原样写进 `LogRecord.exc_info`，formatter 再拿它去取堆栈就会
            # `TypeError: 'bool' object is not subscriptable`；不记录时只能传 `None`。
            exc_info=True if exc_info else None,
            extra={FIELDS_ATTR: dict(fields)},
            stacklevel=3,
        )


def get_logger(name: str) -> StructuredLogger:
    """取子 logger。`__name__` 已经带 `coglink.` 前缀时不再重复加。"""
    full = name if name.startswith(f"{LOGGER_NAME}.") else f"{LOGGER_NAME}.{name}"
    return StructuredLogger(full)


def _level_of(level: str) -> int:
    numeric = LEVELS.get(level.strip().lower())
    if numeric is None:
        allowed = " / ".join(LEVELS)
        raise ValueError(f"日志级别必须是 {allowed} 之一，实际是 {level!r}（`08` §八）")
    return numeric


def configure_logging(
    *,
    component: str,
    level: str = "info",
    log_dir: str | Path | None = None,
    stream: bool = False,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
) -> None:
    """装好本进程的日志出口。重复调用只替换自己装的 handler，不会叠加。

    `log_dir` 为空表示只走 stderr / journald（`08` §八「生产可接 journald」）；
    文件出口按 `{component}.log` 命名，轮转参数就是表格里的 20 MiB × 5。
    """
    numeric = _level_of(level)
    _component.set(component)

    logger = logging.getLogger(LOGGER_NAME)
    for existing in list(logger.handlers):
        if getattr(existing, _HANDLER_MARK, False):
            logger.removeHandler(existing)
            existing.close()
    logger.setLevel(numeric)
    # 保留向上传播：pytest 的 caplog 与 journald 之外的宿主 handler 都挂在 root 上。
    logger.propagate = True

    formatter = JsonFormatter()
    if log_dir is not None:
        directory = Path(log_dir)
        directory.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            directory / f"{component}.log",
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        setattr(file_handler, _HANDLER_MARK, True)
        logger.addHandler(file_handler)

    if stream:
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.setFormatter(formatter)
        setattr(stream_handler, _HANDLER_MARK, True)
        logger.addHandler(stream_handler)
