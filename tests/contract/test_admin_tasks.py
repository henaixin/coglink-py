"""ADMIN-014：分页边界（`10` L178，本轮提前到 R2，见 `specs/R2-P2.md` 注 10）。

判据原文：「limit=0、limit>200、坏 cursor 均安全报错或规范处理」。

「安全报错或规范处理」给了两条合法路径，本项目选**报错**：
夹边界（`limit=0` 当 1、`limit=500` 当 200）会让调用方以为自己拿到了 0 条 / 500 条，
而实际语义被悄悄改写——这比明确报错更难排查。因此：

| 输入 | 结果 |
|---|---|
| `limit` 缺省 | 50（`05` §六 默认值） |
| `limit=1` / `limit=200` | 正常处理（闭区间两端都合法） |
| `limit=0` / 负数 | `E_INVALID_PARAMS`（400） |
| `limit=201` / 极大值 | `E_INVALID_PARAMS`（400） |
| 非整数的 `limit` | 框架 422 或 `E_INVALID_PARAMS`，**不得** 500 |
| 坏 cursor（非 base64 / 非 JSON / 缺字段） | `E_INVALID_PARAMS`（400） |
| 合法 cursor | 正常续页 |

错误体必须是统一错误对象（`{"error": {...}}`），不是框架默认的 `{"detail": ...}`——
`ERR-005` 要求调用方只按 body 里的 `code` 判断。
"""

from __future__ import annotations

import base64
import json

import pytest
from starlette.testclient import TestClient

from coglink.center.admin.tasks import normalize_limit
from coglink.common.errors import CogLinkError
from coglink.protocol.errors import ErrorCode

TASKS_PATH = "/api/v1/admin/tasks"


def _get(client: TestClient, headers: dict[str, str], **params: object) -> object:
    return client.get(TASKS_PATH, headers=headers, params=params)


def _cursor_bytes(payload: object) -> str:
    """把任意对象编成游标形状（只做 base64url，不做合法性保证）。"""
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


# --------------------------------------------------------------------- limit 边界


def test_admin_014_default_limit_is_fifty(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """不传 `limit`：按 `05` §六 的默认 50 处理，并把生效值回显。"""
    response = _get(center, admin_headers)

    assert response.status_code == 200  # type: ignore[union-attr]
    assert response.json()["limit"] == 50  # type: ignore[union-attr]


@pytest.mark.parametrize("limit", [1, 50, 199, 200])
def test_admin_014_accepts_boundary_values(
    center: TestClient, admin_headers: dict[str, str], limit: int
) -> None:
    """闭区间两端（1 与 200）都是合法值——边界不能「差一」。"""
    response = _get(center, admin_headers, limit=limit)

    assert response.status_code == 200  # type: ignore[union-attr]
    assert response.json()["limit"] == limit  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("limit", "reason"),
    [
        ("0", "下限为 0"),
        ("-1", "负数"),
        ("-999", "大负数"),
        ("201", "上限 +1"),
        ("1000", "远超上限"),
        ("999999999", "极大值"),
    ],
)
def test_admin_014_rejects_out_of_range_limit(
    center: TestClient, admin_headers: dict[str, str], limit: str, reason: str
) -> None:
    """`limit=0` 与 `limit>200` 均**安全报错**，且是统一错误对象。"""
    response = _get(center, admin_headers, limit=limit)

    assert response.status_code == 400, f"{reason} 应当 400，实际 {response.status_code}"
    body = response.json()  # type: ignore[union-attr]
    assert "error" in body, "错误体必须是统一错误对象"
    assert body["error"]["code"] == "E_INVALID_PARAMS"
    assert body["error"]["retryable"] is False
    assert "limit" in body["error"]["message"], "错误信息要指出是哪个参数"


@pytest.mark.parametrize("limit", ["abc", "1.5", "", " "])
def test_admin_014_non_integer_limit_never_500s(
    center: TestClient, admin_headers: dict[str, str], limit: str
) -> None:
    """非整数的 `limit`：框架 422 或 `E_INVALID_PARAMS` 都算安全，**绝不能 500**。"""
    response = _get(center, admin_headers, limit=limit)

    assert response.status_code in (400, 422), f"实际 {response.status_code}"
    assert response.status_code != 500


def test_admin_014_boolean_limit_is_not_silently_coerced() -> None:
    """`limit=True` 不能被当 1 用（防御性校验，直连 Python 调用时才走得到）。

    Python 中 `True == 1`，若只判 `isinstance(limit, int)`，`True` 会被当成合法
    的 1 悄悄放行。HTTP 层因为声明了 `limit: int | None`，`"true"` 在框架层就被
    拦成 422，永远到不了这里——所以这条守卫是给**内部调用方**准备的，必须单测。
    """
    for value in (True, False):
        with pytest.raises(CogLinkError) as excinfo:
            normalize_limit(value)
        assert excinfo.value.code is ErrorCode.E_INVALID_PARAMS
        assert "整数" in excinfo.value.message


# ------------------------------------------------------------------- 过滤参数


