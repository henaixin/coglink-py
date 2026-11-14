"""`GET /openapi.json`：由 FastAPI 的真实路由与模型生成（`04` §7.5、P4-07）。

**绝不手写 JSON**：`app.openapi()` 遍历已注册的 `APIRoute` 与请求/响应模型，路由删了、
参数改了，文档随之变化。手工维护一份副本必然在下一轮漂移，ADMIN-011 要的正是
「路由与实现一致」。

`/openapi.json` 是 `04` §五 表里已有的条目；它不进 `protocol.routes`（与 `/admin*`
页面同一口径：框架生成的端点不计入新增 API 路由），因此本模块只放路径常量。
"""

from __future__ import annotations

from typing import cast

from fastapi import FastAPI
from fastapi.responses import JSONResponse

__all__ = ["OPENAPI_PATH", "install_openapi"]

OPENAPI_PATH = "/openapi.json"


def install_openapi(app: FastAPI) -> None:
    """注册只读文档端点；`include_in_schema=False` 避免文档自我引用。"""

    async def openapi_document() -> JSONResponse:
        # `app.openapi()` 有缓存：第一次生成后复用同一份，路由在运行期不会变。
        # 显式检查主版本：规格要求 3.1，FastAPI 若退回 3.0 说明依赖被降级。
        schema = cast(dict[str, object], app.openapi())
        version = str(schema.get("openapi", ""))
        if not version.startswith("3.1"):
            raise RuntimeError(f"OpenAPI 版本必须是 3.1，实际是 {version!r}")
        return JSONResponse(schema)

    app.add_api_route(
        OPENAPI_PATH,
        openapi_document,
        methods=["GET"],
        include_in_schema=False,
        name="openapi-document",
    )
