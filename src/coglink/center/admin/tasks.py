"""任务审计与管理员只读查询（P2-08；`04` §7、`11` §3.2、`05` §六）。

两件事，都在**已有**三张表上做，不新增迁移、不加列、不加索引：

1. **审计查询**：把一个任务的 `task` 行 + `task_event` 时间线拼成一份可判读的记录。
   `task_event` 是 P2-02 / P2-03 已经在写的，本模块**只读**。
2. **统一分页**（`05` §六）：`limit` 默认 50、最大 200，`cursor` 不透明、`next_cursor`
   回传。**九维过滤不在本轮**（§5 第 11 条），只给 `status` / `device_id` 两个等值收窄。

三条边界：

- **游标是不透明的**，但绝不接受任意串：格式解析失败一律 `E_INVALID_PARAMS`，
  不「尽力而为地猜」——猜错会静默返回另一段数据，比报错糟得多（ADMIN-014）。
- **`limit=0` 与 `limit>200` 都是参数错误**，不静默夹到边界值。夹边界会让调用方
  以为自己拿到了 0 条 / 200 条，而实际语义被改写了。
- **只读**：`POST .../cancel` 属 P4-02（§3 越界清单），这里一条写路由都不挂。
"""

from __future__ import annotations

import base64
import binascii
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.redact import redact_text, redact_values
from coglink.common.time import parse_rfc3339
from coglink.protocol.errors import ErrorCode

#: `05` §六：分页默认 50、最大 200。
DEFAULT_LIMIT: Final = 50
MAX_LIMIT: Final = 200

#: 允许的过滤维度。九维过滤属 `04` 的愿景，本轮只这两条（§5 第 11 条）。
ALLOWED_FILTERS: Final[frozenset[str]] = frozenset({"status", "device_id"})

#: `11` §4.1 的 8 个终态/在飞状态，供 `status` 过滤与输出校验用。
TASK_STATUSES: Final[tuple[str, ...]] = (
    "pending",
    "dispatched",
    "running",
    "succeeded",
    "failed",
    "timeout_not_started",
    "timeout_unknown",
    "cancelled",
)


# --------------------------------------------------------------------- 分页


class CursorError(ValueError):
    """游标不可解析。消息直接进 `E_INVALID_PARAMS`。"""


def encode_cursor(created_at: str, task_id: str) -> str:
    """游标 = `(created_at, task_id)` 的 base64。

    带 `task_id` 是因为 `created_at` 可能重复（同一毫秒两笔任务），
    单靠时间会漏页或重页。这是 keyset 分页，不是 `OFFSET`——后者在翻页期间
    有新任务写入时会漂移。
    """
    raw = json.dumps({"t": created_at, "i": task_id}, separators=(",", ":"), sort_keys=True)
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def decode_cursor(cursor: str) -> tuple[str, str]:
    """解析游标。任何不合规都抛 `CursorError`，不猜。"""
    if not cursor:
        raise CursorError("cursor 不能为空")
    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, UnicodeEncodeError, ValueError) as exc:
        raise CursorError("cursor 不是合法的 base64url") from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CursorError("cursor 内容不是合法 JSON") from exc
    if not isinstance(payload, dict):
        raise CursorError("cursor 内容必须是对象")
    created_at = payload.get("t")
    task_id = payload.get("i")
    if not isinstance(created_at, str) or not created_at:
        raise CursorError("cursor 缺少 t")
    if not isinstance(task_id, str) or not task_id:
        raise CursorError("cursor 缺少 i")
    return created_at, task_id


def normalize_limit(limit: int | None) -> int:
    """`limit` 校验：缺省 50；`0`、负数、`>200` 一律 `E_INVALID_PARAMS`。

    **不夹边界**。夹到 200 会让调用方以为「我要 1000 你给了我 1000」，
    而实际只拿到 200，还以为是全部。
    """
    if limit is None:
        return DEFAULT_LIMIT
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise CogLinkError(ErrorCode.E_INVALID_PARAMS, "limit 必须是整数")
    if limit < 1:
        raise CogLinkError(ErrorCode.E_INVALID_PARAMS, f"limit 必须 ≥ 1，实际 {limit}")
    if limit > MAX_LIMIT:
        raise CogLinkError(ErrorCode.E_INVALID_PARAMS, f"limit 最大 {MAX_LIMIT}，实际 {limit}")
    return limit


