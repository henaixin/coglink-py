"""管理技能文档里的路径必须对应真实注册的 Admin HTTP handler。"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

from coglink.center.app import create_app
from coglink.common.config import CenterConfig
from coglink.protocol.routes import HTTP_ROUTES

ROOT = Path(__file__).resolve().parents[2]
DOCS = (
    ROOT / "ops" / "packaging" / "admin-skill" / "SKILL.md",
    ROOT / "ops" / "packaging" / "admin-skill" / "reference" / "api.md",
)

_TABLE_ROW = re.compile(r"^\|\s*([A-Z]+(?:/[A-Z]+)*)\s*\|\s*`([^`]+)`\s*\|", re.MULTILINE)
_CALL = re.compile(r'call\(\s*"(GET|POST|PUT|DELETE)"\s*,\s*"([^"]+)"')
_BACKTICK_PATH = re.compile(r"`(/admin/[^`\s]*)`")


def _normalize_path(path: str) -> str:
    value = path.split("?", 1)[0].strip()
    if value.startswith("/api/v1/admin"):
        pass
    elif value.startswith("/admin"):
        value = f"/api/v1{value}"
    else:
        raise AssertionError(f"不是管理面路径：{path}")
    value = re.sub(r"\{[^}]+\}", "{}", value)
    value = re.sub(r"<[^>]+>", "{}", value)
    return value.rstrip("/") or value


def _documented_routes() -> set[tuple[str, str]]:
    routes: set[tuple[str, str]] = set()
    for path in DOCS:
        text = path.read_text(encoding="utf-8")
        for match in _TABLE_ROW.finditer(text):
            methods, raw_path = match.groups()
            for method in methods.split("/"):
                routes.add((method, _normalize_path(raw_path)))
        for method, raw_path in _CALL.findall(text):
            routes.add((method, _normalize_path(raw_path)))
    return routes


def _documented_paths() -> set[str]:
    paths: set[str] = set()
    for path in DOCS:
        for raw_path in _BACKTICK_PATH.findall(path.read_text(encoding="utf-8")):
            paths.add(_normalize_path(raw_path.rstrip(".,;:")))
    for _, raw_path in _documented_routes():
        paths.add(raw_path)
    return paths


def _flatten(routes: Iterable[object]) -> Iterable[object]:
    for route in routes:
        original = getattr(route, "original_router", None)
        if original is None:
            yield route
        else:
            yield from _flatten(getattr(original, "routes", ()))


def _mounted_routes(config: CenterConfig) -> set[tuple[str, str]]:
    app = create_app(config)
    mounted: set[tuple[str, str]] = set()
    for route in _flatten(app.routes):
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        if not isinstance(path, str) or not methods:
            continue
        normalized = re.sub(r"\{[^}]+\}", "{}", path)
        for method in methods:
            if method not in {"GET", "POST", "PUT", "DELETE"}:
                continue
            mounted.add((method, normalized))
    return mounted


def test_documented_admin_paths_have_registered_handlers(
    center_config_model: CenterConfig,
) -> None:
    documented = _documented_routes()
    frozen = {
        (route.method.value, _normalize_path(route.path))
        for route in HTTP_ROUTES
        if route.path.startswith("/api/v1/admin")
    }
    mounted = _mounted_routes(center_config_model)

    missing_frozen = sorted(documented - frozen)
    missing_handlers = sorted(documented - mounted)
    assert missing_frozen == [], f"文档路径不在冻结路由表：{missing_frozen}"
    assert missing_handlers == [], f"文档路径没有已挂载 handler：{missing_handlers}"

    frozen_paths = {path for _, path in frozen}
    mounted_paths = {path for _, path in mounted}
    missing_paths = sorted(_documented_paths() - frozen_paths)
    assert missing_paths == [], f"文档里出现未冻结路径：{missing_paths}"
    assert not (_documented_paths() - mounted_paths), "文档路径缺少任何 HTTP handler"


def test_admin_docs_use_cursor_not_offset() -> None:
    content = "\n".join(path.read_text(encoding="utf-8") for path in DOCS)
    assert "offset=" not in content
