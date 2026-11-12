"""设备登记 `POST /api/v1/edge/enroll`（`05` §3.1.1、§3.1.2、`04` §一）。

判定链**顺序不可交换**：

1. 按 `token_hash` 找批次；不存在 / 已吊销 / 已过期一律 `E_EDGE_TOKEN`，不区分原因
   （区分等于给攻击者一个批次枚举器）；
2. 限流：IP 与批次双维度（`04` §一「必须在接入层限流」）；
3. 按 `install_id` 找现行记录（分流全在 `_continue`，两种入口共用）：
   - 命中 + 已被管理员清理/禁用 → `E_DEVICE_EVICTED`（只能由 `restore` 撤回）；
   - 命中 + 已被配额淘汰且仍在冷却期 → `E_DEVICE_EVICTED`；过了冷却期 → 换码；
   - 命中 + 被 center 要求重登（`reenroll_required_at` 非空）→ 换码；
   - 命中 + 正常 → 幂等（轮换密码，不新增记录、`used_count` 不重复计数）；
   - 未命中 → 新建（生成 `device_id` + 候选码，单事务 INSERT，撞码重生 ≤8 次）；
4. 每次请求都写 `edge_enroll_event`（`05` §3.1「登记事件全量留痕…冲突与被拒也记」）。

**唯一性只靠 UNIQUE 约束，不做「先查后插」**：`05` §3.1.1 把这条列为「唯一的实现方式」，
先查后插在并发下会把两台机器放进同一个码（TOCTOU）。

**配额淘汰与登记在同一个写事务里**（`05` §3.1.2(2) 的伪代码即一个事务）：候选不足就整体
回滚并返回 `E_EDGE_QUOTA`，一条都不淘汰。断连发生在提交之后——事务回滚时不能留下
「已经把人踢下线、库里却什么都没改」的中间态。
"""

from __future__ import annotations

import math
import sqlite3
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import SecretStr, ValidationError

from coglink.center.forward.registry import EVICTED_REASON, ConnectionRegistry
from coglink.center.http import (
    error_response,
    json_response,
    params_error,
    read_json_object,
    request_id_of,
)
from coglink.common.credentials import Secret, fingerprint_secret, generate_secret, hash_secret
from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.ids import new_device_code, new_device_id, new_ulid
from coglink.common.log import get_logger
from coglink.common.time import parse_rfc3339, to_rfc3339, utc_now, utc_now_rfc3339
from coglink.protocol.enroll import EnrollRequest, EnrollResponse, EnrollStatus
from coglink.protocol.errors import ErrorCode
from coglink.protocol.routes import ENROLL_PATH

logger = get_logger(__name__)

__all__ = [
    "MAX_CODE_ATTEMPTS",
    "EnrollOutcome",
    "EnrollRateLimiter",
    "EnrollService",
    "QuotaPolicy",
    "build_enroll_router",
]

#: `05` §3.1.1：候选码连续撞码上限，超了返回 `E_EDGE_ENROLL_CONFLICT`
#: （8 次仍撞 = 实现异常或码空间被污染，不是正常概率事件）。
MAX_CODE_ATTEMPTS = 8
#: `10` TOK-010 的输入取值：同 IP 100 次/分钟。`11` §2.2 的 center 配置里没有这一项，
#: 故做常量而不是新增配置键（`09` §3.3 禁止自行扩展配置契约）。
ENROLL_RATE_LIMIT = 100
ENROLL_RATE_WINDOW_SECONDS = 60.0
#: 限流器桶数超过这个量级才做一次清扫（每次请求都全表扫不划算）。
_SWEEP_THRESHOLD = 1024

#: `10` TOK-018：`device_secret` 的错误文案里绝不出现任何凭据片段。
TOKEN_ERROR_MESSAGE = "内置登记令牌无效或已不可用"
TOKEN_ERROR_HINT = "确认包内内置 token 未被吊销、批次未超 `max_uses`、未过期；无效则联系供方"

_DEVICE_CODE_CONFLICT = "device_code"
_INSTALL_CONFLICT = "install_id"


class _BatchExhausted(Exception):
    """批次用量已到 `max_uses`。用它而不是返回值，是为了让事务整体回滚。"""


class _QuotaExceeded(Exception):
    """配额已满且没有可淘汰的旧设备（或需要淘汰的条数超过单批上限）。"""

    def __init__(self, *, current: int, evictable: int) -> None:
        super().__init__(f"配额已满 current={current} evictable={evictable}")
        self.current = current
        self.evictable = evictable