def _non_empty(value: str, field: str) -> str:
    """空串不是「不过滤」，是参数写错——明确报错，避免静默返回空页。"""
    if not value:
        raise CogLinkError(ErrorCode.E_INVALID_PARAMS, f"{field} 不能为空")
    return value


def _optional_time(value: str | None, field: str) -> datetime | None:
    """RFC 3339 时间过滤；非法值明确 400，不猜、不静默忽略。"""
    if value is None:
        return None
    try:
        return parse_rfc3339(value)
    except ValueError as exc:
        raise CogLinkError(ErrorCode.E_INVALID_PARAMS, f"{field} 不是合法的 RFC 3339 时间") from exc


#: `code` 过滤值的长度上限。库里可能有历史/上游码（例如 `E_TIMEOUT`），
#: 不在当前 `ErrorCode` 枚举里也仍是合法的查询值；只挡住空串与异常长的垃圾输入。
MAX_CODE_LENGTH: Final = 64


def _validate_code_filter(code: str) -> None:
    """`code` 只做非空 + 长度上限校验，不要求属于当前枚举。

    查询走参数化 SQL，未知码只会命中 0 条，不存在注入风险。把枚举当白名单会把
    库里真实存在的历史码（如 `E_TIMEOUT`）误判成参数错误，让 `failed + code` 这类
    最自然的组合查询直接 400。
    """
    if not code:
        raise CogLinkError(ErrorCode.E_INVALID_PARAMS, "code 不能为空")
    if len(code) > MAX_CODE_LENGTH:
        raise CogLinkError(ErrorCode.E_INVALID_PARAMS, f"code 最长 {MAX_CODE_LENGTH} 字符")


# --------------------------------------------------------------------- 记录


@dataclass(frozen=True, slots=True)
class TaskRecord:
    """一个任务的完整审计视图。字段名与 `11` §3.2 的列一一对应，不另起别名。"""

    task_id: str
    request_id: str
    client_id: str
    device_id: str
    conn_id: str
    action: str
    status: str
    outcome: str | None
    error_code: str | None
    exit_code: int | None
    duration_ms: int | None
    cancel_requested_at: str | None
    created_at: str
    dispatched_at: str | None
    started_at: str | None
    last_progress_at: str | None
    expires_at: str
    finished_at: str | None
    events: tuple[dict[str, object], ...] = ()

    def to_wire(self) -> dict[str, object]:
        """列表视图：**不含** `params_redacted_json` 与事件（列表要小，够判断就行）。"""
        return {
            "task_id": self.task_id,
            "request_id": self.request_id,
            "device_id": self.device_id,
            "conn_id": self.conn_id,
            "action": self.action,
            "status": self.status,
            "outcome": self.outcome,
            "error_code": self.error_code,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "created_at": self.created_at,
            "dispatched_at": self.dispatched_at,
            "finished_at": self.finished_at,
        }

    def to_detail_wire(self) -> dict[str, object]:
        """详情视图：补 `params_redacted_json`、`cancel_requested_at`、事件时间线。

        `params` 用的是**库里已脱敏**的那份（`params_redacted_json`），不是原文——
        原件从来没落过库，这里也没有办法"顺便"给出来。
        """
        payload = self.to_wire()
        payload.update(
            {
                "client_id": self.client_id,
                "started_at": self.started_at,
                "last_progress_at": self.last_progress_at,
                "expires_at": self.expires_at,
                "cancel_requested_at": self.cancel_requested_at,
                "events": list(self.events),
            }
        )
        return payload


# --------------------------------------------------------------------- 查询


