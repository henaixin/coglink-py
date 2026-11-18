"""P11: `op=upload` 的参数层、分片续传、合并与 R2 两次调用（W-3）。

① 分片 ② merge 在 T1 执行（只往平台存包）；③ save 与 ④ 回读在 T2 执行。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import secrets
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, BinaryIO, Final, cast
from urllib.parse import urlsplit

import httpx

from coglink.actions import confirmation
from coglink.actions.crip_call import UNVERIFIED_FIELDS, CallParams, build_client, login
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
_SAVE_KEYS: Final[tuple[str, ...]] = (
    "name",
    "version",
    "arch",
    "publish_uuid",
    "bytes",
    "chunks",
    "md5",
    "merge_status",
    "skipped",
)
_CONFIRM_FAILURE: Final[dict[str, str]] = {
    "signature": "R2 需要确认：确认无效（签名不符）",
    "params": "确认无效",
    "expired": "确认已过期",
    "replayed": "确认已使用",
}


class UploadParamError(ValueError):
    """`op=upload` 的参数缺失或非法。"""


class UploadTimeout(RuntimeError):
    """单分片首次 + 3 次重试后仍然超时。"""

    def __init__(self, chunk_index: int) -> None:
        super().__init__(f"分片 {chunk_index} 上传超时")
        self.chunk_index = chunk_index


class SourceTempUnavailable(RuntimeError):
    """系统临时目录不可写，无法为 `source_url` 落盘。"""


class SourceDownloadFailed(RuntimeError):
    """`source_url` 下载失败（非 200 或网络错误）。"""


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
    acknowledge_unverified: bool = False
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
    if local_path is not None and os.path.isfile(local_path):
        actual = os.path.getsize(local_path)
        if actual > MAX_PACKAGE_BYTES:
            raise UploadParamError(f"包大小超过 4 GiB 上限：{actual} 字节")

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
        acknowledge_unverified=_bool_param(raw, "acknowledge_unverified", default=False),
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


def _open_write(path: str) -> BinaryIO:
    """打开临时文件写入；注入点便于测试模拟目录不可写。"""
    return open(path, "wb")  # noqa: SIM115


def _discard(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        return


async def _download_source(client: httpx.AsyncClient, params: UploadParams) -> str:
    """P11-032：把 `source_url` 边下边写到系统临时目录，返回临时路径。

    失败时自行删除半成品；成功时由调用方在分片上传结束后删除。
    """
    url = params.source_url
    if url is None:
        raise UploadParamError("缺少 source_url")

    path = os.path.join(tempfile.gettempdir(), f"crip-upload-{secrets.token_hex(8)}.bin")
    timeout = params.chunk_timeout_ms / 1000
    written = 0

    try:
        try:
            handle = _open_write(path)
        except OSError as exc:
            raise SourceTempUnavailable(str(exc)) from exc

        with handle:
            try:
                async with client.stream("GET", url, timeout=timeout) as response:
                    if response.status_code != 200:
                        raise SourceDownloadFailed(f"HTTP {response.status_code}")
                    async for piece in response.aiter_bytes():
                        written += len(piece)
                        if written > MAX_PACKAGE_BYTES:
                            raise UploadParamError("source_url 包大小超过 4 GiB 上限")
                        handle.write(piece)
            except httpx.HTTPError as exc:
                raise SourceDownloadFailed(str(exc)) from exc
    except BaseException:
        _discard(path)
        raise

    return path


class _ChunkReader:
    """共享句柄上的定长只读视图，交给 httpx 按 64 KiB 流式读盘。

    不把整片读进 bytes，避免分片对象在引用环里滞留抬高峰值内存。
    """

    __slots__ = ("_handle", "_offset", "_size", "_pos")

    def __init__(self, handle: BinaryIO, offset: int, size: int) -> None:
        self._handle = handle
        self._offset = offset
        self._size = size
        self._pos = 0
        self._handle.seek(offset)

    def read(self, size: int = -1) -> bytes:
        remaining = self._size - self._pos
        if remaining <= 0:
            return b""
        count = remaining if size < 0 else min(size, remaining)
        data = self._handle.read(count)
        self._pos += len(data)
        return data

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        if whence == os.SEEK_SET:
            position = offset
        elif whence == os.SEEK_CUR:
            position = self._pos + offset
        elif whence == os.SEEK_END:
            position = self._size + offset
        else:
            raise ValueError(f"非法 whence：{whence}")
        position = max(0, min(position, self._size))
        self._pos = position
        self._handle.seek(self._offset + position)
        return self._pos

    def tell(self) -> int:
        return self._pos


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
    size: int,
) -> None:
    """单分片：首次 + 最多 3 次重试，退避 0.5s×n；耗尽抛 :class:`UploadTimeout`。"""
    offset = (index - 1) * chunk_bytes
    length = min(chunk_bytes, size - offset)
    url = f"{params.base_url}{params.upload_path}"
    timeout = params.chunk_timeout_ms / 1000

    for attempt in range(_CHUNK_ATTEMPTS):
        try:
            response = await client.post(
                url,
                headers=_auth(token),
                files={
                    "file": (
                        f"chunk-{index}",
                        cast(BinaryIO, _ChunkReader(handle, offset, length)),
                    )
                },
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
    """分片上传（可续传）→ 合并，返回合并摘要；save 属 T2。"""
    temp_path: str | None = None
    source = params.local_path
    if source is None:
        temp_path = await _download_source(client, params)
        source = temp_path

    try:
        owned = open_file is None
        # 句柄统一在 finally 关闭；注入进来的句柄归调用方，不能交给 with 管理。
        handle = open(source, "rb") if open_file is None else open_file(source)  # noqa: SIM115
        try:
            size = _file_size(handle)
            chunk_bytes = params.chunk_size_mb * 1024 * 1024
            total = (size + chunk_bytes - 1) // chunk_bytes

            uploaded = (
                await _uploaded_indices(client, params, token) if params.skip_existing else set()
            )

            skipped = 0
            for index in range(1, total + 1):
                if index in uploaded:
                    skipped += 1
                    continue
                await _upload_chunk(client, params, token, handle, index, chunk_bytes, total, size)

            return await _merge(client, params, token, total=total, size=size, skipped=skipped)
        finally:
            if owned:
                handle.close()
    finally:
        # source_url 的临时文件无论成功失败都删除。
        if temp_path is not None:
            _discard(temp_path)


# --- R2：① ② 在 T1，③ ④ 在 T2 ---------------------------------------------


def _installed_path(params: UploadParams) -> str:
    """④ 的已装清单：与 save 同级的 ``installed``（W-0 现场确认前的固定口径）。"""
    if not params.save_path:
        return ""
    parent = params.save_path.rsplit("/", 1)[0]
    return f"{parent}/installed" if parent else ""


def _installed_entries(payload: object) -> list[dict[str, object]]:
    rows: object
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        rows = None
        for key in ("data", "items", "list", "rows", "records"):
            candidate = payload.get(key)
            if isinstance(candidate, list):
                rows = candidate
                break
    else:
        rows = None
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _installed_version(payload: object, name: object) -> str | None:
    rows = _installed_entries(payload)
    if not rows:
        return None

    target = name if isinstance(name, str) else ""
    chosen: dict[str, object] = rows[0]
    if target:
        for row in rows:
            if row.get("name") == target:
                chosen = row
                break

    for key in ("version", "packageVersion", "pkgVersion"):
        value = chosen.get(key)
        if isinstance(value, str) and value:
            return value
    return None


async def _read_installed(
    client: httpx.AsyncClient, params: UploadParams, token: str, name: object
) -> tuple[str | None, str]:
    """GET 已装清单；读不到时返回 ``(None, "")``。"""
    path = _installed_path(params)
    if not path:
        return None, ""
    try:
        response = await client.get(
            f"{params.base_url}{path}",
            headers=_auth(token),
            timeout=params.chunk_timeout_ms / 1000,
        )
        if response.status_code >= 400:
            return None, ""
        payload: object = response.json()
    except (httpx.HTTPError, ValueError):
        return None, ""
    return _installed_version(payload, name), "api"


def _save_body(merge_result: dict[str, object]) -> dict[str, object]:
    body: dict[str, object] = {"action": "save"}
    for key in _SAVE_KEYS:
        body[key] = merge_result.get(key)
    return body


async def _save(
    client: httpx.AsyncClient,
    params: UploadParams,
    token: str,
    body: dict[str, object],
) -> None:
    response = await client.post(
        f"{params.base_url}{params.save_path}",
        headers=_auth(token),
        json=body,
        timeout=params.chunk_timeout_ms / 1000,
    )
    response.raise_for_status()


def _params_core(params: UploadParams, merge_result: dict[str, object]) -> dict[str, object]:
    """§1.3：save 体不进 token；只绑用户输入与 merge_result 的 hash。"""
    return {
        "op": "upload",
        "local_path": params.local_path,
        "source_url": params.source_url,
        "upload_path": params.upload_path,
        "merge_path": params.merge_path,
        "save_path": params.save_path,
        "chunk_size_mb": params.chunk_size_mb,
        "target": params.target,
        "merge_result_hash": hashlib.sha256(confirmation.canonical_json(merge_result)).hexdigest(),
    }


def _rfc3339(epoch_ms: int) -> str:
    moment = datetime.fromtimestamp(epoch_ms / 1000, tz=UTC)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _impact(params: UploadParams, merge_result: dict[str, object]) -> list[str]:
    name = merge_result.get("name", "")
    version = merge_result.get("version", "")
    return [
        f"将安装算法包 {name} {version}".strip(),
        (
            f"上传 {merge_result.get('bytes')} 字节，共 {merge_result.get('chunks')} 片"
            f"（跳过 {merge_result.get('skipped')} 片）"
        ),
        f"执行位置：{params.target}",
    ]


def _unverified_fields(params: UploadParams) -> list[str]:
    """metadata 中命中 fields.md「待现场确认」的字段（P11-031）。"""
    return sorted(key for key in params.metadata if key in UNVERIFIED_FIELDS)


def _before_with_fallback(
    read: tuple[str | None, str], raw: dict[str, object]
) -> tuple[object, str]:
    before, source = read
    if not source and raw.get("before") is not None:
        return raw["before"], "user"
    return before, source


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


def _base_data() -> dict[str, object]:
    return {
        "op": "upload",
        "authenticated": True,
        "executed_on": "edge",
        "target_reason": "explicit",
    }


def _succeeded(task: TaskMessage, data: dict[str, object]) -> ResultMessage:
    return ResultMessage(
        request_id=task.request_id,
        task_id=task.task_id,
        outcome=TaskOutcome.SUCCEEDED,
        data=data,
        error=None,
    )


async def _plan(
    client: httpx.AsyncClient,
    params: UploadParams,
    token: str,
    task: TaskMessage,
    sink: ProgressSink,
    raw: dict[str, object],
) -> ResultMessage:
    """T1：执行 ①②，读当前已装版本，返回 plan + token；不调 save、不产出摘要。"""
    await sink.report("uploading", None)
    merge_result = await upload_package(client, params, token)

    await sink.report("reading-before", None)
    before, _ = _before_with_fallback(
        await _read_installed(client, params, token, merge_result.get("name")), raw
    )

    confirm_token = confirmation.issue(_params_core(params, merge_result))
    data = _base_data()
    data.update(
        {
            "plan": {
                "method": "POST",
                "path": params.save_path,
                "body": _save_body(merge_result),
                "merge_result": merge_result,
                "before": before,
                "impact": _impact(params, merge_result),
                "unverified_fields": _unverified_fields(params),
            },
            "confirm_token": confirm_token,
            "risk_level": "R2",
        }
    )
    return _succeeded(task, data)


async def _commit(
    client: httpx.AsyncClient,
    params: UploadParams,
    token: str,
    task: TaskMessage,
    sink: ProgressSink,
    raw: dict[str, object],
    confirm_token: str,
    merge_result: dict[str, object],
) -> ResultMessage:
    """T2：只执行 ③④；分片统计全部来自回传的 ``merge_result``。"""
    await sink.report("reading-before", None)
    before, before_source = _before_with_fallback(
        await _read_installed(client, params, token, merge_result.get("name")), raw
    )

    await sink.report("saving", None)
    await _save(client, params, token, _save_body(merge_result))

    await sink.report("reading-after", None)
    after, _ = await _read_installed(client, params, token, merge_result.get("name"))
    version = merge_result.get("version")

    issued_at = confirmation.issued_at_ms(confirm_token) or _now_ms()
    data = _base_data()
    data.update(
        {
            "bytes": merge_result.get("bytes"),
            "chunks": merge_result.get("chunks"),
            "skipped": merge_result.get("skipped"),
            "md5": merge_result.get("md5"),
            "merge_status": merge_result.get("merge_status"),
            "before": before,
            "after": after,
            "before_source": before_source,
            "verified": isinstance(after, str) and isinstance(version, str) and after == version,
            "confirmation": {
                "token_sha256_prefix": hashlib.sha256(confirm_token.encode()).hexdigest()[:8],
                "issued_at": _rfc3339(issued_at),
                "used_at": _rfc3339(_now_ms()),
            },
            "unverified_fields": _unverified_fields(params),
            "risk_level": "R2",
        }
    )
    return _succeeded(task, data)


async def upload_action(task: TaskMessage, sink: ProgressSink) -> ResultMessage:
    """`op=upload`：T1 做 ①②，T2（带 token）做 ③④。"""
    try:
        params = parse_upload_params(task.params)
    except UploadParamError as exc:
        return _invalid_params(task, str(exc))

    raw = task.params
    if not params.save_path:
        return _invalid_params(task, "op=upload 必须提供 save_path")

    unverified = _unverified_fields(params)
    # T2 已由 T1 校验过「知情同意」，这里不再重复拦截（规格 §1.3）。
    # upload 恒为 R2：token 存在即 T2，且 verify 失败时不发写请求。
    is_t2 = raw.get("confirm_token") is not None
    if unverified and not params.acknowledge_unverified and not is_t2:
        return _invalid_params(
            task, f"未验证字段需要 acknowledge_unverified=true：{', '.join(unverified)}"
        )

    confirm_token = raw.get("confirm_token")
    if confirm_token is not None and (not isinstance(confirm_token, str) or not confirm_token):
        return _invalid_params(task, "confirm_token 必须是非空字符串")

    merge_result: dict[str, object] | None = None
    if confirm_token is not None:
        incoming = raw.get("merge_result")
        if incoming is None:
            return _invalid_params(task, "T2 必须回传 merge_result")
        if not isinstance(incoming, dict):
            return _invalid_params(task, "merge_result 必须是 dict")
        merge_result = {str(key): value for key, value in incoming.items()}
        reason = confirmation.verify(confirm_token, _params_core(params, merge_result))
        if reason is not None:
            return _invalid_params(task, _CONFIRM_FAILURE.get(reason, "确认无效"))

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
            if confirm_token is not None and merge_result is not None:
                return await _commit(
                    client,
                    params,
                    token,
                    task,
                    sink,
                    raw,
                    confirm_token,
                    merge_result,
                )
            return await _plan(client, params, token, task, sink, raw)
        except UploadParamError as exc:
            return _invalid_params(task, str(exc))
        except SourceTempUnavailable as exc:
            return _failed(
                task,
                ErrorObject(
                    code=ErrorCode.E_TASK_FAILED,
                    message=f"crip_upload 临时目录不可写：{exc}",
                    retryable=False,
                    source=ErrorSource.EDGE_AGENT,
                    request_id=task.request_id,
                    details={"reason": "no_temp_space"},
                ),
            )
        except SourceDownloadFailed as exc:
            return _failed(
                task,
                ErrorObject(
                    code=ErrorCode.E_TASK_FAILED,
                    message=f"crip_upload 源下载失败：{exc}",
                    retryable=False,
                    source=ErrorSource.EDGE_AGENT,
                    request_id=task.request_id,
                    details={"reachable": False},
                ),
            )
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