@dataclass(frozen=True, slots=True)
class QuotaPolicy:
    """`11` §2.2 `edge.*` 的五个键在 enroll 里的投影（`05` §3.1.2(2)）。

    `max_devices=0` 表示不限（`11` §2.2 默认值），此时淘汰分支完全不可达。
    """

    max_devices: int = 0
    mode: str = "evict_oldest"
    grace_hours: int = 24
    cooldown_hours: int = 24
    batch_limit: int = 200

    @property
    def enabled(self) -> bool:
        return self.max_devices > 0

    def cutoff(self, now: datetime) -> str:
        """宽限期边界：最后活动时间早于它的才可能被淘汰。"""
        return to_rfc3339(now - timedelta(hours=self.grace_hours))


@dataclass(frozen=True, slots=True)
class _Batch:
    """通过校验的登记批次。用量上限不缓存在这里——它必须在写事务里带条件自增。"""

    enroll_id: str


@dataclass(frozen=True, slots=True)
class EnrollOutcome:
    """一次成功登记的结果。`device_secret` 明文只在这个对象里存在到写完响应为止。"""

    status: EnrollStatus
    device_id: str
    device_code: str
    device_secret: Secret
    center_time: str


@dataclass(frozen=True, slots=True)
class _Candidate:
    """一次「生成-插入」尝试的全部产物。

    单独成型是为了让写事务的函数签名拿到确定的参数，而不是闭包捕获循环变量
    （闭包捕获会让重试时拿到上一轮的码，这类缺陷很难看出来）。
    """

    device_id: str
    device_code: str
    secret: Secret
    sealed: str
    created_at: str


def _conflict_field(exc: sqlite3.IntegrityError) -> str | None:
    """判断是哪条唯一约束冲突（SQLite 的报文里带列名，见 `11` §3.2 的索引定义）。"""
    message = str(exc)
    if f"principal.{_DEVICE_CODE_CONFLICT}" in message:
        return _DEVICE_CODE_CONFLICT
    if f"principal.{_INSTALL_CONFLICT}" in message:
        return _INSTALL_CONFLICT
    return None


def token_error() -> CogLinkError:
    """无效/吊销/超限的统一错误：三者对外不可区分（`05` §3.1「失败语义」）。"""
    return CogLinkError(
        ErrorCode.E_EDGE_TOKEN,
        TOKEN_ERROR_MESSAGE,
        hint=TOKEN_ERROR_HINT,
        details={"next_action": "contact_vendor"},
    )


def quota_error(policy: QuotaPolicy, *, current: int, evictable: int) -> CogLinkError:
    """`03` §五：`details` 必须给 `max_devices` / `current` / `evictable`，且**不得靠重试自愈**。"""
    need = max(0, current + 1 - policy.max_devices)
    if evictable == 0:
        hint = (
            "配额内没有「宽限期外且当前不在线」的旧设备可淘汰：先清理不再使用的设备，"
            "或让管理员放宽 edge.max_devices；重试不会成功"
        )
    else:
        hint = (
            f"本次需淘汰 {need} 台，可淘汰候选 {evictable} 台（单批上限 {policy.batch_limit}）："
            "先分批清理旧设备再登记"
        )
    return CogLinkError(
        ErrorCode.E_EDGE_QUOTA,
        "设备总数已达上限，且没有可淘汰的旧设备",
        hint=hint,
        details={"max_devices": policy.max_devices, "current": current, "evictable": evictable},
    )


def evicted_error(*, hint: str) -> CogLinkError:
    """`03` §五：`E_DEVICE_EVICTED` 的 `next_action` 固定 `contact_vendor`（`retryable=false`）。"""
    return CogLinkError(
        ErrorCode.E_DEVICE_EVICTED,
        "设备已被移出活跃集",
        hint=hint,
        details={"next_action": "contact_vendor"},
    )


