#!/usr/bin/env python3
"""校验 `ops/packaging/skills/crip/flows/` 下的 CRIP flow 模板。

模板是给 Agent 读的**数据**：Agent 用本次数据替换 `${params.x}`，再把 `steps`
内联进 `crip_call op=flow`。本脚本只做静态校验，不联网、不执行任何步骤。

用法：

    python tools/validate_flows.py
    python tools/validate_flows.py --dir path/to/flows

退出码：0 = 全部通过；1 = 有错误。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Final

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FLOWS: Final = ROOT / "ops" / "packaging" / "skills" / "crip" / "flows"

SCHEMA: Final = "coglink.crip.flow/v1"
METHODS: Final = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
RISKS: Final = frozenset({"R0", "R1", "R2"})
PARAM_TYPES: Final = frozenset({"string", "integer", "number", "boolean", "array", "object"})
MAX_STEPS: Final = 8

_PARAM_RE: Final = re.compile(r"\$\{params\.([A-Za-z0-9_.-]+)\}")
_STEP_RE: Final = re.compile(r"\$\{step(\d+)((?:\.[A-Za-z0-9_-]+)*)\}")
_ANY_TOKEN_RE: Final = re.compile(r"\$\{[^}]*\}")
_SECRET_KEYS: Final = frozenset(
    {"password", "passwd", "token", "user_token", "authorization", "secret"}
)


def _strings(value: object, where: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if isinstance(value, str):
        out.append((where, value))
    elif isinstance(value, dict):
        for key, item in value.items():
            out.extend(_strings(item, f"{where}.{key}"))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            out.extend(_strings(item, f"{where}[{index}]"))
    return out


def _keys(value: object, where: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if isinstance(value, dict):
        for key, item in value.items():
            out.append((f"{where}.{key}", str(key)))
            out.extend(_keys(item, f"{where}.{key}"))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            out.extend(_keys(item, f"{where}[{index}]"))
    return out


def validate_flow(data: object, filename: str, *, allow_underscore: bool = False) -> list[str]:
    """返回错误列表；空列表表示通过。"""
    errors: list[str] = []
    if not isinstance(data, dict):
        return [f"{filename}: 顶层必须是 JSON 对象"]

    if data.get("schema") != SCHEMA:
        errors.append(f"{filename}: schema 必须是 {SCHEMA!r}")

    name = data.get("name")
    if not isinstance(name, str) or not name:
        errors.append(f"{filename}: name 必须是非空字符串")
    elif not allow_underscore and not name.startswith("_"):
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
            errors.append(f"{filename}: name 必须是小写 kebab-case，收到 {name!r}")
        if Path(filename).stem != name:
            errors.append(f"{filename}: 文件名必须与 name 一致（{name}.json）")

    for key in ("title", "description"):
        if not isinstance(data.get(key), str) or not data[key]:
            errors.append(f"{filename}: {key} 必须是非空字符串")

    if data.get("risk") not in RISKS:
        errors.append(f"{filename}: risk 必须是 R0/R1/R2，收到 {data.get('risk')!r}")

    preconditions = data.get("preconditions")
    if not isinstance(preconditions, list) or not all(
        isinstance(item, str) and item for item in preconditions
    ):
        errors.append(f"{filename}: preconditions 必须是字符串数组")

    verify = data.get("verify")
    if not isinstance(verify, list) or not verify or not all(
        isinstance(item, str) and item for item in verify
    ):
        errors.append(f"{filename}: verify 必须是非空字符串数组")

    rollback = data.get("rollback")
    if not isinstance(rollback, str) or not rollback:
        errors.append(f"{filename}: rollback 必须是非空字符串")

    params = data.get("params")
    if not isinstance(params, dict):
        errors.append(f"{filename}: params 必须是对象")
        params = {}
    for param_name, spec in params.items():
        if not isinstance(param_name, str) or not param_name:
            errors.append(f"{filename}: params 的键必须是非空字符串")
            continue
        if not isinstance(spec, dict):
            errors.append(f"{filename}: params.{param_name} 必须是对象")
            continue
        if spec.get("type") not in PARAM_TYPES:
            errors.append(
                f"{filename}: params.{param_name}.type 必须是 {sorted(PARAM_TYPES)} 之一"
            )
        if not isinstance(spec.get("required"), bool):
            errors.append(f"{filename}: params.{param_name}.required 必须是布尔值")
        if not isinstance(spec.get("description"), str) or not spec["description"]:
            errors.append(f"{filename}: params.{param_name}.description 必须是非空字符串")

    steps = data.get("steps")
    if not isinstance(steps, list) or not steps:
        errors.append(f"{filename}: steps 必须是非空数组")
        return errors
    if len(steps) > MAX_STEPS:
        errors.append(f"{filename}: steps 最多 {MAX_STEPS} 步，收到 {len(steps)} 步")

    for index, step in enumerate(steps):
        number = index + 1
        where = f"{filename}: 第 {number} 步"
        if not isinstance(step, dict):
            errors.append(f"{where} 必须是对象")
            continue
        if "target" in step:
            errors.append(f"{where} 不允许 target（target 是整链级参数）")
        method = step.get("method")
        if not isinstance(method, str) or method.upper() not in METHODS:
            errors.append(f"{where} method 必须是 {sorted(METHODS)} 之一")
        path = step.get("path")
        if not isinstance(path, str) or not path:
            errors.append(f"{where} path 必须是非空字符串")
        else:
            if not path.startswith("/"):
                errors.append(f"{where} path 必须以 / 开头")
            if "://" in path:
                errors.append(f"{where} path 不能是绝对 URL")
            if ".." in path:
                errors.append(f"{where} path 不能包含 ..")
        query = step.get("query", {})
        if not isinstance(query, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in query.items()
        ):
            errors.append(f"{where} query 必须是 dict[str, str]")
        body = step.get("body", {})
        if not isinstance(body, dict):
            errors.append(f"{where} body 必须是对象")

        for key_path, key in _keys(step, f"第 {number} 步"):
            if key.lower() in _SECRET_KEYS:
                errors.append(f"{where} 出现敏感键 {key_path}（密码/token 只放最外层）")

        # 运行时占位符：只允许 body，且只能引用前序步骤。
        for _token_path, text in _strings(step.get("path", ""), f"第 {number} 步.path"):
            if _STEP_RE.search(text):
                errors.append(f"{where} path 不支持 ${{stepN...}} 占位符（只支持 body）")
            if _PARAM_RE.search(text):
                for match in _PARAM_RE.finditer(text):
                    if match.group(1).split(".")[0] not in params:
                        errors.append(f"{where} 引用了未声明的参数 params.{match.group(1)}")
        for _token_path, text in _strings(query, f"第 {number} 步.query"):
            if _STEP_RE.search(text):
                errors.append(f"{where} query 不支持 ${{stepN...}} 占位符（只支持 body）")
            for match in _PARAM_RE.finditer(text):
                if match.group(1).split(".")[0] not in params:
                    errors.append(f"{where} 引用了未声明的参数 params.{match.group(1)}")

        for _token_path, text in _strings(body, f"第 {number} 步.body"):
            for match in _STEP_RE.finditer(text):
                source = int(match.group(1))
                if source < 1 or source >= number:
                    errors.append(
                        f"{where} 的 ${{step{source}...}} 只能引用前序步骤（1..{number - 1}）"
                    )
            for match in _PARAM_RE.finditer(text):
                if match.group(1).split(".")[0] not in params:
                    errors.append(f"{where} 引用了未声明的参数 params.{match.group(1)}")

        # 未知的 ${...} 语法一律拒绝（防止把未解析模板发出去）。
        for token_path, text in _strings(step, f"第 {number} 步"):
            for match in _ANY_TOKEN_RE.finditer(text):
                token = match.group(0)
                if not _PARAM_RE.fullmatch(token) and not _STEP_RE.fullmatch(token):
                    errors.append(f"{where} 出现无法识别的占位符 {token}（{token_path}）")

    return errors


def validate_directory(directory: Path) -> tuple[list[str], int]:
    errors: list[str] = []
    checked = 0
    for path in sorted(directory.glob("*.json")):
        if path.name.startswith("_"):
            continue
        checked += 1
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            errors.append(f"{path.name}: JSON 解析失败：{exc}")
            continue
        errors.extend(validate_flow(data, path.name))
    return errors, checked


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验 CRIP flow 模板")
    parser.add_argument("--dir", type=Path, default=DEFAULT_FLOWS, help="模板目录")
    args = parser.parse_args(argv)
    errors, checked = validate_directory(args.dir)
    for error in errors:
        print(f"[ERROR] {error}")
    print(f"checked={checked} errors={len(errors)}")
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
