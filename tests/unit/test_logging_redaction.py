"""P1-02：结构化日志、脱敏、敏感字段过滤（`08` §八、`03` §一）。

判据原文：

- `08` §八「格式」：JSON Lines；字段 `ts/level/component/`
  `request_id/task_id/device_id/code/message`；
  轮转「单文件 20 MiB，保留 5 份」；级别 `debug/info/warning/error`，默认 `info`。
- `10` SEC-001：日志搜索 secret/token/密码 → 无明文。
- `10` ERR-003：error `details` 含敏感字段 → 被过滤/拒绝（ERR-003 的用例编号归 R2，
  本轮只保证实现面存在并被验证）。

SEC-001 的判定方式是**扫盘**：让真实端点跑一遍（enroll / WS 注册 / admin reset），
再把日志目录里每个文件的原始字节读出来找明文。不靠读代码推断——`03` §一 明说
「禁止放密码、token、正文」，那么唯一可信的证据就是文件里找不到它们。
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from coglink.common.errors import CogLinkError
from coglink.common.log import (
    DEFAULT_BACKUP_COUNT,
    DEFAULT_MAX_BYTES,
    bind_context,
    configure_logging,
    get_logger,
)
from coglink.common.redact import MASK, is_sensitive_key, redact, redact_text
from coglink.common.time import parse_rfc3339
from coglink.protocol.errors import ErrorCode, ErrorSource

ENROLL_PATH = "/api/v1/edge/enroll"
WS_EDGE_PATH = "/ws/v1/edge"
RESET_PATH = "/api/v1/admin/edge/devices/{device_id}/reset"


def _records(path: Path) -> list[dict[str, object]]:
    """把 JSON Lines 读成 dict 列表；任何一行不是 JSON 就立刻失败。"""
    text = path.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _only_log_file(log_dir: Path) -> Path:
    files = sorted(p for p in log_dir.rglob("*") if p.is_file())
    assert len(files) == 1, f"预期只有一个日志文件，实际 {[p.name for p in files]}"
    return files[0]


@pytest.fixture
def log_dir(tmp_path: Path) -> Path:
    """每个用例独立的日志目录：`08` §八 要求日志落文件，用例之间不能互相污染。"""
    path = tmp_path / "logs"
    configure_logging(component="center", level="debug", log_dir=path)
    return path


# ---------------------------------------------------------------- 格式与字段


def test_jsonl_line_shape(log_dir: Path) -> None:
    """一行一条 JSON，字段名与 `08` §八 的表格逐字一致，`ts` 是 RFC3339 的 UTC。"""
    get_logger("test.shape").info("登记完成", device_id="dev-1", code="E_INVALID_PARAMS")

    record = _records(_only_log_file(log_dir))[0]
    assert record["level"] == "info"
    assert record["component"] == "center"
    assert record["message"] == "登记完成"
    assert record["device_id"] == "dev-1"
    assert record["code"] == "E_INVALID_PARAMS"
    # `ts` 必须是能解析回来的 UTC 时刻（项目统一 `Z` 结尾，RFC3339 允许这种写法）。
    assert parse_rfc3339(str(record["ts"])).utcoffset() == timedelta(0)


def test_missing_context_fields_are_omitted(log_dir: Path) -> None:
    """没上下文的日志不塞 `null` 占位：`task_id` 只有任务链路才有。"""
    get_logger("test.shape").info("健康检查")

    record = _records(_only_log_file(log_dir))[0]
    for name in ("request_id", "task_id", "device_id", "code"):
        assert name not in record


def test_context_fields_come_from_binding(log_dir: Path) -> None:
    """`request_id` / `task_id` / `device_id` 由上下文注入，调用点不必逐个传。"""
    with bind_context(request_id="req-01", task_id="task-01", device_id="dev-9"):
        get_logger("test.ctx").info("任务开始")

    record = _records(_only_log_file(log_dir))[0]
    assert record["request_id"] == "req-01"
    assert record["task_id"] == "task-01"
    assert record["device_id"] == "dev-9"


def test_context_is_unbound_after_the_block(log_dir: Path) -> None:
    """上下文不能泄漏到下一次请求：`bind_context` 退出即恢复。"""
    with bind_context(request_id="req-01"):
        get_logger("test.ctx").info("第一次")
    get_logger("test.ctx").info("第二次")

    first, second = _records(_only_log_file(log_dir))
    assert first["request_id"] == "req-01"
    assert "request_id" not in second


def test_level_filtering(log_dir: Path) -> None:
    """级别按配置生效：`info` 档丢弃 `debug`（`08` §八「默认 info」）。"""
    configure_logging(component="center", level="info", log_dir=log_dir)
    logger = get_logger("test.level")
    logger.debug("看不见")
    logger.info("看得见")

    messages = [record["message"] for record in _records(_only_log_file(log_dir))]
    assert messages == ["看得见"]


def test_rotation_matches_the_documented_numbers(log_dir: Path) -> None:
    """单文件 20 MiB、保留 5 份——数字来自 `08` §八，不能按心情调。"""
    from logging.handlers import RotatingFileHandler

    handlers = [
        handler
        for handler in logging.getLogger("coglink").handlers
        if isinstance(handler, RotatingFileHandler)
    ]
    assert len(handlers) == 1
    handler = handlers[0]
    assert handler.maxBytes == DEFAULT_MAX_BYTES == 20 * 1024 * 1024
    assert handler.backupCount == DEFAULT_BACKUP_COUNT == 5
    assert Path(handler.baseFilename).name == "center.log"


def test_reconfigure_does_not_duplicate_lines(log_dir: Path) -> None:
    """重复配置只替换自己的 handler：第二条日志仍然只落一行。"""
    configure_logging(component="center", level="debug", log_dir=log_dir)
    get_logger("test.dup").info("只应出现一次")

    assert len(_records(_only_log_file(log_dir))) == 1


# -------------------------------------------------------------------- 脱敏


@pytest.mark.parametrize(
    "key",
    [
        "token",
        "secret",
        "password",
        "device_secret",
        "client_secret",
        "access_token",
        "api_key",
        "private_key",
        "Authorization",
        "Set-Cookie",
        "secret_hash",
    ],
)
def test_sensitive_keys_are_recognised(key: str) -> None:
    assert is_sensitive_key(key)


@pytest.mark.parametrize(
    "key",
    [
        "token_store",
        "client_token_ref",
        "device_id",
        "device_code",
        "install_id",
        "request_id",
        "next_action",
        "reason",
    ],
)
def test_non_secret_keys_are_left_alone(key: str) -> None:
    """`token_store` / `client_token_ref` 只是凭据的**位置**，掩掉它们会让排障无从下手。"""
    assert not is_sensitive_key(key)


def test_sensitive_fields_are_masked_in_log(log_dir: Path) -> None:
    """调用点即使把凭据塞进字段，落盘也必须是掩码。"""
    secret = "s3cr3t-value-9f3c1d2e"
    get_logger("test.mask").info(
        "凭据已加载",
        token=secret,
        password=secret,
        device_secret=secret,
        authorization=secret,
        client_token_ref="keyring:coglink/client-token",
        device_id="dev-1",
    )

    text = _only_log_file(log_dir).read_text(encoding="utf-8")
    assert secret not in text
    record = _records(_only_log_file(log_dir))[0]
    assert record["token"] == MASK
    assert record["password"] == MASK
    assert record["device_secret"] == MASK
    assert record["authorization"] == MASK
    assert record["client_token_ref"] == "keyring:coglink/client-token"
    assert record["device_id"] == "dev-1"


def test_nested_structures_are_masked() -> None:
    """`details` 是嵌套的，脱敏必须递归到每个叶子。"""
    value = redact({"outer": {"token": "abc", "keep": 1}, "items": [{"secret": "abc"}, "plain"]})

    assert value == {"outer": {"token": MASK, "keep": 1}, "items": [{"secret": MASK}, "plain"]}


@pytest.mark.parametrize(
    ("text", "leaked"),
    [
        ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig", "eyJhbGciOiJIUzI1NiJ9"),
        ("POST /enroll token=abc123def456", "abc123def456"),
        ("连接串 postgresql://app:hunter2@db.internal:5432/app", "hunter2"),
        ('{"password": "pa55w0rd"}', "pa55w0rd"),
    ],
)
def test_inline_secrets_in_text_are_masked(text: str, leaked: str) -> None:
    """消息体里的内联凭据同样要掩：`%s` 拼出来的字符串没有字段名可依。"""
    masked = redact_text(text)
    assert leaked not in masked
    assert MASK in masked


def test_redaction_is_idempotent() -> None:
    """掩码后的文本再掩一次仍然只有一层掩码，不会越掩越长。"""
    once = redact_text("token=abc123")
    assert redact_text(once) == once


# ------------------------------------------------------------- error details


def test_error_details_are_filtered() -> None:
    """`03` §一：`details` 禁止放密码、token、正文 → 出口处过滤（ERR-003 的实现面）。"""
    error = CogLinkError(
        ErrorCode.E_AUTH_UNAUTHORIZED,
        "凭据无效",
        details={
            "token": "raw-token-7d1c",
            "secret": "raw-secret-7d1c",
            "field": "secret",  # 值只是字段名，不是凭据本体
            "nested": {"password": "raw-password-7d1c", "keep": "ok"},
        },
    )

    details = error.to_object(source=ErrorSource.CENTER, request_id="req-1").details
    assert details is not None
    assert details["token"] == MASK
    assert details["secret"] == MASK
    assert details["field"] == "secret"
    assert details["nested"] == {"password": MASK, "keep": "ok"}


# ------------------------------------------------------------------- SEC-001


def _frame(entity_id: str, secret: str) -> dict[str, object]:
    return {
        "type": "register",
        "request_id": f"req-{uuid.uuid4().hex[:26]}",
        "role": "edge",
        "entity_id": entity_id,
        "secret": secret,
        "protocol": 1,
        "capabilities": ["exec"],
        "client_version": "1.0.0",
    }


def test_sec_001(
    center: TestClient,
    creds: dict[str, str],
    enroll_batch: Callable[..., str],
    admin_headers: dict[str, str],
    tmp_path: Path,
) -> None:
    """真实链路跑一遍后扫盘：日志里 0 处出现任何一枚凭据明文。"""
    log_dir = tmp_path / "log"
    assert log_dir.is_dir(), "app 启动就该按 logging.dir 建好目录"

    enroll_batch(raw_token=creds["edge_token"])
    request_id = "req-01JC9Z8KX7M5N4P3Q2R1S0T9V8"
    created = center.post(
        ENROLL_PATH,
        headers={"X-Request-ID": request_id},
        json={
            "edge_token": creds["edge_token"],
            "install_id": str(uuid.uuid4()),
            "client_version": "1.0.0",
        },
    )
    assert created.status_code == 201, created.text
    new_secret = str(created.json()["device_secret"])

    with center.websocket_connect(WS_EDGE_PATH) as ws:
        ws.send_json(_frame(creds["edge_id"], creds["device_secret"]))
        assert ws.receive_json()["ok"] is True

    reset = center.post(
        RESET_PATH.format(device_id=creds["edge_id"]),
        headers=admin_headers,
        json={"reason": "转手"},
    )
    assert reset.status_code == 200, reset.text

    # 拒绝路径也走一遍：reset 之后旧 secret 再注册 → `E_DEVICE_RESET`。
    # 日志里必须留下 `code`，否则「为什么连不上」只能靠猜。
    with center.websocket_connect(WS_EDGE_PATH) as ws:
        ws.send_json(_frame(creds["edge_id"], creds["device_secret"]))
        rejected = ws.receive_json()
        assert rejected["ok"] is False
        assert rejected["error"]["code"] == "E_DEVICE_RESET"

    files = [p for p in log_dir.rglob("*") if p.is_file()]
    assert files, "日志必须真的落盘，否则这条用例是空转"
    text = b"".join(path.read_bytes() for path in files).decode("utf-8")
    assert text.strip()

    for needle in (
        new_secret,
        creds["device_secret"],
        creds["edge_token"],
        creds["client_token"],
        creds["admin_token"],
    ):
        assert needle not in text, f"日志里出现了明文凭据：{needle}"

    records = [json.loads(line) for line in text.splitlines() if line.strip()]
    assert any(record.get("code") for record in records), "被拒绝/异常路径必须留下 code"
    assert any(record.get("device_id") for record in records), "日志要能按设备串起来"
    # HTTP 中间件把入口 `X-Request-ID` 绑进上下文：enroll 那条日志自己没传 request_id，
    # 它身上的 ID 只能来自中间件——这一条才是「排障按 request_id 串联」的真正判据。
    enrolled = [r for r in records if r["message"] == "设备登记完成"]
    assert enrolled and enrolled[0]["request_id"] == request_id


# ------------------------------------------------------------------ 日志样例

#: `07` P1-02 的交付物写着「日志样例与测试」——样例放在 `ops/examples/logs/`，
#: 由这两条用例保证它不会随实现漂移成一份读不懂的假数据。
LOG_SAMPLES = Path(__file__).resolve().parents[2] / "ops" / "examples" / "logs"


@pytest.mark.parametrize("name", ["center.jsonl", "client.jsonl"])
def test_log_samples_are_valid(name: str) -> None:
    records = _records(LOG_SAMPLES / name)
    assert records, f"{name} 不能是空文件"
    for record in records:
        assert {"ts", "level", "component", "message"} <= set(record)
        assert record["level"] in {"debug", "info", "warning", "error"}
        assert parse_rfc3339(str(record["ts"]))
        # 空值应当整键省略（见 `test_missing_context_fields_are_omitted`），样例也一样。
        assert all(value is not None for value in record.values())


def test_client_sample_shows_masked_token() -> None:
    """样例要示范「config show 长什么样」：凭据位置只有掩码，没有明文。"""
    text = (LOG_SAMPLES / "client.jsonl").read_text(encoding="utf-8")
    assert MASK in text

    record = _records(LOG_SAMPLES / "client.jsonl")[0]
    config = record["config"]
    assert isinstance(config, dict)
    credentials = config["credentials"]
    assert isinstance(credentials, dict)
    assert credentials["token"] == MASK
    assert is_sensitive_key("token")


# ------------------------------------------------------- 出口开关与异常堆栈


def test_unknown_level_is_rejected(tmp_path: Path) -> None:
    """`08` §八 只允许四个级别名：`trace` 这种（loguru 风格）一律拒绝，不做别名。"""
    with pytest.raises(ValueError) as exc:
        configure_logging(component="center", level="trace", log_dir=tmp_path / "logs")

    assert "debug" in str(exc.value)


def test_stream_handler_is_optional(log_dir: Path) -> None:
    """默认只落文件；显式要 `stream=True` 才多一路 stderr（`08` §八「生产可接 journald」）。"""
    handlers = logging.getLogger("coglink").handlers
    assert all(
        not isinstance(handler, logging.StreamHandler) or handler.baseFilename
        for handler in handlers
    )
    assert not any(type(handler) is logging.StreamHandler for handler in handlers)

    configure_logging(component="center", level="info", log_dir=log_dir, stream=True)
    assert any(
        type(handler) is logging.StreamHandler for handler in logging.getLogger("coglink").handlers
    )


def test_exception_traceback_is_redacted(log_dir: Path) -> None:
    """堆栈同样要脱敏：异常消息里带连接串是常态，不能因为是 traceback 就放过。"""
    secret = "trace-secret-31415926"
    try:
        raise RuntimeError(f"连接失败 password={secret}")
    except RuntimeError:
        get_logger("test.exc").exception("任务失败", task="demo")

    record = _records(_only_log_file(log_dir))[0]
    assert record["level"] == "error"
    assert "RuntimeError" in str(record["error"])
    assert secret not in json.dumps(record, ensure_ascii=False)
    assert MASK in str(record["error"])


def test_exception_object_as_field_is_turned_into_text() -> None:
    """异常对象不能直接进 JSON：`redact()` 要把它变成已脱敏的文本，而不是让 `dumps` 崩掉。"""
    rendered = redact(RuntimeError("token=abc123def"))

    assert isinstance(rendered, str)
    assert "RuntimeError" in rendered
    assert "abc123def" not in rendered