class EnrollRateLimiter:
    """进程内滑动窗口限流，按 key（`ip:…` / `batch:…`）分别计数。

    `04` §8.4 的默认部署是单进程，进程内窗口足够；多进程或反代之后要在网关层做同一件事
    （记在 `IMPLEMENTATION-NOTES.md`）。超限时**不**记录本次命中，避免「重试即延长封禁」。
    """

    def __init__(
        self,
        *,
        limit: int = ENROLL_RATE_LIMIT,
        window_seconds: float = ENROLL_RATE_WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._limit = limit
        self._window = window_seconds
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}

    def check(self, *keys: str) -> int | None:
        """记录一次命中；任一 key 超限则返回建议的 `retry_after_ms`，否则 `None`。"""
        now = self._clock()
        for key in keys:
            bucket = self._trim(key, now)
            if len(bucket) >= self._limit:
                elapsed = now - bucket[0]
                return max(1, math.ceil((self._window - elapsed) * 1000))
        for key in keys:
            self._trim(key, now).append(now)
        self._sweep(now)
        return None

    def _trim(self, key: str, now: float) -> deque[float]:
        bucket = self._hits.get(key)
        if bucket is None:
            bucket = deque()
            self._hits[key] = bucket
        while bucket and now - bucket[0] >= self._window:
            bucket.popleft()
        return bucket

    def _sweep(self, now: float) -> None:
        """定期丢掉已经过期或为空的桶，避免大量一次性 IP 把字典撑大。

        只看「桶里最后一条命中」，不要求这个 key 被再次访问过——否则一个再也不会出现的
        IP 会永远占着一个桶，清扫等于没做。
        """
        if len(self._hits) <= _SWEEP_THRESHOLD:
            return
        for key in [
            key
            for key, bucket in self._hits.items()
            if not bucket or now - bucket[-1] >= self._window
        ]:
            del self._hits[key]