def test_admin_014_empty_device_id_is_rejected(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """空串 `device_id` 不是「不过滤」，是参数写错——明确 400。

    空串若被当成过滤条件，SQL 会变成 `device_id = ''` 返回 0 条，
    调用方会误以为「这台设备没有任务」，而真相是它压根没传设备号。
    """
    response = _get(center, admin_headers, device_id="")

    assert response.status_code == 400, f"实际 {response.status_code}"
    body = response.json()  # type: ignore[union-attr]
    assert body["error"]["code"] == "E_INVALID_PARAMS"
    assert "device_id" in body["error"]["message"]


def test_admin_014_unknown_status_is_rejected(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """未知 `status` 直接报错，**不**降级成「不过滤」——静默降级会掩盖拼写错误。"""
    response = _get(center, admin_headers, status="not-a-status")

    assert response.status_code == 400, f"实际 {response.status_code}"
    body = response.json()  # type: ignore[union-attr]
    assert body["error"]["code"] == "E_INVALID_PARAMS"
    assert "status" in body["error"]["message"]


# --------------------------------------------------------------------- cursor 边界


@pytest.mark.parametrize(
    ("cursor", "reason"),
    [
        ("not-base64!!!", "含非法字符"),
        ("%%%%", "百分号"),
        ("中文游标", "非 ASCII"),
        ("YWJj", "合法 base64 但不是 JSON（'abc'）"),
        (_cursor_bytes([1, 2, 3]), "JSON 数组"),
        (_cursor_bytes("string"), "JSON 字符串"),
        (_cursor_bytes({"i": "t-1"}), "缺 t"),
        (_cursor_bytes({"t": "2026-01-01T00:00:00.000Z"}), "缺 i"),
        (_cursor_bytes({"t": "", "i": "t-1"}), "t 为空"),
        (_cursor_bytes({"t": "2026-01-01T00:00:00.000Z", "i": ""}), "i 为空"),
        (_cursor_bytes({"t": 1, "i": "t-1"}), "t 不是字符串"),
        (_cursor_bytes({"t": "2026-01-01T00:00:00.000Z", "i": 2}), "i 不是字符串"),
    ],
)
def test_admin_014_rejects_bad_cursor(
    center: TestClient, admin_headers: dict[str, str], cursor: str, reason: str
) -> None:
    """坏 cursor 一律 `E_INVALID_PARAMS`，**不「尽力而为地猜」**。

    猜错会静默返回另一段数据——调用方以为翻到了下一页，其实跳过了几百条。报错是
    唯一安全的选择。
    """
    response = _get(center, admin_headers, cursor=cursor)

    assert response.status_code == 400, f"{reason} 应当 400，实际 {response.status_code}"
    body = response.json()  # type: ignore[union-attr]
    assert body["error"]["code"] == "E_INVALID_PARAMS"
    assert "cursor" in body["error"]["message"]


def test_admin_014_empty_cursor_is_rejected(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """空串 `cursor=` 视为非法，不回退到「第一页」——静默回退会掩盖调用方的分页 bug。"""
    response = _get(center, admin_headers, cursor="")

    assert response.status_code == 400  # type: ignore[union-attr]
    assert response.json()["error"]["code"] == "E_INVALID_PARAMS"  # type: ignore[union-attr]


def test_admin_014_well_formed_cursor_is_accepted(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """合法形状的 cursor（即使指向不存在的行）应当被接受并返回空页，不是报错。

    游标只描述「从哪之后开始」，不保证那一行还在——任务会被清理，但那不是参数错误。
    """
    cursor = _cursor_bytes({"t": "2026-01-01T00:00:00.000Z", "i": "t-missing"})

    response = _get(center, admin_headers, cursor=cursor)

    assert response.status_code == 200  # type: ignore[union-attr]
    assert response.json()["tasks"] == []  # type: ignore[union-attr]
    assert response.json()["next_cursor"] is None  # type: ignore[union-attr]


def test_admin_014_unpadded_cursor_is_accepted(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """游标不带 `=` 填充（`encode_cursor` 就是这么产的）也必须能解析。"""
    cursor = _cursor_bytes({"t": "2026-01-01T00:00:00.000Z", "i": "t-1"})
    assert "=" not in cursor

    response = _get(center, admin_headers, cursor=cursor)

    assert response.status_code == 200  # type: ignore[union-attr]


# --------------------------------------------------------------------- 错误体形状


def test_admin_014_error_body_is_the_unified_object(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """错误体含 `code` / `message` / `retryable` / `source` / `request_id` 五个必需字段。"""
    response = _get(center, admin_headers, limit="0")

    error = response.json()["error"]  # type: ignore[union-attr]
    assert set(error) >= {"code", "message", "retryable", "source", "request_id"}
    assert error["source"] == "center", "由 center 判的错，source 必须是 center"


def test_admin_014_error_response_carries_request_id_header(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """`05` §六：即使报错也要回写 `X-Request-ID`，且与 body 里的一致（ERR-002）。"""
    response = _get(center, admin_headers, limit="0")

    header = response.headers.get("X-Request-ID")  # type: ignore[union-attr]
    assert header
    assert response.json()["error"]["request_id"] == header  # type: ignore[union-attr]