class TaskAudit:
    """任务查询与审计。**只读**，只有 `SELECT`。"""

    def __init__(self, writer: SingleWriter) -> None:
        self._writer = writer

    async def list_tasks(
        self,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        task_id: str | None = None,
        device_id: str | None = None,
        action: str | None = None,
        status: str | None = None,
        code: str | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> dict[str, object]:
        """`GET /api/v1/admin/tasks` 的返回体。

        排序固定 `created_at DESC, task_id DESC`——与索引 `idx_task_device_time`
        的方向一致，且**稳定**：没有稳定排序的 keyset 分页会漏页。

        六维过滤（ADMIN-006）：`task_id` / `device_id` / `action` / `status` / `code`
        / 时间范围。空串一律按参数错误处理，不降级为「不过滤」。
        """
        size = normalize_limit(limit)
        where: list[str] = []
        params: list[object] = []

        if task_id is not None:
            where.append("task_id = ?")
            params.append(_non_empty(task_id, "task_id"))
        if device_id is not None:
            where.append("device_id = ?")
            params.append(_non_empty(device_id, "device_id"))
        if action is not None:
            where.append("action = ?")
            params.append(_non_empty(action, "action"))
        if status is not None:
            if status not in TASK_STATUSES:
                raise CogLinkError(ErrorCode.E_INVALID_PARAMS, f"未知 status：{status}")
            where.append("status = ?")
            params.append(status)
        if code is not None:
            _validate_code_filter(code)
            where.append("error_code = ?")
            params.append(code)

        start = _optional_time(since, "since")
        end = _optional_time(until, "until")
        if start is not None and end is not None and start > end:
            raise CogLinkError(ErrorCode.E_INVALID_PARAMS, "until 不能早于 since")
        if start is not None:
            where.append("created_at >= ?")
            params.append(start)
        if end is not None:
            where.append("created_at <= ?")
            params.append(end)

        filter_where = list(where)
        filter_params = list(params)
        if cursor is not None:
            try:
                bound_at, bound_id = decode_cursor(cursor)
            except CursorError as exc:
                raise CogLinkError(ErrorCode.E_INVALID_PARAMS, f"cursor 非法：{exc}") from exc
            # keyset：严格小于上一个 (created_at, task_id) 的那一段。
            where.append("(created_at < ? OR (created_at = ? AND task_id < ?))")
            params.extend([bound_at, bound_at, bound_id])

        clause = f" WHERE {' AND '.join(where)}" if where else ""
        count_clause = f" WHERE {' AND '.join(filter_where)}" if filter_where else ""
        # 多取一行用来判断还有没有下一页，避免额外 COUNT。
        rows = await self._writer.fetch_all(
            "SELECT task_id, request_id, client_id, device_id, conn_id, action, status, outcome,"
            " error_code, exit_code, duration_ms, cancel_requested_at, created_at, dispatched_at,"
            " started_at, last_progress_at, expires_at, finished_at"
            f" FROM task{clause} ORDER BY created_at DESC, task_id DESC LIMIT ?",
            (*params, size + 1),
        )
        count_row = await self._writer.fetch_one(
            f"SELECT COUNT(*) AS total FROM task{count_clause}", tuple(filter_params)
        )

        has_more = len(rows) > size
        page = rows[:size]
        next_cursor: str | None = None
        if has_more and page:
            last = page[-1]
            next_cursor = encode_cursor(str(last["created_at"]), str(last["task_id"]))

        return {
            "tasks": [_row_to_record(row).to_wire() for row in page],
            "total": int(count_row["total"]) if count_row is not None else 0,
            "next_cursor": next_cursor,
            "limit": size,
        }

    async def get_task(self, task_id: str) -> dict[str, object]:
        """`GET /api/v1/admin/tasks/{task_id}`：含事件时间线、错误与输出摘要。

        `error_json` / `task_output.head|tail` / 事件 `data_json` 都是**自由文本**，
        出口按值脱敏（`redact_values`），不依赖键名。
        """
        row = await self._writer.fetch_one(
            "SELECT task_id, request_id, client_id, device_id, conn_id, action, status, outcome,"
            " error_code, error_json, exit_code, duration_ms, cancel_requested_at, created_at,"
            " dispatched_at, started_at, last_progress_at, expires_at, finished_at,"
            " params_redacted_json"
            " FROM task WHERE task_id = ?",
            (task_id,),
        )
        if row is None:
            raise CogLinkError(
                ErrorCode.E_NOT_FOUND,
                f"任务 {task_id} 不存在",
                hint="用 GET /api/v1/admin/tasks 列出可见任务",
            )
        events = await self._events(task_id)
        payload = _row_to_record(row, events=events).to_detail_wire()
        # 已脱敏的参数是库里那一份，原样回传（它本来就是给排查看的投影）。
        payload["params"] = redact_values(json.loads(str(row["params_redacted_json"])))
        error = _parse_redacted_json(row["error_json"])
        payload["error"] = error
        payload["error_json"] = error
        payload["code"] = None if row["error_code"] is None else str(row["error_code"])
        payload["output"] = await self._output(task_id)
        return payload

    async def _output(self, task_id: str) -> dict[str, object] | None:
        """输出摘要：head / tail 按值脱敏；size 与 md5 保留原始完整性元数据。"""
        row = await self._writer.fetch_one(
            "SELECT head, tail, md5, size FROM task_output WHERE task_id = ?", (task_id,)
        )
        if row is None:
            return None
        return {
            "head": _blob_text(row["head"]),
            "tail": _blob_text(row["tail"]),
            "md5": None if row["md5"] is None else str(row["md5"]),
            "size": int(row["size"]) if isinstance(row["size"], int) else 0,
        }

    async def _events(self, task_id: str) -> list[dict[str, object]]:
        """事件时间线，按写入顺序升序。

        `data_json` 解析失败不抛：审计数据里出现一条坏行，不该让整次查询失败——
        把原文放进 `raw` 供排查，这正是审计的用途。
        """
        rows = await self._writer.fetch_all(
            "SELECT event_id, event_type, phase, data_json, created_at"
            " FROM task_event WHERE task_id = ? ORDER BY created_at, event_id",
            (task_id,),
        )
        events: list[dict[str, object]] = []
        for row in rows:
            raw = str(row["data_json"])
            try:
                parsed: object = json.loads(raw)
            except json.JSONDecodeError:
                parsed = {"raw": redact_text(raw)}
            events.append(
                {
                    "event_id": str(row["event_id"]),
                    "event_type": str(row["event_type"]),
                    "phase": row["phase"],
                    "data": redact_values(parsed),
                    "created_at": str(row["created_at"]),
                }
            )
        return events


def _parse_redacted_json(raw: object) -> object:
    """把库里的自由文本 JSON 解析后按值脱敏；解析失败也保留脱敏后的原文。"""
    if raw is None:
        return None
    text = str(raw)
    try:
        parsed: object = json.loads(text)
    except json.JSONDecodeError:
        return {"raw": redact_text(text)}
    return redact_values(parsed)


def _blob_text(value: object) -> str:
    """BLOB → 文本 → 按值脱敏。非法 UTF-8 用替换字符，不让一条坏输出导致整次查询失败。"""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return redact_text(value.decode("utf-8", errors="replace"))
    return redact_text(str(value))


def _row_to_record(
    row: sqlite3.Row, *, events: list[dict[str, object]] | None = None
) -> TaskRecord:
    """把一行 `task` 投影成记录。`str()` / `int()` 只做收窄，不做语义改写。"""
    exit_code = row["exit_code"]
    duration_ms = row["duration_ms"]
    return TaskRecord(
        task_id=str(row["task_id"]),
        request_id=str(row["request_id"]),
        client_id=str(row["client_id"]),
        device_id=str(row["device_id"]),
        conn_id=str(row["conn_id"]),
        action=str(row["action"]),
        status=str(row["status"]),
        outcome=None if row["outcome"] is None else str(row["outcome"]),
        error_code=None if row["error_code"] is None else str(row["error_code"]),
        exit_code=exit_code if isinstance(exit_code, int) else None,
        duration_ms=duration_ms if isinstance(duration_ms, int) else None,
        cancel_requested_at=(
            None if row["cancel_requested_at"] is None else str(row["cancel_requested_at"])
        ),
        created_at=str(row["created_at"]),
        dispatched_at=None if row["dispatched_at"] is None else str(row["dispatched_at"]),
        started_at=None if row["started_at"] is None else str(row["started_at"]),
        last_progress_at=(
            None if row["last_progress_at"] is None else str(row["last_progress_at"])
        ),
        expires_at=str(row["expires_at"]),
        finished_at=None if row["finished_at"] is None else str(row["finished_at"]),
        events=tuple(events or ()),
    )