class EnrollService:
    """enroll 的业务实现。所有写操作都经 `SingleWriter`，与 WS 面共用同一条写队列。"""

    def __init__(
        self,
        writer: SingleWriter,
        *,
        limiter: EnrollRateLimiter | None = None,
        quota: QuotaPolicy | None = None,
        registry: ConnectionRegistry | None = None,
    ) -> None:
        self._writer = writer
        self._limiter = limiter or EnrollRateLimiter()
        self._quota = quota or QuotaPolicy()
        self._registry = registry

    async def enroll(self, request: EnrollRequest, *, client_ip: str | None) -> EnrollOutcome:
        batch = await self._load_batch(request.edge_token)

        retry_after_ms = self._limiter.check(_ip_key(client_ip), f"batch:{batch.enroll_id}")
        if retry_after_ms is not None:
            await self._record_event(
                batch.enroll_id,
                device_id=new_device_id(),
                install_id=request.install_id,
                result="rejected",
                client_ip=client_ip,
                client_version=request.client_version,
            )
            raise CogLinkError(
                ErrorCode.E_EDGE_ENROLL_RATE,
                "登记请求过于频繁",
                hint="按 details.retry_after_ms 退避后重试；同一 IP 持续超限请核查是否在批量刷设备",
                details={"retry_after_ms": retry_after_ms},
            )

        row = await self._find_by_install(request.install_id)
        if row is None:
            return await self._create(batch, request, client_ip=client_ip)
        return await self._continue(batch, row, request, client_ip=client_ip)

    async def _continue(
        self,
        batch: _Batch,
        row: sqlite3.Row,
        request: EnrollRequest,
        *,
        client_ip: str | None,
    ) -> EnrollOutcome:
        """命中一条已有记录后的**唯一**分流点。

        两条入口共用它：正常路径（预查命中）与并发兜底（`INSERT` 撞 `install_id` 唯一约束后
        回查）。分流规则只有一句：**这条记录现在连不上 WS，就绝不能回 200 旧码**。

        少了这层，会出现「空成功」：200 + 原 `device_code`，而库里仍是 `enabled=0`、
        `purged_at` 非空，设备拿去 register 照样 `E_DEVICE_EVICTED`，反复来回却永远自愈不了
        （R1-01 的配额冷却期外重登、R1-02 的并发换码都栽在这里）。
        """
        blocked = self._blocked_state(row)
        if blocked is not None:
            await self._record_event(
                batch.enroll_id,
                device_id=str(row["entity_id"]),
                install_id=request.install_id,
                result="rejected",
                client_ip=client_ip,
                client_version=request.client_version,
            )
            raise blocked
        if self._needs_rotate(row, request):
            return await self._rotate(batch, row, request, client_ip=client_ip)
        return await self._refresh(batch, row, request, client_ip=client_ip)

    @staticmethod
    def _needs_rotate(row: sqlite3.Row, request: EnrollRequest) -> bool:
        """`05` §3.1.1：幂等与换码是两条分支，以下任一成立一律换码。

        - 请求带 `rotate_identity`（现场 `--force-new`）；
        - `reenroll_required_at` 非空（center 已作废，第 5 步「强制换码」）；
        - `purged_at` 非空（配额淘汰且已过冷却期，`_blocked_state` 已放行）。

        **裸 `enabled=0` 不在这里**：它既可能是「被 center 作废、该换码」，
        也可能是「被管理员禁用、不得自动入网」——只有 `reenroll_required_at` 能区分两者
        （`11` §6.6 的 state 推导）。把 `enabled=0` 一律当换码，设备就能自己绕过管理员
        的禁用重新入网（`04` §7.5：禁用 → `E_DEVICE_EVICTED`，客户端停在 blocked，
        **不得自动 enroll**）。所以这里只留三条明确判据。
        """
        return (
            request.rotate_identity
            or row["reenroll_required_at"] is not None
            or row["purged_at"] is not None
        )

    def _blocked_state(self, row: sqlite3.Row) -> CogLinkError | None:
        """终态判定：这条记录现在还能不能被 enroll 接回来（`05` §3.1.2、`04` §7.5）。

        三个终态互斥，判据按 `11` §6.6 的 state 推导顺序取：

        1. `purged_at` 非空 → 已被清理/淘汰。`manual` 是管理员明确做的决定，只能由
           `restore` 撤回；`quota` 是自动发生的，冷却期过后允许它带**新身份**回来
           （不然 `eviction_cooldown_hours` 等于无限期封禁）。
        2. `reenroll_required_at` 非空 → center 要求重登（`reset`）。这**不是**阻断态：
           `05` §3.1.2(1) 第 5 步要求设备带同一 `install_id` 回来时**强制换码**。
        3. 上面两个都空而 `enabled=0` → 管理员禁用。`04` §7.5 明确「禁用 → 客户端停在
           blocked，**不得自动 enroll**」，只有 `restore` 能撤回。

        第 3 条是 R2-01 修的缺陷：原先 `enabled=0` 被当成「该换码」，设备于是能自己
        绕过禁用重新入网——管理员的禁用形同虚设。
        """
        purged_at = row["purged_at"]
        if purged_at is not None:
            reason = str(row["purge_reason"] or "")
            if reason != "quota":
                return evicted_error(
                    hint="该设备已被管理员清理：请管理员在管理页面 restore 或放宽配额后重新登记，"
                    "本机不得自动重新申领"
                )
            released = parse_rfc3339(str(purged_at)) + timedelta(hours=self._quota.cooldown_hours)
            if utc_now() < released:
                return evicted_error(
                    hint=f"设备因配额被淘汰，冷却期 {self._quota.cooldown_hours} 小时内"
                    "不接受重新登记；请管理员 restore 或放宽配额"
                )
            return None
        if row["reenroll_required_at"] is not None:
            return None
        if not int(row["enabled"]):
            return evicted_error(
                hint="该设备已被管理员禁用：请管理员在管理页面 restore 后再重新登记，"
                "本机不得自动重新申领"
            )
        return None

    # ------------------------------------------------------------ 读路径

    async def _load_batch(self, token: SecretStr) -> _Batch:
        row = await self._writer.fetch_one(
            "SELECT enroll_id, expires_at FROM edge_enroll_token"
            " WHERE token_hash = ? AND enabled = 1",
            (fingerprint_secret(token.get_secret_value()),),
        )
        if row is None:
            raise token_error()
        expires_at = row["expires_at"]
        if expires_at is not None and parse_rfc3339(str(expires_at)) <= utc_now():
            raise token_error()
        return _Batch(enroll_id=str(row["enroll_id"]))

    async def _find_by_install(self, install_id: str) -> sqlite3.Row | None:
        return await self._writer.fetch_one(
            "SELECT principal_id, entity_id, device_code, reenroll_required_at, enabled,"
            " purged_at, purge_reason FROM principal WHERE install_id = ?",
            (install_id,),
        )

    def _online(self) -> frozenset[str]:
        """取一次在线快照。`ConnectionRegistry` 自带锁，故写线程里调用同样安全。"""
        return frozenset() if self._registry is None else self._registry.online()

    # ------------------------------------------------------------ 写路径

    async def _create(
        self, batch: _Batch, request: EnrollRequest, *, client_ip: str | None
    ) -> EnrollOutcome:
        device_id = new_device_id()
        for _ in range(MAX_CODE_ATTEMPTS):
            secret = generate_secret()
            candidate = _Candidate(
                device_id=device_id,
                device_code=new_device_code(),
                secret=secret,
                sealed=hash_secret(secret),
                created_at=utc_now_rfc3339(),
            )
            work = partial(
                self._insert_new,
                batch=batch,
                request=request,
                candidate=candidate,
                client_ip=client_ip,
            )

            try:
                evicted = await self._writer.transaction(work)
            except _BatchExhausted:
                await self._record_event(
                    batch.enroll_id,
                    device_id=device_id,
                    install_id=request.install_id,
                    result="rejected",
                    client_ip=client_ip,
                    client_version=request.client_version,
                )
                raise token_error() from None
            except _QuotaExceeded as exc:
                await self._record_event(
                    batch.enroll_id,
                    device_id=device_id,
                    install_id=request.install_id,
                    result="rejected",
                    client_ip=client_ip,
                    client_version=request.client_version,
                )
                raise quota_error(
                    self._quota, current=exc.current, evictable=exc.evictable
                ) from None
            except sqlite3.IntegrityError as exc:
                field = _conflict_field(exc)
                if field == _INSTALL_CONFLICT:
                    # 并发下同一 `install_id` 被别的请求先插进去了：按重试处理（`05` §3.1.1）。
                    # 「按重试处理」不等于「当幂等处理」：对手可能已经换过码、或本请求就带着
                    # `rotate_identity`，复用的分流点会把这些情形继续送到换码分支（R1-02）。
                    existing = await self._find_by_install(request.install_id)
                    if existing is None:
                        raise
                    return await self._continue(batch, existing, request, client_ip=client_ip)
                if field == _DEVICE_CODE_CONFLICT:
                    continue
                raise
            await self._disconnect_evicted(evicted)
            return EnrollOutcome(
                status=EnrollStatus.REGISTERED,
                device_id=candidate.device_id,
                device_code=candidate.device_code,
                device_secret=candidate.secret,
                center_time=candidate.created_at,
            )

        await self._record_event(
            batch.enroll_id,
            device_id=device_id,
            install_id=request.install_id,
            result="conflict",
            client_ip=client_ip,
            client_version=request.client_version,
        )
        raise CogLinkError(
            ErrorCode.E_EDGE_ENROLL_CONFLICT,
            f"设备码连续 {MAX_CODE_ATTEMPTS} 次撞码",
            hint="码空间异常或实现有问题，联系供方重建批次",
            details={"attempts": MAX_CODE_ATTEMPTS, "next_action": "contact_vendor"},
        )

    def _insert_new(
        self,
        conn: sqlite3.Connection,
        *,
        batch: _Batch,
        request: EnrollRequest,
        candidate: _Candidate,
        client_ip: str | None,
    ) -> list[str]:
        # 用量在同一事务里带条件自增：条件不满足即回滚，避免并发下超额登记。
        updated = conn.execute(
            "UPDATE edge_enroll_token SET used_count = used_count + 1"
            " WHERE enroll_id = ? AND (max_uses IS NULL OR used_count < max_uses)",
            (batch.enroll_id,),
        ).rowcount
        if updated != 1:
            raise _BatchExhausted
        evicted = self._enforce_quota(
            conn,
            install_id=request.install_id,
            new_device_id=candidate.device_id,
        )
        conn.execute(
            "INSERT INTO principal (principal_id, role, entity_id, device_code, install_id,"
            " secret_hash, client_version, created_at) VALUES (?, 'edge', ?, ?, ?, ?, ?, ?)",
            (
                new_ulid(),
                candidate.device_id,
                candidate.device_code,
                request.install_id,
                candidate.sealed,
                request.client_version,
                candidate.created_at,
            ),
        )
        self._insert_event(
            conn,
            batch.enroll_id,
            candidate.device_id,
            request.install_id,
            "registered",
            client_ip,
            request.client_version,
            candidate.created_at,
        )
        return evicted

    async def _refresh(
        self,
        batch: _Batch,
        row: sqlite3.Row,
        request: EnrollRequest,
        *,
        client_ip: str | None,
    ) -> EnrollOutcome:
        """幂等命中：不新增记录、`used_count` 不重复计数，只轮换 `device_secret`。

        只有「正常记录 + 未要求换码」会走到这里（分流见 `_needs_rotate` 与 `_blocked_state`）；
        任何 `purged_at` / `reenroll_required_at` / `enabled=0` 的行都不该由本函数回 200，
        否则设备拿到的是个用不上的码。
        """
        secret = generate_secret()
        sealed = hash_secret(secret)
        now = utc_now_rfc3339()
        principal_id = str(row["principal_id"])
        device_id = str(row["entity_id"])
        device_code = str(row["device_code"])

        def work(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE principal SET secret_hash = ?, client_version = COALESCE(?, client_version)"
                " WHERE principal_id = ?",
                (sealed, request.client_version, principal_id),
            )
            self._insert_event(
                conn,
                batch.enroll_id,
                device_id,
                request.install_id,
                "already_registered",
                client_ip,
                request.client_version,
                now,
            )

        await self._writer.transaction(work)
        return EnrollOutcome(
            status=EnrollStatus.ALREADY_REGISTERED,
            device_id=device_id,
            device_code=device_code,
            device_secret=secret,
            center_time=now,
        )

    async def _rotate(
        self,
        batch: _Batch,
        row: sqlite3.Row,
        request: EnrollRequest,
        *,
        client_ip: str | None,
    ) -> EnrollOutcome:
        """换码：旧记录作废（`enabled=0` + `superseded_by` + `install_id=NULL`），新记录接管。

        与幂等是两条分支、不能共存（`05` §3.1.1）：少了这条，`--force-new` 会被幂等吃掉。
        换码不额外消耗批次用量——同一台机器换身份，不该把额度烧光。
        """
        old_principal_id = str(row["principal_id"])
        new_id = new_device_id()

        for _ in range(MAX_CODE_ATTEMPTS):
            secret = generate_secret()
            candidate = _Candidate(
                device_id=new_id,
                device_code=new_device_code(),
                secret=secret,
                sealed=hash_secret(secret),
                created_at=utc_now_rfc3339(),
            )
            work = partial(
                self._rotate_tx,
                batch=batch,
                request=request,
                candidate=candidate,
                old_principal_id=old_principal_id,
                client_ip=client_ip,
            )

            try:
                evicted = await self._writer.transaction(work)
            except sqlite3.IntegrityError as exc:
                field = _conflict_field(exc)
                if field == _INSTALL_CONFLICT:
                    # 并发换码：两个 `rotate_identity=true` 的请求抢同一个 `install_id`，
                    # 败者的 UPDATE 打在已作废的旧行上、INSERT 撞 `uq_principal_install`
                    # （`05` §3.1.1「撞唯一约束时视为重试，返回已存在的那条记录」）。
                    # 照 create 分支（`enroll.py:467-478`）的现成范式处理：重查当前
                    # 记录并重新分流——带 `rotate_identity` 的会在新记录上再换一次码，
                    # 最后一笔生效，库里始终只有一条 `enabled=1` 持有该 `install_id`。
                    # **不能**改成返回别人的明文 `device_secret`（库里只有哈希，拿不到），
                    # 也不新增错误码（`09` §3.1 冻结码表，`05` 没有这个码）。
                    existing = await self._find_by_install(request.install_id)
                    if existing is None:
                        raise
                    return await self._continue(batch, existing, request, client_ip=client_ip)
                if field == _DEVICE_CODE_CONFLICT:
                    continue
                raise
            except _QuotaExceeded as exc:
                await self._record_event(
                    batch.enroll_id,
                    device_id=str(row["entity_id"]),
                    install_id=request.install_id,
                    result="rejected",
                    client_ip=client_ip,
                    client_version=request.client_version,
                )
                raise quota_error(
                    self._quota, current=exc.current, evictable=exc.evictable
                ) from None
            await self._disconnect_evicted(evicted)
            return EnrollOutcome(
                status=EnrollStatus.REGISTERED,
                device_id=candidate.device_id,
                device_code=candidate.device_code,
                device_secret=candidate.secret,
                center_time=candidate.created_at,
            )

        raise CogLinkError(
            ErrorCode.E_EDGE_ENROLL_CONFLICT,
            f"设备码连续 {MAX_CODE_ATTEMPTS} 次撞码",
            hint="码空间异常或实现有问题，联系供方重建批次",
            details={"attempts": MAX_CODE_ATTEMPTS, "next_action": "contact_vendor"},
        )

    def _rotate_tx(
        self,
        conn: sqlite3.Connection,
        *,
        batch: _Batch,
        request: EnrollRequest,
        candidate: _Candidate,
        old_principal_id: str,
        client_ip: str | None,
    ) -> list[str]:
        # 先作废旧记录再查配额：旧记录随即 `enabled=0`，不会把自己算进「已用台数」，
        # 否则换码这台机器会在满配额时把自己挤掉一台别人。
        conn.execute(
            "UPDATE principal SET enabled = 0, superseded_by = ?, install_id = NULL"
            " WHERE principal_id = ?",
            (candidate.device_id, old_principal_id),
        )
        evicted = self._enforce_quota(
            conn,
            install_id=request.install_id,
            new_device_id=candidate.device_id,
        )
        conn.execute(
            "INSERT INTO principal (principal_id, role, entity_id, device_code, install_id,"
            " secret_hash, client_version, created_at) VALUES (?, 'edge', ?, ?, ?, ?, ?, ?)",
            (
                new_ulid(),
                candidate.device_id,
                candidate.device_code,
                request.install_id,
                candidate.sealed,
                request.client_version,
                candidate.created_at,
            ),
        )
        self._insert_event(
            conn,
            batch.enroll_id,
            candidate.device_id,
            request.install_id,
            "registered",
            client_ip,
            request.client_version,
            candidate.created_at,
        )
        return evicted

    # ------------------------------------------------------------ 配额淘汰

    def _enforce_quota(
        self,
        conn: sqlite3.Connection,
        *,
        install_id: str,
        new_device_id: str,
    ) -> list[str]:
        """`05` §3.1.2(2) 的伪代码，逐句落到**本事务内**。

        返回被淘汰的 `entity_id`（提交后由调用方断连）；候选不足时抛 `_QuotaExceeded`
        让整个事务回滚——「一条都不淘汰」与「登记成功」必须同生共死。

        在线快照在这里取，而不是在调用方事务外取一次再带进来：快照与 UPDATE 之间若又有
        设备连上来，那条新连接就会被当成「不在线」淘汰掉（S23「当前在线的一律不参与」）。

        取快照的时机也决定了这个函数必须待在写事务里——判据是「快照那一刻在线的设备
        一律不参与淘汰」，所以判定与淘汰必须落在同一个临界区，中间不能有别的读看到
        过期的在线集合。
        """
        policy = self._quota
        if not policy.enabled:
            return []
        current = int(
            conn.execute(
                "SELECT COUNT(*) FROM principal"
                " WHERE role = 'edge' AND enabled = 1 AND purged_at IS NULL"
            ).fetchone()[0]
        )
        need = current + 1 - policy.max_devices
        if need <= 0:
            return []
        if policy.mode != "evict_oldest":
            raise _QuotaExceeded(current=current, evictable=0)

        cutoff = policy.cutoff(utc_now())
        online = self._online()
        where, params = self._candidate_filter(install_id, cutoff, online=online)
        if need > policy.batch_limit:
            total = int(
                conn.execute(f"SELECT COUNT(*) FROM principal{where}", params).fetchone()[0]
            )
            raise _QuotaExceeded(current=current, evictable=total)

        rows = conn.execute(
            f"SELECT principal_id, entity_id FROM principal{where}"
            " ORDER BY IFNULL(last_seen_at, created_at) ASC, created_at ASC LIMIT ?",
            (*params, need),
        ).fetchall()
        if len(rows) < need:
            raise _QuotaExceeded(current=current, evictable=len(rows))

        # 快照与 UPDATE 之间仍可能有连接建立：`registry.add` 走的是事件循环线程，
        # 不经过写队列，不必等这个事务。所以临淘汰前再取一次在线集合；这期间连上来的
        # 设备一律不参与淘汰（`05` §3.1.2(2)），因此改用新集合重选候选，而不是把
        # 它从已选中的行里剔掉——剔掉会让「本来能淘汰一台」变成「一台都淘汰不了」。
        live = self._online()
        if live != online:
            where, params = self._candidate_filter(install_id, cutoff, online=live)
            rows = conn.execute(
                f"SELECT principal_id, entity_id FROM principal{where}"
                " ORDER BY IFNULL(last_seen_at, created_at) ASC, created_at ASC LIMIT ?",
                (*params, need),
            ).fetchall()
            if len(rows) < need:
                raise _QuotaExceeded(current=current, evictable=len(rows))

        stamped = utc_now_rfc3339()
        for row in rows:
            conn.execute(
                "UPDATE principal SET enabled = 0, purged_at = ?, purge_reason = 'quota',"
                " evicted_by_device_id = ? WHERE principal_id = ?",
                (stamped, new_device_id, str(row["principal_id"])),
            )
        return [str(row["entity_id"]) for row in rows]

    @staticmethod
    def _candidate_filter(
        install_id: str, cutoff: str, *, online: frozenset[str]
    ) -> tuple[str, list[object]]:
        """候选条件：同 role、仍活跃、本次正在登记的那台、宽限期内与当前在线的都不参与。"""
        clauses = [
            "role = 'edge'",
            "enabled = 1",
            "purged_at IS NULL",
            "(install_id IS NULL OR install_id <> ?)",
            "IFNULL(last_seen_at, created_at) < ?",
        ]
        params: list[object] = [install_id, cutoff]
        if online:
            placeholders = ", ".join("?" for _ in online)
            clauses.append(f"entity_id NOT IN ({placeholders})")
            params.extend(sorted(online))
        return " WHERE " + " AND ".join(clauses), params

    async def _disconnect_evicted(self, entity_ids: Sequence[str]) -> None:
        """提交之后再断连：事务回滚时不能留下「人已被踢、库里没改」的中间态。"""
        if self._registry is None:
            return
        for entity_id in entity_ids:
            await self._registry.disconnect(entity_id, reason=EVICTED_REASON)

    # ------------------------------------------------------------ 留痕

    async def _record_event(
        self,
        enroll_id: str,
        *,
        device_id: str,
        install_id: str,
        result: str,
        client_ip: str | None,
        client_version: str | None,
    ) -> None:
        await self._writer.execute(
            "INSERT INTO edge_enroll_event (event_id, enroll_id, device_id, install_id, result,"
            " client_ip, client_version, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                new_ulid(),
                enroll_id,
                device_id,
                install_id,
                result,
                client_ip,
                client_version,
                utc_now_rfc3339(),
            ),
        )

    def _insert_event(
        self,
        conn: sqlite3.Connection,
        enroll_id: str,
        device_id: str,
        install_id: str,
        result: str,
        client_ip: str | None,
        client_version: str | None,
        now: str,
    ) -> None:
        conn.execute(
            "INSERT INTO edge_enroll_event (event_id, enroll_id, device_id, install_id, result,"
            " client_ip, client_version, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (new_ulid(), enroll_id, device_id, install_id, result, client_ip, client_version, now),
        )


