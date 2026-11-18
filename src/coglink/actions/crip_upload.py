"""P11: `op=upload` 的参数层、分片续传与合并（W-3）。

本批只落到 ①②（分片 + merge）；③ save / ④ 回读与 ``source_url`` 下载属下一批。
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, BinaryIO, Final
from urllib.parse import urlsplit

import httpx

from coglink.actions.crip_call import CallParams, build_client, login
from coglink.protocol.errors import ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.ws import ResultMessage, TaskMessage, TaskOutcome

if TYPE_CHECKING:
    from coglink.edge.runner import ProgressSink

MAX_PACKAGE_BYTES: Final[int] = 4 * 1024**3

_DEFAULT_CHUNK_SIZE_MB: Final[int] = 5
_MAX_CHUNK_SIZE_MB: Final[int] = 32
_DEFAULT_CHUNK_TIMEOUT_MS: Final[int] = 30_000
_MAX_CHUNK_TIMEOUT_MS: Final[int] = 120_000
_CHUNK_ATTEMPTS: Final[int] = 4
_INLINE_KEYS: Final[frozenset[str]] = frozenset({"chunk", "data", "content", "file_content"})
_TARGETS: Final[frozenset[str]] = frozenset({"edge", "client"})
_USER_AGENT: Final[str] = "coglink-edge/1.0 (crip_upload)"


class UploadParamError(ValueError):
    """`op=upload` 的参数缺失或非法。"""


class UploadTimeout(RuntimeError):
    """单分片首次 + 3 次重试后仍然超时。"""

    def __init__(self, chunk_index: int) -> None:
        super().__init__(f"分片 {chunk_index} 上传超时")
        self.chunk_index = chunk_index


@dataclass(frozen=True, slots=True)
class UploadParams:
    """`op=upload` 校验后的参数。"""

    base_url: str
    username: str
    password: str
    local_path: str | None
    source_url: str | None
    upload_path: str
    merge_path: str
    save_path: str
    chunk_size_mb: int
    chunk_timeout_ms: int
    skip_existing: bool
    target: str
    metadata: dict[str, object] = field(default_factory=dict)


def _text(raw: dict[str, object], name: str) -> str:
    value = raw.get(name)
    if value is None:
        raise UploadParamError(f"{name} 必填")
    if not isinstance(value, str):
        raise UploadParamError(f"{name} 必须是字符串，收到 {type(value).__name__}")
    return value


def _required_text(raw: dict[str, object], name: str) -> str:
    text = _text(raw, name).strip()
    if not text:
        raise UploadParamError(f"{name} 必填，不能为空")
    return text


def _optional_text(raw: dict[str, object], name: str) -> str | None:
    value = raw.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise UploadParamError(f"{name} 必须是字符串，收到 {type(value).__name__}")
    return value.strip() or None


def _url(raw: dict[str, object], name: str) -> str:
    text = _required_text(raw, name)
    parts = urlsplit(text)
    if parts.scheme not in {"http", "https"}:
        raise UploadParamError(f"{name} 只允许 http/https，收到 scheme={parts.scheme!r}")
    if not parts.hostname:
        raise UploadParamError(f"{name} 缺少主机名：{text!r}")
    return text


def _path(raw: dict[str, object], name: str, *, required: bool) -> str:
    if not required and raw.get(name) is None:
        return ""
    text = _required_text(raw, name)
    if "://" in text or not text.startswith("/"):
        raise UploadParamError(f"{name} 必须是站内绝对路径：{text!r}")
    return text


def _int_param(raw: dict[str, object], name: str, *, default: int, maximum: int) -> int:
    value = raw.get(name)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise UploadParamError(f"{name} 必须是正整数，收到 {type(value).__name__}")
    if value <= 0:
        raise UploadParamError(f"{name} 必须是正整数，收到 {value}")
    return min(value, maximum)


def _bool_param(raw: dict[str, object], name: str, *, default: bool) -> bool:
    value = raw.get(name)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise UploadParamError(f"{name} 必须是 bool，收到 {type(value).__name__}")
    return value


def _metadata(raw: dict[str, object]) -> dict[str, object]:
    value = raw.get("metadata")
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise UploadParamError(f"metadata 必须是 dict，收到 {type(value).__name__}")
    return dict(value)


def _declared_size(raw: dict[str, object]) -> None:
    """P11-030：声明包大小 > 4 GiB 时在参数层直接拒绝。"""
    value = raw.get("size_bytes")
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise UploadParamError(f"size_bytes 必须是整数，收到 {type(value).__name__}")
    if value < 0:
        raise UploadParamError(f"size_bytes 不能为负，收到 {value}")
    if value > MAX_PACKAGE_BYTES:
        raise UploadParamError(f"包大小超过 4 GiB 上限：{value} 字节")


def parse_upload_params(raw: dict[str, object]) -> UploadParams:
    """校验并归一化 `op=upload` 的入参。"""
    for key in raw:
        if key in _INLINE_KEYS:
            raise UploadParamError(f"禁止携带内联文件内容字段：{key}")

    local_path = _optional_text(raw, "local_path")
    source_url = _optional_text(raw, "source_url")
    if (local_path is None) == (source_url is None):
        raise UploadParamError("local_path 与 source_url 必须二选一")

    if source_url is not None:
        parts = urlsplit(source_url)
        if parts.scheme not in {"http", "https"}:
            raise UploadParamError(f"source_url 只允许 http/https，收到 scheme={parts.scheme!r}")
        if not parts.hostname:
            raise UploadParamError(f"source_url 缺少主机名：{source_url!r}")

    target = _required_text(raw, "target")
    if target not in _TARGETS:
        raise UploadParamError(f"target 只允许 'edge' 或 'client'，收到 {target!r}")

    _declared_size(raw)

    return UploadParams(
        base_url=_url(raw, "base_url"),
        username=_required_text(raw, "username"),
        password=_required_text(raw, "password"),
        local_path=local_path,
        source_url=source_url,
        upload_path=_path(raw, "upload_path", required=True),
        merge_path=_path(raw, "merge_path", required=True),
        save_path=_path(raw, "save_path", required=False),
        chunk_size_mb=_int_param(
            raw,
            "chunk_size_mb",
            default=_DEFAULT_CHUNK_SIZE_MB,
            maximum=_MAX_CHUNK_SIZE_MB,
        ),
        chunk_timeout_ms=_int_param(
            raw,
            "chunk_timeout_ms",
            default=_DEFAULT_CHUNK_TIMEOUT_MS,
            maximum=_MAX_CHUNK_TIMEOUT_MS,
        ),
        skip_existing=_bool_param(raw, "skip_existing", default=True),
        target=target,
        metadata=_metadata(raw),
    )


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _as_int(value: object, fallback: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return fallback
    return value


def _file_size(handle: BinaryIO) -> int:
    handle.seek(0, os.SEEK_END)
    size = handle.tell()
    handle.seek(0)
    return size


async def _uploaded_indices(
    client: httpx.AsyncClient, params: UploadParams, token: str
) -> set[int]:
    """P11-012：GET 同一 upload_path 拿平台已收的分片序号。"""
    response = await client.get(
        f"{params.base_url}{params.upload_path}",
        headers=_auth(token),
        timeout=params.chunk_timeout_ms / 1000,
    )
    response.raise_for_status()
    payload: object = response.json()
    values = payload.get("uploaded") if isinstance(payload, dict) else None
    if not isinstance(values, list):
        return set()

    out: set[int] = set()
    for item in values:
        if isinstance(item, bool):
            continue
        if isinstance(item, int):
            out.add(item)
        elif isinstance(item, str) and item.isdigit():
            out.add(int(item))
    return out


async def _upload_chunk(
    client: httpx.AsyncClient,
    params: UploadParams,
    token: str,
    handle: BinaryIO,
    index: int,
    chunk_bytes: int,
    total: int,
) -> None:
    """单分片：首次 + 最多 3 次重试，退避 0.5s×n；耗尽抛 :class:`UploadTimeout`。"""
    handle.seek((index - 1) * chunk_bytes)
    data = handle.read(chunk_bytes)
    url = f"{params.base_url}{params.upload_path}"
    timeout = params.chunk_timeout_ms / 1000

    for attempt in range(_CHUNK_ATTEMPTS):
        try:
            response = await client.post(
                url,
                headers=_auth(token),
                files={"file": (f"chunk-{index}", data)},
                data={"index": str(index), "total": str(total)},
                timeout=timeout,
            )
            response.raise_for_status()
            return
        except httpx.TimeoutException as exc:
            if attempt == _CHUNK_ATTEMPTS - 1:
                raise UploadTimeout(index) from exc
            await asyncio.sleep(0.5 * (attempt + 1))


async def _merge(
    client: httpx.AsyncClient,
    params: UploadParams,
    token: str,
    *,
    total: int,
    size: int,
    skipped: int,
) -> dict[str, object]:
    response = await client.post(
        f"{params.base_url}{params.merge_path}",
        headers=_auth(token),
        json={"chunks": total, "metadata": params.metadata},
        timeout=params.chunk_timeout_ms / 1000,
    )
    response.raise_for_status()
    payload: object = response.json()
    raw: dict[str, object] = payload if isinstance(payload, dict) else {}

    return {
        "name": str(raw.get("name", "")),
        "version": str(raw.get("version", "")),
        "arch": str(raw.get("arch", "")),
        "publish_uuid": str(raw.get("publish_uuid", "")),
        "bytes": _as_int(raw.get("bytes"), size),
        "chunks": _as_int(raw.get("chunks"), total),
        "md5": str(raw.get("md5", "")),
        "skipped": skipped,
        "merge_status": str(raw.get("merge_status", "")),
    }


async def upload_package(
    client: httpx.AsyncClient,
    params: UploadParams,
    token: str,
    *,
    open_file: Callable[[str], BinaryIO] | None = None,
) -> dict[str, object]:
    """分片上传（可续传）→ 合并，返回合并摘要；本批不做 save。"""
    source = params.local_path
    if source is None:
        raise UploadParamError("source_url 下载留给下一批（P11-032）")

    owned = open_file is None
    # 句柄统一在 finally 关闭；注入进来的句柄归调用方，不能交给 with 管理。
    handle = open(source, "rb") if open_file is None else open_file(source)  # noqa: SIM115
    try:
        size = _file_size(handle)
        chunk_bytes = params.chunk_size_mb * 1024 * 1024
        total = (size + chunk_bytes - 1) // chunk_bytes

        uploaded = await _uploaded_indices(client, params, token) if params.skip_existing else set()

        skipped = 0
        for index in range(1, total + 1):
            if index in uploaded:
                skipped += 1
                continue
            await _upload_chunk(client, params, token, handle, index, chunk_bytes, total)

        return await _merge(client, params, token, total=total, size=size, skipped=skipped)
    finally:
        if owned:
            handle.close()


def _failed(task: TaskMessage, error: ErrorObject) -> ResultMessage:
    return ResultMessage(
        request_id=task.request_id,
        task_id=task.task_id,
        outcome=TaskOutcome.FAILED,
        data=None,
        error=error,
    )


def _invalid_params(task: TaskMessage, detail: str) -> ResultMessage:
    return _failed(
        task,
        ErrorObject(
            code=ErrorCode.E_INVALID_PARAMS,
            message=f"crip_upload 参数非法：{detail}",
            retryable=False,
            source=ErrorSource.EDGE_AGENT,
            request_id=task.request_id,
        ),
    )


async def upload_action(task: TaskMessage, sink: ProgressSink) -> ResultMessage:
    """`op=upload` 的 handler：登录 → 分片 → merge（save 留下一批）。"""
    try:
        params = parse_upload_params(task.params)
    except UploadParamError as exc:
        return _invalid_params(task, str(exc))

    await sink.report("logging-in", None)
    login_params = CallParams(
        op="login",
        base_url=params.base_url,
        username=params.username,
        password=params.password,
    )

    async with build_client(params.chunk_timeout_ms) as client:
        payload = await login(client, login_params, _USER_AGENT)
        token = payload.get("user_token")
        if not isinstance(token, str) or not token:
            return _failed(
                task,
                ErrorObject(
                    code=ErrorCode.E_AUTH_UNAUTHORIZED,
                    message="crip_upload 登录响应缺少 user_token",
                    retryable=False,
                    source=ErrorSource.EDGE_AGENT,
                    request_id=task.request_id,
                ),
            )

        try:
            result = await upload_package(client, params, token)
        except UploadParamError as exc:
            return _invalid_params(task, str(exc))
        except UploadTimeout as exc:
            return _failed(
                task,
                ErrorObject(
                    code=ErrorCode.E_TASK_FAILED,
                    message=str(exc),
                    retryable=False,
                    source=ErrorSource.EDGE_AGENT,
                    request_id=task.request_id,
                    details={"timed_out": True, "scope": "chunk"},
                ),
            )

    data: dict[str, object] = {
        "op": "upload",
        "authenticated": True,
        "executed_on": "edge",
        "target_reason": "explicit",
    }
    data.update(result)
    return ResultMessage(
        request_id=task.request_id,
        task_id=task.task_id,
        outcome=TaskOutcome.SUCCEEDED,
        data=data,
        error=None,
    )
