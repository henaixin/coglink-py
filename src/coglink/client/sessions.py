"""local-client 的会话表：`ljb_connect` / `ljb_session` / `ljb_disconnect` 的底座（P2-07）。

`03` §2.3 的三条硬规则在这里落地：

1. **`ljb_session` 是复数。** 常驻进程可以同时持有多个会话，不存在「当前唯一
   conn_id」。`active_conn_id` 只是一个**缺省值**，最近的 `connect` / `call` 决定它。
2. **禁止静默切换。** 活跃会话进入 `lost` 时，**不得**把活跃指针挪到另一台设备——
   那会让下一条命令打到错的机器上。指针原样保留，`ljb_call` 用原会话报错，
   由 Agent 显式重新 `connect`。这条是本模块最容易被"优化"掉的约束。
3. **绝不持有或返回密码。** 会话只记 `credential.source` 与 `persistent`；
   密码对象用完即弃，不进日志、不进 `repr`、不落库。

`state` 四值与 `11` §7.2 一致：`connecting` / `ready` / `degraded` / `lost`。
本模块是纯内存表 + 本地 `local_task` 库：进程重启后会话全部消失（`persistent`
只描述**凭据**能否被系统安全存储记住，不描述会话本身），因此重启后 `ljb_session`
返回空数组，需要重新 `ljb_connect`——这与"禁止静默重连"同源。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final

from coglink.common.time import utc_now


class SessionState(StrEnum):
    """`11` §7.2：`lost` 表示连接已断、客户端正在自动重连。"""

    CONNECTING = "connecting"
    READY = "ready"
    DEGRADED = "degraded"
    LOST = "lost"


#: 会话状态的合法迁移。只用于断言与测试，不是运行时守卫——
#: 真正决定迁不迁的是事件（连上 / 断线 / 重连中 / 断开），不是状态本身。
ALLOWED_TRANSITIONS: Final[dict[SessionState, frozenset[SessionState]]] = {
    SessionState.CONNECTING: frozenset({SessionState.READY, SessionState.LOST}),
    SessionState.READY: frozenset({SessionState.DEGRADED, SessionState.LOST}),
    SessionState.DEGRADED: frozenset({SessionState.READY, SessionState.LOST}),
    SessionState.LOST: frozenset({SessionState.READY}),
}


class CredentialSource(StrEnum):
    """`11` §7.2：凭据只以来源枚举暴露，不返回密码、token、路径或引用。"""

    KEYRING = "keyring"
    DPAPI = "dpapi"
    KEYCHAIN = "keychain"
    MEMORY = "memory"
    ENV = "env"


@dataclass(frozen=True, slots=True)
class Credential:
    """凭据的**可暴露部分**。刻意没有 `secret` 字段——存进来就一定会漏出去。"""

    source: CredentialSource
    persistent: bool


@dataclass(frozen=True, slots=True)
class Session:
    """一条会话。字段顺序与 `11` §7.2 的 `sessions[]` 一致。"""

    conn_id: str
    device_id: str
    device_name: str
    purpose: str
    state: SessionState
    connected_at: datetime
    last_activity_at: datetime

    def to_wire(self) -> dict[str, object]:
        """`11` §7.2 的会话对象。**不含**任何凭据字段（由调用方另行挂 `credential`）。"""
        return {
            "conn_id": self.conn_id,
            "device_id": self.device_id,
            "device_name": self.device_name,
            "purpose": self.purpose,
            "state": self.state.value,
            "connected_at": _rfc3339(self.connected_at),
            "last_activity_at": _rfc3339(self.last_activity_at),
        }


def _rfc3339(moment: datetime) -> str:
    """统一成 `...Z` 的形式（`11` 全文示例都是 Z 结尾，不带 `+00:00`）。"""
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class SessionError(Exception):
    """会话操作被拒。带一个错误码名，供上层组装统一错误对象。

    这里**不自造错误码**：`code` 用的是 `protocol.errors.ErrorCode` 的成员名，
    由工具层映射成 `ErrorObject`。
    """

    def __init__(self, code_name: str, message: str) -> None:
        super().__init__(message)
        self.code_name = code_name
        self.message = message


@dataclass
class SessionTable:
    """会话表。**纯内存**，不做持久化、不自动重连、不静默切换。"""

    sessions: dict[str, Session] = field(default_factory=dict)
    active_conn_id: str | None = None

    # ---------------------------------------------------------------- 查询

    def all(self) -> list[Session]:
        """全部会话，按建立时间升序——顺序稳定，便于断言与阅读。"""
        return sorted(self.sessions.values(), key=lambda item: item.connected_at)

    def get(self, conn_id: str) -> Session | None:
        return self.sessions.get(conn_id)

    def resolve(self, conn_id: str | None) -> Session:
        """把可选的 `conn_id` 解析成一条确定的会话。

        缺省取 `active_conn_id`；两者都没有 → `E_TASK_NOT_STARTED`（可重试的「还没连」，
        不是「不存在」）。指定了一个不存在的 `conn_id` → `E_SESSION_FOREIGN`
        （`§5` 第 9 条的读法：只有它不改变「会话属于谁」的语义）。
        """
        if conn_id is None:
            if self.active_conn_id is None or self.active_conn_id not in self.sessions:
                raise SessionError("E_TASK_NOT_STARTED", "当前没有活跃会话，请先 ljb_connect")
            return self.sessions[self.active_conn_id]
        session = self.sessions.get(conn_id)
        if session is None:
            raise SessionError("E_SESSION_FOREIGN", f"会话 {conn_id} 不属于当前客户端")
        return session

    def active(self) -> Session | None:
        """活跃会话；指针悬空时返回 `None`（不抛，供只读查询用）。"""
        if self.active_conn_id is None:
            return None
        return self.sessions.get(self.active_conn_id)

    # ---------------------------------------------------------------- 变更

    def open(
        self,
        *,
        conn_id: str,
        device_id: str,
        device_name: str,
        purpose: str = "",
        now: datetime | None = None,
    ) -> Session:
        """登记一条新会话并把它设为活跃。重复 `conn_id` 直接拒——不静默覆盖。"""
        if conn_id in self.sessions:
            raise SessionError("E_SESSION_FOREIGN", f"会话 {conn_id} 已存在，不能重复登记")
        moment = now or utc_now()
        session = Session(
            conn_id=conn_id,
            device_id=device_id,
            device_name=device_name,
            purpose=purpose,
            state=SessionState.CONNECTING,
            connected_at=moment,
            last_activity_at=moment,
        )
        self.sessions[conn_id] = session
        self.active_conn_id = conn_id
        return session

    def mark_ready(self, conn_id: str, *, now: datetime | None = None) -> Session:
        return self._transition(conn_id, SessionState.READY, now=now)

    def mark_degraded(self, conn_id: str, *, now: datetime | None = None) -> Session:
        return self._transition(conn_id, SessionState.DEGRADED, now=now)

    def mark_lost(self, conn_id: str, *, now: datetime | None = None) -> Session:
        """连接断开。

        **不动 `active_conn_id`。** 这是 `03` §2.3 的「禁止静默切换」：指针跟着
        用户最后一次显式选择走，不跟着"哪台还活着"走。指针留在一个 `lost` 会话上
        是**正确**的终态——它让下一次 `ljb_call` 报出真实原因，而不是偷偷打到别的机器。
        """
        return self._transition(conn_id, SessionState.LOST, now=now)

    def touch(self, conn_id: str, *, now: datetime | None = None) -> Session:
        """记一次活跃（`ljb_call` 成功发出）。同时把活跃指针指向它。"""
        session = self.sessions.get(conn_id)
        if session is None:
            raise SessionError("E_SESSION_FOREIGN", f"会话 {conn_id} 不属于当前客户端")
        updated = Session(
            conn_id=session.conn_id,
            device_id=session.device_id,
            device_name=session.device_name,
            purpose=session.purpose,
            state=session.state,
            connected_at=session.connected_at,
            last_activity_at=now or utc_now(),
        )
        self.sessions[conn_id] = updated
        self.active_conn_id = conn_id
        return updated

    def close(self, conn_id: str | None) -> str | None:
        """关闭一条会话，返回它的 `conn_id`；**无会话可断时返回 `None`**。

        缺省取活跃会话。**断开是幂等操作**（R2 审核裁定，依据 `11` §7.2 的 `closed`
        布尔）：本来就没有会话可断，等于「已经断干净了」，不该报错——报错会让调用方
        为了做清理还得先包一层 `try`，而且 `E_TASK_NOT_STARTED` 按 `03` §5.2 的定义是
        「超时但确定未执行」，属任务层语义，用在会话层会误导重试判断。
        因此 `conn_id is None` 且没有活跃会话时返回 `None`，由调用方映射成
        `{"conn_id": null, "closed": false}`。

        指定了一个不存在的 `conn_id` 仍然拒：那是在说「这条会话不是你的」，
        与「手上没有任何会话」是两码事，静默当成成功会掩盖 conn_id 传错。

        同时清掉自动重连状态（本轮没有重连实现，但指针必须一并处理：关掉活跃会话后
        不能留下一个指向已删除会话的悬空指针，否则下一次 `ljb_call` 的报错会变成
        「会话不属于你」而不是「还没连」）。
        """
        if conn_id is None and self.active() is None:
            return None
        session = self.resolve(conn_id)
        self.sessions.pop(session.conn_id, None)
        if self.active_conn_id == session.conn_id:
            # 悬空指针比空指针更容易误导：清掉，让下一次 resolve 报「还没连」。
            self.active_conn_id = None
        return session.conn_id

    def _transition(
        self, conn_id: str, target: SessionState, *, now: datetime | None = None
    ) -> Session:
        session = self.sessions.get(conn_id)
        if session is None:
            raise SessionError("E_SESSION_FOREIGN", f"会话 {conn_id} 不属于当前客户端")
        if target not in ALLOWED_TRANSITIONS[session.state]:
            raise SessionError("E_CONFLICT", f"会话 {conn_id} 不能从 {session.state} 迁到 {target}")
        updated = Session(
            conn_id=session.conn_id,
            device_id=session.device_id,
            device_name=session.device_name,
            purpose=session.purpose,
            state=target,
            connected_at=session.connected_at,
            last_activity_at=now or utc_now(),
        )
        self.sessions[conn_id] = updated
        return updated

    def open_local(
        self,
        *,
        conn_id: str | None = None,
        device_name: str = "本机",
        purpose: str = "local",
        now: datetime | None = None,
    ) -> Session:
        """登记一台本机会话：**直接 ready**，不需要 WS 连接、不需要密码。

        本机会话不经过网络，没有可断的链路，因此不存在 `connecting` / `lost`。
        内部仍走 `open` + `mark_ready`：字段构造与迁移审计和普通会话完全一致，
        避免复制一份 `Session(...)` 时漏字段（`active_conn_id` 的语义不变）。
        """
        from coglink.client.local_exec import LOCAL_DEVICE_ID
        from coglink.common.ids import new_conn_id

        session = self.open(
            conn_id=conn_id or new_conn_id(),
            device_id=LOCAL_DEVICE_ID,
            device_name=device_name,
            purpose=purpose,
            now=now,
        )
        return self.mark_ready(session.conn_id, now=now)

    # ---------------------------------------------------------------- 提示

    def warnings_for(self, session: Session, credential: Credential) -> list[str]:
        """`persistent=false` 时必须带 warning（`11` §7.2 末段）。

        `lost` 也带一条：Agent 最需要知道「下一次 `ljb_call` 可能返回
        `E_TASK_UNKNOWN`」，否则它会把连接问题误判成任务问题。
        """
        warnings: list[str] = []
        if not credential.persistent:
            warnings.append("当前无系统安全存储，凭据仅保存在内存；客户端重启后需重新 ljb_connect")
        if session.state is SessionState.LOST:
            warnings.append("会话连接已断开，客户端不会自动切换设备；请重新 ljb_connect 后再调用")
        return warnings


#: `ljb_devices` 的快照有效期：超过即标 `stale`（`03` §2.3「5 分钟」）。
SNAPSHOT_STALE_AFTER: Final = timedelta(minutes=5)