def _ip_key(client_ip: str | None) -> str:
    return f"ip:{client_ip or 'unknown'}"


def _client_ip(request: Request) -> str | None:
    return None if request.client is None else request.client.host


def build_enroll_router(service: EnrollService) -> APIRouter:
    """挂 `POST /api/v1/edge/enroll`。路径取自 `protocol.routes`，不在这里另写一份字面量。"""
    router = APIRouter()

    @router.post(ENROLL_PATH)
    async def enroll(request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            body = await read_json_object(request)
            parsed = EnrollRequest.model_validate(body)
        except ValidationError as exc:
            return error_response(params_error(exc), request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

        try:
            outcome = await service.enroll(parsed, client_ip=_client_ip(request))
        except CogLinkError as exc:
            # 拒绝路径必须有日志：`05` §3.1 要求登记全量留痕，库里那张表只记到批次，
            # 排障时还要能按 `request_id` 把「为什么拒」和同一请求的其它日志串起来。
            logger.warning(
                "设备登记被拒",
                code=str(exc.code),
                install_id=parsed.install_id,
                client_version=parsed.client_version,
            )
            return error_response(exc, request_id=request_id)

        payload = EnrollResponse(
            status=outcome.status,
            device_id=outcome.device_id,
            device_code=outcome.device_code,
            device_secret=SecretStr(outcome.device_secret.reveal()),
            center_time=outcome.center_time,
        ).to_wire()
        status_code = 201 if outcome.status is EnrollStatus.REGISTERED else 200
        # `device_secret` 绝不进日志：它是这台设备之后唯一的凭据（SEC-001）。
        logger.info(
            "设备登记完成",
            device_id=outcome.device_id,
            device_code=outcome.device_code,
            status=str(outcome.status),
        )
        return json_response(payload, status_code=status_code, request_id=request_id)

    return router
