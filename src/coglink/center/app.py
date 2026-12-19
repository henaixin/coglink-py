"""center 进程装配：一个 FastAPI app + 一个运行时（`04` §8.4 同进程默认部署）。

本轮挂两个 WS 端点、`POST /api/v1/edge/enroll` 与三个 Admin 设备身份端点
（`reset`/`restore`/`purge`）。其余 `/api/v1/*` 与 `/admin` 按轮次逐步接入；
`/openapi.json` 由 P4-07 从真实路由生成，`/docs` 仍未开放。
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from coglink import __version__
from coglink.center.admin.api import AdminApiService, build_admin_router
from coglink.center.admin.audit import AdminAudit, IdempotencyStore
from coglink.center.admin.audit_api import AuditQueryService, build_audit_router
from coglink.center.admin.auth import AdminAuthenticator
from coglink.center.admin.auth_api import build_auth_router
from coglink.center.admin.csrf import install_csrf_middleware
from coglink.center.admin.enroll_tokens import EnrollTokenService, build_enroll_token_router
from coglink.center.admin.gate import AdminGate
from coglink.center.admin.identity import DeviceAdminService, build_identity_router
from coglink.center.admin.kb import AdminKbService, build_admin_kb_router
from coglink.center.admin.login import LoginService
from coglink.center.admin.pages import build_pages_router
from coglink.center.admin.sessions import SessionSigner, SessionStore
from coglink.center.admin.tasks import TaskAudit
from coglink.center.admin.tasks_api import build_tasks_router
from coglink.center.admin.tokens import AdminTokenService
from coglink.center.client_enroll import ClientEnrollmentService, build_client_enroll_router
from coglink.center.forward.auth import Authenticator
from coglink.center.forward.enroll import EnrollService, QuotaPolicy, build_enroll_router
from coglink.center.forward.hub import ForwardHub
from coglink.center.forward.tasks import TaskManager
from coglink.center.forward.watchdog import Watchdog
from coglink.center.forward.ws import build_router
from coglink.center.http import (
    error_response,
    install_body_limit_middleware,
    params_error,
    request_id_of,
)
from coglink.center.knowledge.api import build_kb_router
from coglink.center.openapi import install_openapi
from coglink.center.runtime import CenterRuntime
from coglink.center.tokens_sync import sync_admin, sync_tokens, validate_startup_credentials
from coglink.common.config import CenterConfig
from coglink.common.log import bind_context
from coglink.common.secret_key import load_secret_key

_ADMIN_PATH_PREFIXES = ("/admin", "/api/v1/admin")
_ADMIN_CSP = (
    "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none';"
    " object-src 'none'; base-uri 'self'; form-action 'self'"
)


def _is_admin_surface(path: str) -> bool:
    return any(path == prefix or path.startswith(f"{prefix}/") for prefix in _ADMIN_PATH_PREFIXES)


def _quota_policy(config: CenterConfig) -> QuotaPolicy:
    """`11` §2.2 的 `edge.*` 五个键原样投影——不在实现里另立默认值。"""
    edge = config.edge
    return QuotaPolicy(
        max_devices=edge.max_devices,
        mode=edge.eviction,
        grace_hours=edge.eviction_grace_hours,
        cooldown_hours=edge.eviction_cooldown_hours,
        batch_limit=edge.purge_batch_limit,
    )


def create_app(config: CenterConfig) -> FastAPI:
    """按配置装配 app。库的打开与迁移发生在 lifespan 里，不在构造期。

    签名密钥在这里同步读取：缺失时**装配即失败**，不进入监听，也不静默生成新密钥
    （`specs/R4-P4.md` 注 11）。CLI 的 `serve` 会把它转成一句可直接照做的提示。
    """
    # `08` §九：secret_key 只用于会话签名；缺它时启动失败，已登录会话不会无声失效。
    validate_startup_credentials(config)
    signer = SessionSigner(load_secret_key(config.security.secret_key_file))
    runtime = CenterRuntime(config)
    enroll = EnrollService(
        runtime.forward_writer,
        quota=_quota_policy(config),
        registry=runtime.registry,
    )
    audit = AdminAudit(runtime.admin_writer)
    idempotency = IdempotencyStore(runtime.admin_writer)
    sessions = SessionStore(runtime.admin_writer)
    login_service = LoginService(
        runtime.admin_writer,
        sessions=sessions,
        audit=audit,
        session_hours=config.security.session_hours,
        max_attempts=config.security.max_login_attempts,
        window_seconds=config.security.login_window_seconds,
    )
    token_service = AdminTokenService(
        runtime.admin_writer,
        audit=audit,
        default_ttl_days=config.security.admin_token_ttl_days,
    )
    task_manager = TaskManager(runtime.forward_writer, runtime.registry)
    forward_hub = ForwardHub(runtime.forward_writer, runtime.registry, task_manager)
    watchdog = Watchdog(
        runtime.forward_writer,
        runtime.registry,
        interval_seconds=config.tasks.watchdog_interval_seconds,
    )
    task_audit = TaskAudit(runtime.forward_writer)
    device_admin = DeviceAdminService(
        forward=runtime.forward_writer,
        audit=audit,
        registry=runtime.registry,
        purge_batch_limit=config.edge.purge_batch_limit,
    )
    # R20：登记令牌批次（`04` §7.3/§7.5 的冻结路由，本轮补齐实现）。
    enroll_tokens = EnrollTokenService(runtime.forward_writer, audit=audit)
    client_enroll = ClientEnrollmentService(
        forward=runtime.forward_writer,
        knowledge=runtime.knowledge_writer,
    )
    admin_authenticator = AdminAuthenticator(runtime.admin_writer, signer=signer)
    admin_gate = AdminGate(
        authenticator=admin_authenticator,
        sessions=sessions,
        audit=audit,
    )
    admin_api = AdminApiService(
        forward=runtime.forward_writer,
        registry=runtime.registry,
        audit=audit,
        max_devices=config.edge.max_devices,
    )
    admin_kb = AdminKbService(
        knowledge=runtime.knowledge_writer,
        forward=runtime.forward_writer,
        audit=audit,
        registry=runtime.registry,
        config=config.knowledge,
    )
    audit_query = AuditQueryService(runtime.admin_writer, audit)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await runtime.start()
        try:
            await sync_tokens(
                config,
                forward_db=runtime.forward_writer,
                knowledge_db=runtime.knowledge_writer,
            )
        except Exception:  # noqa: BLE001 - tokens 配错不应阻断启动
            logging.getLogger("coglink.center").exception("同步 tokens 失败，继续启动")
        try:
            await sync_admin(config, runtime.admin_writer)
            # 重启恢复先于扫描循环：上一进程留下的在飞任务必须先收敛成 unknown，
            # 否则第一轮 sweep 会把它们当成「刚静默」的任务重新计时。
            await watchdog.recover_after_restart()
            watchdog.start()
            yield
        finally:
            await watchdog.stop()
            await runtime.close()

    app = FastAPI(
        title="coglink-center",
        version=__version__,
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )

    # P4-07：文档从真实路由与模型生成，不手写（ADMIN-011）。
    install_openapi(app)

    @app.middleware("http")
    async def _bind_request_id(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """`08` §八「排障优先按 `request_id` 串联」：把入口 ID 绑进日志上下文。

        绑定放在最外层中间件，业务代码里任何一条日志都自动带 `request_id`——
        要求 17 个工具、48 条路由各自记得传，是不现实的。
        """
        with bind_context(request_id=request_id_of(request)):
            return await call_next(request)

    # P4-01：CSRF 统一中间件。只在写请求上、只对有效 cookie 会话生效；
    # Bearer 请求与公开登录端点豁免。挂载点只有这一处（注 3）。
    install_csrf_middleware(
        app, sessions=sessions, signer=signer, header_name=config.security.csrf_header
    )

    # P4-02/SEC-009：请求体上限。最后挂载 → 最外层，先于 CSRF 读表单之前挡住超大请求。
    install_body_limit_middleware(app, max_bytes=config.server.max_body_mb * 1024 * 1024)

    @app.middleware("http")
    async def _admin_security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """管理面统一安全头：拒绝被 iframe 套页，并禁止共享缓存保存敏感响应。

        最后注册 → 最外层；CSRF/请求体上限提前返回的拒绝响应也必须带同一组头。
        """
        response = await call_next(request)
        if _is_admin_surface(request.url.path):
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Content-Security-Policy"] = _ADMIN_CSP
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(RequestValidationError)
    async def _validation_failure(request: Request, exc: RequestValidationError) -> JSONResponse:
        """参数解析失败统一走 `{"error": {...}}` + 400（`03` §1、`09` §3.1 冻结）。

        不注册这个处理器时，FastAPI 会返回自己的 422 `{"detail": [...]}`——
        与「所有错误都是统一错误对象」直接冲突，而且**连 `X-Request-ID` 响应头都没有**
        （盲验收在真 center 上实测到，见 `archive/specs-r1-r6/.test-report-R2.md` ADMIN-014）。

        状态码取 400 而不是沿用 422：`03` §1 把「参数错误」定为 400，
        调用方按 body 的 `code` 分派（ERR-005），但状态码也不该自相矛盾。

        `request_id` 来自 `request_id_of(request)`，与中间件里绑定进日志的**同一个值**
        （同一个函数、同一份入参，因此确定性相同，ERR-002）——
        这里若改调 `new_request_id()`，日志与响应体就会是两个 ID。
        """
        return error_response(params_error(exc), request_id=request_id_of(request))

    app.include_router(
        build_router(Authenticator(runtime.forward_writer), runtime.registry, forward_hub)
    )
    app.include_router(build_enroll_router(enroll))
    app.include_router(build_client_enroll_router(client_enroll))
    # P4-01：登录 / 注销 / 当前会话 / token 管理。
    app.include_router(
        build_auth_router(
            gate=admin_gate,
            authenticator=admin_authenticator,
            sessions=sessions,
            login_service=login_service,
            tokens=token_service,
            signer=signer,
            session_hours=config.security.session_hours,
            csrf_header=config.security.csrf_header,
            trust_proxy=config.server.trust_proxy,
        )
    )
    app.include_router(build_identity_router(admin_gate, device_admin, idempotency))
    # R20：登记令牌批次 CRUD（冻结路由表里既有条目，本轮挂上）。现场换货不必登 center 主机。
    app.include_router(build_enroll_token_router(admin_gate, enroll_tokens))
    # P4-02：任务列表/详情/取消 + overview/devices/connections 与注 4 的 close。
    app.include_router(build_tasks_router(admin_gate, task_audit, admin_api, idempotency))
    app.include_router(build_admin_router(admin_gate, admin_api, idempotency))
    # P4-03：任务列表/详情页。页面只渲染，数据经进程内 ASGI 请求打上面的 Admin API。
    app.include_router(build_pages_router())
    # P4-04：`04` §7.3 KB 段的 19 条管理路由（全部来自冻结路由表）。
    app.include_router(build_admin_kb_router(admin_gate, admin_kb, idempotency))
    # P4-06：管理操作审计查询（冻结路由表里已有的 GET /api/v1/admin/audit）。
    app.include_router(build_audit_router(admin_gate, audit_query))
    # P3-04：7 条 local-client 同步路由，独立用 client_token 鉴权（不碰 admin/edge 入口）。
    app.include_router(
        build_kb_router(
            runtime.knowledge_writer,
            runtime.forward_writer,
            config.knowledge,
        )
    )
    return app
