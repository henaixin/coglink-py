"""CLEAN-001~005：无旧版兼容残留（`10` §十三）。

判定方式为静态扫描，扫描根只含**实现面**：`src/`、`migrations/`、`ops/`、`pyproject.toml`。
`docs/` 与 `specs/` 是规格原文，其中叙述这些字样属于规格自身的说明，不构成实现残留，故不进扫描根。

断言本身不写出被检查字面量（用字符串拼接构造），避免测试文件自命中。
"""

from __future__ import annotations

import ast
import re
import tomllib
from collections.abc import Iterator
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

_IMPLEMENTATION_ROOTS = ("src", "migrations", "ops")
_TEXT_SUFFIXES = frozenset({".py", ".sql", ".toml", ".yaml", ".yml", ".txt", ".sh", ".ps1"})

_FORMER_NAME = "leg" + "acy"
_FORMER_COMPAT = "v1_" + "compat"
_FORMER_PRODUCT = "lanjump" + "box"
_FORMER_SYNC = "vault" + "relay"

_TRIPLE_VERSION = re.compile(r"[vV]\d+\.\d+\.\d+")
_SEMVER_TOKEN = re.compile(r"(major[._]minor[._]patch|semver)", re.IGNORECASE)
_DENIED_BINARIES = frozenset({"node", "npm", "npx", "yarn", "pnpm", "go"})
_SHELL_FUNCS = frozenset(
    {"system", "popen", "run", "call", "check_call", "check_output", "Popen", "execv", "execvp"}
)


def _scan_roots() -> list[Path]:
    roots = [REPO_ROOT / name for name in _IMPLEMENTATION_ROOTS]
    missing = sorted(str(p.relative_to(REPO_ROOT)) for p in roots if not p.is_dir())
    assert not missing, f"扫描根缺失，P0-01 交付物不完整：{missing}"
    return roots


def _text_files() -> Iterator[Path]:
    for root in _scan_roots():
        for path in sorted(root.rglob("*")):
            if path.is_file() and path.suffix in _TEXT_SUFFIXES:
                yield path
    pyproject = REPO_ROOT / "pyproject.toml"
    assert pyproject.is_file(), "pyproject.toml 缺失"
    yield pyproject


def _py_files(root: Path) -> Iterator[Path]:
    assert root.is_dir(), f"目录缺失，扫描会静默通过而非判定通过：{_rel(root)}"
    yield from sorted(root.rglob("*.py"))


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _rel(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def _hits(token: str) -> list[str]:
    needle = token.lower()
    return [_rel(path) for path in _text_files() if needle in _read(path).lower()]


def _declared_dependencies() -> list[str]:
    data = tomllib.loads(_read(REPO_ROOT / "pyproject.toml"))
    declared = list(data["project"]["dependencies"])
    for group in data.get("dependency-groups", {}).values():
        declared.extend(item for item in group if isinstance(item, str))
    return declared


def _module_imports(source: str) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.add(node.module.split(".")[0])
    return modules


def _command_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        parts = node.value.split()
        if not parts:
            return None
        return parts[0].rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
    if isinstance(node, ast.List | ast.Tuple) and node.elts:
        first = node.elts[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
    return None


def test_clean_001() -> None:
    """CLEAN-001：实现面内无旧版残留名称。

    旧工具 MCP 路由由 CLEAN-002（center 无 `/mcp`）与 P0-02 的工具名枚举（恰好 17 个、
    不含已删除的三个名字）共同判定，这里只判两个残留名称本身。
    """
    offenders: list[str] = []
    for token in (_FORMER_NAME, _FORMER_COMPAT):
        offenders.extend(f"{where} 出现 {token!r}" for where in _hits(token))
    assert offenders == [], f"实现面存在旧版残留：{offenders}"


def test_clean_002() -> None:
    """CLEAN-002：center 无 `/mcp` 路由，依赖中无 center 端 MCP server。"""
    center = REPO_ROOT / "src" / "coglink" / "center"
    assert center.is_dir(), "src/coglink/center 缺失"

    offenders: list[str] = []
    for path in _py_files(center):
        source = _read(path)
        if '"/mcp"' in source or "'/mcp'" in source:
            offenders.append(f"{_rel(path)}: 注册了 /mcp 路由")
        if "mcp" in _module_imports(source):
            offenders.append(f"{_rel(path)}: center 导入了 MCP 包")
    assert offenders == [], f"center 侧出现 MCP 能力：{offenders}"

    server_like = [
        dep
        for dep in _declared_dependencies()
        if "mcp" in dep.lower() and ("server" in dep.lower() or dep.lower().startswith("fastmcp"))
    ]
    assert server_like == [], f"依赖中存在 center 端 MCP server：{server_like}"


def test_clean_003() -> None:
    """CLEAN-003：无旧 `state.json`、无旧三段版本号解析、无旧状态码映射。"""
    offenders: list[str] = []
    former_code_map = _FORMER_NAME.upper() + "_"

    for path in _py_files(REPO_ROOT / "src"):
        source = _read(path)
        where = _rel(path)
        if "state.json" in source:
            offenders.append(f"{where}: 出现旧 state.json")
        triple = _TRIPLE_VERSION.search(source)
        if triple is not None:
            offenders.append(f"{where}: 出现三段式版本号 {triple.group(0)}")
        if _SEMVER_TOKEN.search(source) is not None:
            offenders.append(f"{where}: 出现三段版本解析（知识库版本只允许 V<major>.<minor>）")
        for node in ast.parse(source).body:
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if not isinstance(target, ast.Name):
                    continue
                if target.id.endswith("_CODE_MAP") or target.id.startswith(
                    ("OLD_", former_code_map)
                ):
                    offenders.append(f"{where}: 模块级常量 {target.id} 疑似旧状态码映射")
    assert offenders == [], f"存在旧版解析残留：{offenders}"


def test_clean_004() -> None:
    """CLEAN-004：无 Node/Go 运行时依赖，无旧二进制调用。"""
    denied_deps = [
        dep
        for dep in _declared_dependencies()
        if re.match(r"(node|nodejs|node-bin|go|golang|npm)", dep.lower())
    ]
    assert denied_deps == [], f"依赖中出现 Node/Go 运行时：{denied_deps}"

    offenders: list[str] = []
    for path in _py_files(REPO_ROOT / "src"):
        for node in ast.walk(ast.parse(_read(path))):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name not in _SHELL_FUNCS:
                continue
            target = _command_name(node.args[0])
            if target in _DENIED_BINARIES:
                offenders.append(f"{_rel(path)}: 以 {target} 作为外部命令")
    assert offenders == [], f"存在旧二进制调用：{offenders}"


def test_clean_005() -> None:
    """CLEAN-005：安装后只需新配置文件，不读取旧配置目录。"""
    former_dirs = (_FORMER_PRODUCT, _FORMER_SYNC, "." + _FORMER_PRODUCT, "." + _FORMER_SYNC)
    offenders: list[str] = []
    for path in _text_files():
        source = _read(path).lower()
        offenders.extend(
            f"{_rel(path)}: 引用旧目录 {token}" for token in former_dirs if token in source
        )
    assert offenders == [], f"存在旧配置目录引用：{offenders}"
