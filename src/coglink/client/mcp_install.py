"""Client 安装器的 MCP 条目合并（`12` §3.4 / §3.5 / §7 / §10.3）。

安装器只做两件事：生成条目、把它合并到**已经存在**的客户端配置文件里。因此这里的
每条规则都对应一条验收判据：

- `MCPI-001` 只动 `mcpServers.coglink`，其它条目的原文本一个字节都不碰；
- `MCPI-002` 目标不是合法 JSON/TOML 时拒绝写入，原文件保持不变；
- `MCPI-003` 回执里的 `targets` 只报「实际写入的位置」；
- `MCPI-004` 探测不到客户端时只写 `<prefix>/share/coglink/mcp/`，绝不新建用户目录；
- `MCPI-005` TRAE Work 或未知客户端只出片段 + 三步操作说明，`kind=snippet`；
- `MCPI-006` `command` 不得含空格——路径含空格时改用一个无空格软链接；
- `MCPI-007` `next_actions` 必须带「去 Settings > MCP 打开开关」。

字节保留的做法不是「读 JSON 再整体 `json.dumps`」，而是先用标准库校验合法性，再用
一个只识别对象成员位置的小扫描器做**文本替换**。这样缩进、键顺序、其它条目的写法
都原样留下；替换完再解析一次自检（`12` §7.4 规则 7）。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal, cast

SERVER_NAME: Final = "coglink"
DEFAULT_CONFIG: Final = "~/.config/coglink/client.yaml"

TargetKind = Literal["written", "snippet", "skipped"]
Profile = Literal["default", "pi", "trae"]
Format = Literal["json", "toml"]


class McpConfigError(Exception):
    """目标配置不可合并（坏 JSON / 结构不符）。调用方据此拒绝写入。"""

    def __init__(self, message: str, *, path: Path | None = None) -> None:
        self.path = path
        self.message = message
        super().__init__(f"{path}: {message}" if path else message)


@dataclass(frozen=True, slots=True)
class ClientSpec:
    """一个可识别的客户端：配置文件位置 + 条目需要额外写哪些字段。"""

    name: str
    format: Format
    parts: tuple[str, ...]
    profile: Profile = "default"

    def path(self, home: Path) -> Path:
        return home.joinpath(*self.parts)


#: `12` §7.1 的顺序；TRAE Work 不参与「探测已有文件」以外的处理。
CLIENTS: Final[tuple[ClientSpec, ...]] = (
    ClientSpec("workbuddy", "json", (".workbuddy", "mcp.json")),
    ClientSpec("claude-code", "json", (".claude.json",)),
    ClientSpec("claude-desktop", "json", (".config", "Claude", "claude_desktop_config.json")),
    ClientSpec("cursor", "json", (".cursor", "mcp.json")),
    ClientSpec("codex", "toml", (".codex", "config.toml")),
    ClientSpec("pi", "json", (".pi", "agent", "mcp.json"), "pi"),
)
TRAE: Final = ClientSpec("trae-work", "json", (".trae", "mcp.json"), "trae")


@dataclass(frozen=True, slots=True)
class Target:
    client: str
    kind: TargetKind
    path: str
    command: str | None = None
    manual_path: str | None = None
    reason: str | None = None

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "client": self.client,
            "kind": self.kind,
            "path": self.path,
        }
        if self.command is not None:
            payload["command"] = self.command
        if self.manual_path is not None:
            payload["manual_path"] = self.manual_path
        if self.reason is not None:
            payload["reason"] = self.reason
        return payload


@dataclass(frozen=True, slots=True)
class InstallResult:
    status: Literal["configured", "snippet_only", "skipped", "failed"]
    targets: tuple[Target, ...]
    next_actions: tuple[str, ...]
    warnings: tuple[str, ...]

    def as_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "targets": [item.as_dict() for item in self.targets],
            "next_actions": list(self.next_actions),
            "warnings": list(self.warnings),
        }


# --------------------------------------------------------------- JSON 扫描器


def _skip_space(text: str, index: int) -> int:
    while index < len(text) and text[index] in " \t\r\n":
        index += 1
    return index


def _scan_string(text: str, index: int) -> int:
    if index >= len(text) or text[index] != '"':
        raise McpConfigError("JSON 字符串起始位置不对")
    index += 1
    while index < len(text):
        character = text[index]
        if character == "\\":
            index += 2
            continue
        if character == '"':
            return index + 1
        index += 1
    raise McpConfigError("JSON 字符串没有闭合")


def _scan_value(text: str, index: int) -> int:
    if index >= len(text):
        raise McpConfigError("JSON 值缺失")
    character = text[index]
    if character == '"':
        return _scan_string(text, index)
    if character == "{":
        _, close = _scan_object(text, index)
        return close + 1
    if character == "[":
        return _scan_array(text, index)
    while index < len(text) and text[index] not in ",]} \t\r\n":
        index += 1
    return index


def _scan_array(text: str, index: int) -> int:
    index = _skip_space(text, index + 1)
    while index < len(text):
        if text[index] == "]":
            return index + 1
        index = _skip_space(text, _scan_value(text, index))
        if index < len(text) and text[index] == ",":
            index = _skip_space(text, index + 1)
            continue
        if index < len(text) and text[index] == "]":
            return index + 1
        raise McpConfigError("JSON 数组格式不对")
    raise McpConfigError("JSON 数组没有闭合")


def _scan_object(text: str, index: int) -> tuple[dict[str, tuple[int, int]], int]:
    """返回成员名 → (值起点, 值终点)，以及对象右花括号的位置。"""
    members: dict[str, tuple[int, int]] = {}
    index = _skip_space(text, index + 1)
    while index < len(text):
        if text[index] == "}":
            return members, index
        if text[index] != '"':
            raise McpConfigError("JSON 对象的键必须是字符串")
        key_end = _scan_string(text, index)
        key = cast(object, json.loads(text[index:key_end]))
        if not isinstance(key, str):
            raise McpConfigError("JSON 对象的键必须是字符串")
        index = _skip_space(text, key_end)
        if index >= len(text) or text[index] != ":":
            raise McpConfigError("JSON 对象缺少冒号")
        value_start = _skip_space(text, index + 1)
        value_end = _scan_value(text, value_start)
        members[key] = (value_start, value_end)
        index = _skip_space(text, value_end)
        if index < len(text) and text[index] == ",":
            index = _skip_space(text, index + 1)
            continue
        if index < len(text) and text[index] == "}":
            return members, index
        raise McpConfigError("JSON 对象格式不对")
    raise McpConfigError("JSON 对象没有闭合")


def _line_indent(text: str, position: int) -> str:
    line_start = text.rfind("\n", 0, position) + 1
    prefix = text[line_start:position]
    return prefix if prefix.strip() == "" else ""


def _render(value: object, indent: str) -> str:
    rendered = json.dumps(value, ensure_ascii=False, indent=2)
    return rendered.replace("\n", "\n" + indent)


def _parse_object(text: str, *, path: Path | None = None) -> dict[str, object]:
    try:
        parsed = cast(object, json.loads(text))
    except json.JSONDecodeError as exc:
        raise McpConfigError(f"不是合法 JSON：{exc.msg}（第 {exc.lineno} 行）", path=path) from exc
    if not isinstance(parsed, dict):
        raise McpConfigError("顶层必须是 JSON 对象", path=path)
    return {str(key): value for key, value in parsed.items()}


def merge_json(text: str, entry: dict[str, object], *, path: Path | None = None) -> str:
    """把 `entry` 合并到 `mcpServers.coglink`，只替换这一段文本。"""
    parsed = _parse_object(text, path=path)
    body_start = _skip_space(text, 0)
    members, close = _scan_object(text, body_start)

    if "mcpServers" not in members:
        top_indent = _line_indent(text, members[next(iter(members))][0]) if members else "  "
        top_indent = top_indent or "  "
        child_indent = top_indent + "  "
        block = (
            f'\n{top_indent}"mcpServers": {{\n'
            f'{child_indent}"{SERVER_NAME}": {_render(entry, child_indent)}'
            f"\n{top_indent}}}"
        )
        if members:
            insert_at = next(reversed(members.values()))[1]
            merged = text[:insert_at] + "," + block + text[insert_at:]
        else:
            merged = text[:close] + block + text[close:]
    else:
        server_start, _server_end = members["mcpServers"]
        existing = parsed["mcpServers"]
        if not isinstance(existing, dict):
            raise McpConfigError("mcpServers 必须是对象", path=path)
        server_open = _skip_space(text, server_start)
        server_members, server_close = _scan_object(text, server_open)
        key_indent = _line_indent(text, server_open) or "  "
        key_indent += "  "
        rendered = _render(entry, key_indent)
        if SERVER_NAME in server_members:
            value_start, value_end = server_members[SERVER_NAME]
            merged = text[:value_start] + rendered + text[value_end:]
        elif server_members:
            insert_at = next(reversed(server_members.values()))[1]
            insertion = f',\n{key_indent}"{SERVER_NAME}": {rendered}'
            merged = text[:insert_at] + insertion + text[insert_at:]
        else:
            close_indent = key_indent[:-2]
            insertion = f'\n{key_indent}"{SERVER_NAME}": {rendered}\n{close_indent}'
            merged = text[:server_close] + insertion + text[server_close:]

    checked = _parse_object(merged, path=path)
    servers = checked.get("mcpServers")
    if not isinstance(servers, dict) or servers.get(SERVER_NAME) != entry:
        raise McpConfigError("合并后的自检失败：coglink 条目与预期不一致", path=path)
    for key, value in parsed.items():
        if key == "mcpServers":
            continue
        if checked.get(key) != value:
            raise McpConfigError(f"合并后的自检失败：顶层键 {key} 被改动", path=path)
    return merged


# --------------------------------------------------------------- TOML 合并

_TOML_HEADERS: Final = frozenset(
    {f"[mcp_servers.{SERVER_NAME}]", f"[mcp_servers.{SERVER_NAME}.env]"}
)


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _merge_toml_text(text: str, entry: dict[str, object], *, path: Path | None = None) -> str:
    try:
        parsed = cast(object, tomllib.loads(text))
    except tomllib.TOMLDecodeError as exc:
        raise McpConfigError(f"不是合法 TOML：{exc}", path=path) from exc
    if not isinstance(parsed, dict):
        raise McpConfigError("顶层必须是 TOML 表", path=path)

    command = entry.get("command")
    args = entry.get("args")
    env = entry.get("env")
    if not isinstance(command, str) or not isinstance(args, list) or not isinstance(env, dict):
        raise McpConfigError("coglink 条目缺少 command / args / env", path=path)
    arg_text = ", ".join(_toml_string(str(item)) for item in args)
    env_lines = [
        f"{str(key)} = {_toml_string(str(value))}"
        for key, value in sorted(env.items())
        if isinstance(key, str)
    ]
    block = (
        f"[mcp_servers.{SERVER_NAME}]\n"
        f"command = {_toml_string(command)}\n"
        f"args = [{arg_text}]\n\n"
        f"[mcp_servers.{SERVER_NAME}.env]\n" + "\n".join(env_lines) + "\n"
    )

    kept: list[str] = []
    skipping = False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            skipping = stripped in _TOML_HEADERS
        if not skipping:
            kept.append(line)
    prefix = "".join(kept).rstrip("\n")
    merged = (prefix + "\n\n" if prefix else "") + block

    try:
        checked = cast(object, tomllib.loads(merged))
    except tomllib.TOMLDecodeError as exc:  # pragma: no cover - 上面的自检足够
        raise McpConfigError(f"合并后的 TOML 无法解析：{exc}", path=path) from exc
    if not isinstance(checked, dict):
        raise McpConfigError("合并后的 TOML 顶层不是表", path=path)
    servers = checked.get("mcp_servers")
    if not isinstance(servers, dict):
        raise McpConfigError("合并后的自检失败：缺少 mcp_servers", path=path)
    actual = servers.get(SERVER_NAME)
    if not isinstance(actual, dict):
        raise McpConfigError("合并后的自检失败：缺少 coglink", path=path)
    for key, value in parsed.items():
        if key == "mcp_servers":
            continue
        if checked.get(key) != value:
            raise McpConfigError(f"合并后的自检失败：顶层键 {key} 被改动", path=path)
    return merged


# --------------------------------------------------------------- 写入与条目


def build_entry(
    *,
    command: str,
    config: Path,
    profile: Profile,
) -> dict[str, object]:
    env: dict[str, object] = {"COGLINK_CONFIG": str(config)}
    entry: dict[str, object] = {"command": command, "args": ["mcp"], "env": env}
    if profile == "pi":
        # `12` §3.5：Pi 的 `timeout` 是秒，`exposure=direct` 让 17 个工具进上下文。
        entry["timeout"] = 3600
        entry["exposure"] = "direct"
    elif profile == "trae":
        # TRAE 只有 env 里的毫秒键；写错键名不会报错、只会退回默认值。
        env["START_MCP_TIMEOUT_MS"] = "60000"
        env["RUN_MCP_TIMEOUT_MS"] = "3600000"
    return entry


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        temporary.chmod(0o600)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_merged(path: Path, text: str) -> Literal["written", "unchanged"]:
    """有变化才写；写前备份（规则 2），写完权限 0600（规则 5）。"""
    original = path.read_text(encoding="utf-8")
    if original == text:
        path.chmod(0o600)
        return "unchanged"
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.bak.{stamp}")
    shutil.copy2(path, backup)
    _atomic_write(path, text)
    return "written"


def _no_space_command(binary: Path, *, uid: int | None = None) -> tuple[Path, str | None]:
    """返回可写进 `command` 的路径；原路径含空格时建无空格软链接（`MCPI-006`）。"""
    if " " not in str(binary):
        return binary, None
    user = os.getuid() if uid is None else uid
    tag = hashlib.sha1(str(binary).encode("utf-8")).hexdigest()[:10]
    candidates = [
        Path("/opt/coglink/bin"),
        Path(tempfile.gettempdir()) / f"coglink-{user}-{tag}" / "bin",
    ]
    last_error = ""
    for directory in candidates:
        link = directory / binary.name
        try:
            directory.mkdir(parents=True, exist_ok=True)
            if link.is_symlink() or link.exists():
                link.unlink()
            link.symlink_to(binary)
        except OSError as exc:
            last_error = str(exc)
            continue
        note = (
            f"安装路径含空格，已在 {link} 建立无空格软链接并写入 command"
            f"（{binary}）；TRAE 遇到空格会静默失效，不能靠引号绕过。"
        )
        return link, note
    raise McpConfigError(f"无法为含空格的安装路径建立无空格软链接：{last_error}")


def _snippet_payload(entry: dict[str, object]) -> dict[str, object]:
    return {"mcpServers": {SERVER_NAME: entry}}


def write_snippets(
    *,
    prefix: Path,
    binary: Path,
    config: Path,
    home: Path,
) -> tuple[Path, dict[str, dict[str, object]], str | None]:
    """把片段写到 `<prefix>/share/coglink/mcp/`，返回目录、各 profile 的条目与链接说明。"""
    command, note = _no_space_command(binary)
    share = prefix / "share" / "coglink" / "mcp"
    share.mkdir(parents=True, exist_ok=True)
    entries = {
        profile: build_entry(command=str(command), config=config, profile=profile)
        for profile in ("default", "pi", "trae")
    }
    files = {
        "coglink.mcp.json": _snippet_payload(entries["default"]),
        "pi.snippet.json": _snippet_payload(entries["pi"]),
        "trae-work.snippet.json": _snippet_payload(entries["trae"]),
    }
    for name, payload in files.items():
        (share / name).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    toml_entry = entries["default"]
    env = cast(dict[str, object], toml_entry["env"])
    toml_text = (
        f"[mcp_servers.{SERVER_NAME}]\n"
        f"command = {_toml_string(str(toml_entry['command']))}\n"
        'args = ["mcp"]\n\n'
        f"[mcp_servers.{SERVER_NAME}.env]\n"
        f"COGLINK_CONFIG = {_toml_string(str(env['COGLINK_CONFIG']))}\n"
    )
    (share / "coglink.mcp.toml").write_text(toml_text, encoding="utf-8")
    table = {
        "schema": "coglink.mcp-targets/v1",
        "clients": [
            {
                "client": spec.name,
                "user": str(spec.path(home)),
                "format": spec.format,
            }
            for spec in (*CLIENTS, TRAE)
        ],
        "manual": str(share),
    }
    (share / "targets.json").write_text(
        json.dumps(table, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return share, entries, note


# --------------------------------------------------------------- 分派


def _merge_target(
    *, spec: ClientSpec, path: Path, entry: dict[str, object]
) -> Literal["written", "unchanged"]:
    if spec.format == "toml":
        original = path.read_text(encoding="utf-8")
        return write_merged(path, _merge_toml_text(original, entry, path=path))
    original = path.read_text(encoding="utf-8")
    return write_merged(path, merge_json(original, entry, path=path))


def _manual_steps(share: Path, target: str) -> tuple[str, ...]:
    return (
        "步骤 1：打开客户端 Settings > MCP > Add > Create Manually（或等价的添加面板）。",
        f"步骤 2：把 {share / 'coglink.mcp.json'} 的内容粘贴进去。",
        "步骤 3：Confirm 保存，并重启客户端。",
    )


def _settings_action() -> str:
    return "去 Settings > MCP 打开开关（TRAE Work 项目级还需打开 Enable Project MCP）。"


def install_mcp(
    *,
    home: Path,
    prefix: Path,
    binary: Path,
    config: Path,
    explicit_target: str | None = None,
    explicit_config: str | None = None,
    env_config: str | None = None,
    unknown_dirs: tuple[Path, ...] = (),
) -> InstallResult:
    """按 `12` §7.3 的顺序探测并写入；返回可直接落进回执的结果。"""
    share, entries, link_note = write_snippets(
        prefix=prefix, binary=binary, config=config, home=home
    )
    targets: list[Target] = []
    warnings: list[str] = [link_note] if link_note else []
    actions: list[str] = [_settings_action()]
    if link_note:
        actions.append(link_note)
    failed = False

    def merge_one(spec: ClientSpec, path: Path) -> None:
        nonlocal failed
        entry = entries[spec.profile]
        try:
            state = _merge_target(spec=spec, path=path, entry=entry)
        except (McpConfigError, OSError) as exc:
            failed = True
            targets.append(
                Target(
                    client=spec.name,
                    kind="skipped",
                    path=str(path),
                    reason=str(exc),
                    manual_path=str(share / "coglink.mcp.json"),
                )
            )
            warnings.append(f"{spec.name}: 拒绝写入 {path}（{exc}）")
            actions.append(f"{spec.name}: 修复 {path} 后重跑安装器；本次原文件未改动。")
            return
        command = str(entry["command"])
        targets.append(
            Target(
                client=spec.name,
                kind="written",
                path=str(path),
                command=command,
                reason=None if state == "written" else "内容已是最新",
            )
        )

    if explicit_target:
        known = next((spec for spec in (*CLIENTS, TRAE) if spec.name == explicit_target), None)
        if known is not None:
            path = known.path(home)
            if path.is_file():
                merge_one(known, path)
            elif known.profile == "trae":
                targets.append(
                    Target(
                        client=known.name,
                        kind="snippet",
                        path=str(share / "trae-work.snippet.json"),
                        manual_path=str(path),
                    )
                )
                actions.extend(_manual_steps(share, known.name))
            else:
                targets.append(
                    Target(
                        client=known.name,
                        kind="skipped",
                        path=str(path),
                        reason="配置文件不存在；不新建客户端配置目录",
                        manual_path=str(share / "coglink.mcp.json"),
                    )
                )
        else:
            path = Path(explicit_target).expanduser()
            resolved = path / "mcp.json" if path.is_dir() else path
            targets.append(
                Target(
                    client="unknown",
                    kind="snippet",
                    path=str(share / "coglink.mcp.json"),
                    manual_path=str(resolved),
                )
            )
            actions.extend(_manual_steps(share, "unknown"))
    elif explicit_config or env_config:
        raw = explicit_config or env_config or ""
        path = Path(raw).expanduser()
        suffix = path.suffix.lower()
        spec = ClientSpec(
            "custom",
            "toml" if suffix == ".toml" else "json",
            (),
        )
        if path.is_file():
            merge_one(spec, path)
        else:
            targets.append(
                Target(
                    client="custom",
                    kind="skipped",
                    path=str(path),
                    reason="显式指定的配置文件不存在；不新建目录",
                    manual_path=str(share / "coglink.mcp.json"),
                )
            )
    else:
        for spec in CLIENTS:
            path = spec.path(home)
            if path.is_file():
                merge_one(spec, path)
        trae_path = TRAE.path(home)
        if trae_path.is_file():
            merge_one(TRAE, trae_path)
        else:
            targets.append(
                Target(
                    client=TRAE.name,
                    kind="snippet",
                    path=str(share / "trae-work.snippet.json"),
                    manual_path=str(trae_path),
                )
            )
            actions.extend(_manual_steps(share, TRAE.name))

    for directory in unknown_dirs:
        targets.append(
            Target(
                client="unknown",
                kind="snippet",
                path=str(share / "coglink.mcp.json"),
                manual_path=str(directory / "mcp.json"),
            )
        )
        actions.extend(_manual_steps(share, "unknown"))

    if not any(item.kind != "snippet" for item in targets) and not targets:
        targets.append(
            Target(
                client="generic",
                kind="snippet",
                path=str(share / "coglink.mcp.json"),
                manual_path=str(share / "coglink.mcp.json"),
            )
        )
        actions.extend(_manual_steps(share, "generic"))
    elif all(item.kind == "snippet" for item in targets):
        actions.append(f"手动合并路径：{share / 'coglink.mcp.json'}")

    if failed:
        status: Literal["configured", "snippet_only", "skipped", "failed"] = "failed"
    elif any(item.kind == "written" for item in targets):
        status = "configured"
    elif any(item.kind == "snippet" for item in targets):
        status = "snippet_only"
    else:
        status = "skipped"
    return InstallResult(
        status=status,
        targets=tuple(targets),
        next_actions=tuple(dict.fromkeys(actions)),
        warnings=tuple(warnings),
    )


def emit_result(result: InstallResult, result_dir: Path) -> None:
    """给 `install.sh` 三个可直接拼接的 JSON 片段。"""
    result_dir.mkdir(parents=True, exist_ok=True)
    (result_dir / "mcp.json").write_text(
        json.dumps(result.as_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (result_dir / "targets.json").write_text(
        json.dumps([item.as_dict() for item in result.targets], ensure_ascii=False, indent=2)
        + "\n",
        encoding="utf-8",
    )
    (result_dir / "next_actions.json").write_text(
        json.dumps(list(result.next_actions), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def find_unknown_client_dirs(home: Path) -> tuple[Path, ...]:
    """HOME 下形似客户端、但不在 `12` §7.1 表里的目录（只用于给手动路径）。"""
    known = {spec.parts[0] for spec in (*CLIENTS, TRAE)}
    found: list[Path] = []
    try:
        children = sorted(home.iterdir())
    except OSError:
        return ()
    for child in children:
        if not child.is_dir() or not child.name.startswith("."):
            continue
        if child.name in known:
            continue
        if (child / "mcp.json").is_file() or (child / "mcp.jsonc").is_file():
            found.append(child)
    return tuple(found)


def mode_of(path: Path) -> int:
    """测试与回执用：文件权限（不跟随软链接之外的处理）。"""
    return stat.S_IMODE(path.stat().st_mode)
