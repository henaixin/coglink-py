#!/usr/bin/env python3
"""P5-PKG-08：对 `dist/` 里已构建的交付包做一次「真解压、真安装、真注册」验证。

脚本按包（edge / client / admin）依次执行：

1. 解压 zip 到临时目录，并按 `manifest.json` 核对文件清单；
2. `install.sh --check`（必须 `ready=true`）；
3. `install.sh --no-service` 装到临时 `HOME`；
4. 已安装二进制 `--version` 必须是 `1.0.0`（admin 无二进制，明确跳过）；
5. `install.sh --verify` 通过；篡改一个文件后必须失败并点名该文件；随后还原；
6. 连续安装两次，安装树文件数不变；
7. edge：本地起一个真 center、签发 enroll token，装好的 `coglink-edge enroll`
   成功，`status --json` 不含 `device_secret`；
8. client：`coglink-client mcp` 在 center 不可达时仍能列出 17 个工具，且
   `kb_search` 有返回、`sync_status` 返回 `center_unreachable`；
9. admin：包内与安装树都没有任何 `mcp` 文件，也没有 `mcpServers` 文本。

输出：
- 人可读摘要到 stdout；
- 机器可读 JSON 报告到 `--json`（默认 `dist/verify-report.json`）；
- 任一检查失败，进程退出码为 1。

用法（在仓库根、使用带依赖的虚拟环境）：

    .venv/bin/python tools/verify_packages.py
    .venv/bin/python tools/verify_packages.py --only edge --only client
    .venv/bin/python tools/verify_packages.py --center http://127.0.0.1:8080 \\
        --center-config /etc/coglink/config.yaml

注意：`--center` 必须是**同一个数据库**的 center，否则签发的 token 不会被它认可；
不传时脚本会在临时目录里自己起一个 center。
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import yaml

ROOT: Final = Path(__file__).resolve().parents[1]
DEFAULT_DIST: Final = ROOT / "dist"
PACKAGE_KINDS: Final[tuple[str, ...]] = ("edge", "client", "admin")
EXPECTED_VERSION: Final = "1.0.0"
EXPECTED_MCP_TOOLS: Final = 17
MCP_PROTOCOL_VERSION: Final = "2025-06-18"
CENTER_START_TIMEOUT_S: Final = 30.0


# --------------------------------------------------------------------------- 结果


@dataclass(slots=True)
class Check:
    id: str
    ok: bool
    detail: str

    def as_dict(self) -> dict[str, object]:
        return {"id": self.id, "ok": self.ok, "detail": self.detail}


class Report:
    """把每条结果同时按包与平铺列表保存，方便机器读与分组打印。"""

    def __init__(self) -> None:
        self.checks: list[Check] = []
        self.packages: dict[str, list[Check]] = {}

    def add(self, package: str, name: str, ok: bool, detail: str) -> None:
        item = Check(id=f"{package}.{name}", ok=ok, detail=detail)
        self.checks.append(item)
        self.packages.setdefault(package, []).append(item)

    @property
    def ok(self) -> bool:
        return all(item.ok for item in self.checks)

    def package_ok(self, package: str) -> bool:
        return all(item.ok for item in self.packages.get(package, []))

    def payload(self, dist: Path) -> dict[str, object]:
        passed = sum(1 for item in self.checks if item.ok)
        return {
            "schema": "coglink.verify/v1",
            "generated_at": datetime.now(UTC).isoformat(),
            "dist": str(dist),
            "version": EXPECTED_VERSION,
            "ok": self.ok,
            "summary": {
                "total": len(self.checks),
                "passed": passed,
                "failed": len(self.checks) - passed,
            },
            "checks": [item.as_dict() for item in self.checks],
            "packages": {
                package: {
                    "ok": self.package_ok(package),
                    "checks": [item.as_dict() for item in items],
                }
                for package, items in self.packages.items()
            },
        }


# --------------------------------------------------------------------------- 工具


def _run(
    command: list[str],
    *,
    env: dict[str, str],
    cwd: Path | None = None,
    timeout: float = 180.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _home_env(home: Path, *, offline: bool) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("COGLINK_")}
    env["HOME"] = str(home)
    # 空值等价于未设置：install.sh 的 `${XDG_CONFIG_HOME:-$HOME/.config}` 会走 HOME。
    env["XDG_CONFIG_HOME"] = ""
    env["XDG_STATE_HOME"] = ""
    if offline:
        for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
            env[key] = "http://127.0.0.1:1"
    return env


def _last_json(text: str) -> dict[str, object]:
    """安装器/命令输出的末尾是唯一 JSON 对象；从后往前找最后一个 `{`。"""
    marker = text.rfind("\n{")
    candidate = text[marker + 1 :] if marker >= 0 else text[text.find("{") :]
    if not candidate:
        raise ValueError("输出里没有 JSON")
    payload = json.loads(candidate)
    if not isinstance(payload, dict):
        raise ValueError("JSON 顶层不是对象")
    return {str(key): value for key, value in payload.items()}


def _load_yaml(path: Path) -> dict[str, object]:
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError(f"配置顶层不是对象：{path}")
    return {str(key): value for key, value in loaded.items()}


def _section(data: dict[str, object], key: str) -> dict[str, object]:
    value = data.get(key)
    if not isinstance(value, dict):
        raise ValueError(f"配置缺少对象段：{key}")
    return {str(name): item for name, item in value.items()}


def _write_yaml(path: Path, data: dict[str, object]) -> None:
    path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )


def _default_prefix(kind: str, home: Path) -> Path:
    if kind == "admin":
        return home / ".local" / "share" / "coglink" / "admin"
    return home / ".local" / "lib" / f"coglink-{kind}"


def _package_zip(dist: Path, kind: str) -> Path | None:
    matches = sorted(dist.glob(f"coglink-{kind}-{EXPECTED_VERSION}*.zip"))
    return matches[0] if matches else None


def _extract(archive: Path, target: Path) -> list[str]:
    target.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as bundle:
        for info in bundle.infolist():
            relative = Path(info.filename)
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError(f"zip 包含非法路径：{info.filename}")
            bundle.extract(info, target)
    return sorted(
        path.relative_to(target).as_posix() for path in target.rglob("*") if path.is_file()
    )


def _manifest_paths(package: Path) -> set[str]:
    payload = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
    files = payload.get("files")
    if not isinstance(files, list):
        raise ValueError("manifest.json 缺少 files 列表")
    paths: set[str] = set()
    for entry in files:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise ValueError("manifest.json 的 files 条目格式不对")
        paths.add(str(entry["path"]))
    return paths


def _file_set(root: Path) -> set[str]:
    return {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def _python_env() -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    src = str(ROOT / "src")
    env["PYTHONPATH"] = f"{src}{os.pathsep}{existing}" if existing else src
    return env


# --------------------------------------------------------------------------- center


class LocalCenter:
    """在临时目录起一个真 center，用来签发 enroll token 并承接注册。"""

    def __init__(self, work: Path) -> None:
        self.work = work
        self.root = work / "center"
        self.config: Path | None = None
        self.base: str | None = None
        self._process: subprocess.Popen[bytes] | None = None
        self._log: Path | None = None

    def start(self) -> str:
        if self.base is not None:
            return self.base
        self.root.mkdir(parents=True, exist_ok=True)
        secret = self.root / "etc" / "secret_key"
        secret.parent.mkdir(parents=True, exist_ok=True)
        secret.write_text("coglink-verify-secret-key\n", encoding="utf-8")
        port = _free_port()
        self.config = self.root / "center.yaml"
        _write_yaml(
            self.config,
            {
                "version": 1,
                "server": {
                    "host": "127.0.0.1",
                    "port": port,
                    "public_url": f"http://127.0.0.1:{port}",
                },
                "storage": {
                    "admin_db": str(self.root / "admin.db"),
                    "forward_db": str(self.root / "forward.db"),
                    "knowledge_db": str(self.root / "knowledge.db"),
                    "blob_dir": str(self.root / "blobs"),
                },
                "security": {"secret_key_file": str(secret)},
                "logging": {"level": "warning", "dir": str(self.root / "log")},
            },
        )
        self._log = self.root / "center.log"
        self._process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "coglink.center",
                "--config",
                str(self.config),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            env=_python_env(),
            stdout=self._log.open("wb"),
            stderr=subprocess.STDOUT,
        )
        self.base = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + CENTER_START_TIMEOUT_S
        while time.monotonic() < deadline:
            if self._process.poll() is not None:
                raise RuntimeError(f"center 启动失败：{self._log_tail()}")
            if self._http_ready(port):
                return self.base
            time.sleep(0.05)
        raise RuntimeError(
            f"center 在 {CENTER_START_TIMEOUT_S:.0f}s 内没有监听：{self._log_tail()}"
        )

    @staticmethod
    def _http_ready(port: int) -> bool:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
        try:
            connection.request("GET", "/admin")
            response = connection.getresponse()
            response.read()
            return response.status in (200, 301, 302, 303, 307, 308, 401, 403)
        except OSError:
            return False
        finally:
            connection.close()

    def _log_tail(self) -> str:
        if self._log is None or not self._log.is_file():
            return "（无日志）"
        return "\n".join(self._log.read_text(encoding="utf-8", errors="replace").splitlines()[-8:])

    def create_token(self) -> str:
        if self.config is None:
            raise RuntimeError("center 尚未启动")
        result = _run(
            [
                sys.executable,
                "-m",
                "coglink.center",
                "create-enroll-token",
                "--config",
                str(self.config),
                "--batch",
                "verify-packages",
                "--max-uses",
                "5",
                "--expires-days",
                "1",
            ],
            env=_python_env(),
            timeout=60,
        )
        if result.returncode != 0:
            raise RuntimeError(f"create-enroll-token 失败：{result.stderr.strip()}")
        for line in result.stdout.splitlines():
            if line.startswith("token: "):
                return line[len("token: ") :].strip()
        raise RuntimeError(f"create-enroll-token 输出里没有 token：{result.stdout!r}")

    def stop(self) -> None:
        process = self._process
        if process is None:
            return
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        self._process = None


class ExternalCenter:
    """复用已在跑的 center；必须同时给出它的配置文件才能签发 token。"""

    def __init__(self, base: str, config: Path | None) -> None:
        self.base = base.rstrip("/")
        self.config = config

    def create_token(self) -> str:
        if self.config is None:
            raise RuntimeError("使用 --center 时必须同时提供 --center-config，否则无法签发 token")
        result = _run(
            [
                sys.executable,
                "-m",
                "coglink.center",
                "create-enroll-token",
                "--config",
                str(self.config),
                "--batch",
                "verify-packages",
                "--max-uses",
                "5",
                "--expires-days",
                "1",
            ],
            env=_python_env(),
            timeout=60,
        )
        if result.returncode != 0:
            raise RuntimeError(f"create-enroll-token 失败：{result.stderr.strip()}")
        for line in result.stdout.splitlines():
            if line.startswith("token: "):
                return line[len("token: ") :].strip()
        raise RuntimeError("create-enroll-token 输出里没有 token")

    def stop(self) -> None:
        return None


# --------------------------------------------------------------------- MCP 客户端


def _mcp_reader(stream: object, lines: queue.Queue[str | None]) -> None:
    try:
        for line in stream:  # type: ignore[union-attr]
            lines.put(str(line))
    finally:
        lines.put(None)


def _mcp_await(
    lines: queue.Queue[str | None], request_id: int, *, timeout: float
) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"MCP 在 {timeout:.0f}s 内没有回应 id={request_id}")
        try:
            line = lines.get(timeout=remaining)
        except queue.Empty as exc:
            raise TimeoutError(f"MCP 在 {timeout:.0f}s 内没有回应 id={request_id}") from exc
        if line is None:
            raise RuntimeError("MCP server 提前退出")
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(message, dict) and message.get("id") == request_id:
            return {str(key): value for key, value in message.items()}


def _tool_payload(response: dict[str, object]) -> dict[str, object]:
    """从 `tools/call` 响应里取结构化 payload；两种承载取其一。"""
    result = response.get("result")
    if not isinstance(result, dict):
        raise RuntimeError(f"tools/call 响应格式不对：{response}")
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return {str(key): value for key, value in structured.items()}
    content = result.get("content")
    if isinstance(content, list) and content:
        first = content[0]
        if isinstance(first, dict) and isinstance(first.get("text"), str):
            parsed = json.loads(first["text"])
            if isinstance(parsed, dict):
                return {str(key): value for key, value in parsed.items()}
    raise RuntimeError(f"tools/call 结果没有结构化内容：{result}")


def mcp_probe(
    binary: Path, config: Path, log_path: Path
) -> tuple[list[str], dict[str, dict[str, object]]]:
    """以最小 MCP 客户端走 `initialize` → `tools/list` → 两次 `tools/call`。

    `kb_search` / `sync_status` 是 `R5-P5` §2 注 7 对 PKG-005 的 client 判据：
    center 不可达时 `sync_status` 必须返回 `center_unreachable`，而不是崩。
    """
    lines: queue.Queue[str | None] = queue.Queue()
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            [str(binary), "mcp", "--config", str(config)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=log,
            text=True,
            bufsize=1,
            env=_python_env(),
        )
        assert process.stdin is not None and process.stdout is not None
        reader = threading.Thread(
            target=_mcp_reader, args=(process.stdout, lines), name="mcp-reader", daemon=True
        )
        reader.start()

        def send(payload: dict[str, object]) -> None:
            process.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            process.stdin.flush()

        try:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "coglink-verify", "version": EXPECTED_VERSION},
                    },
                }
            )
            _mcp_await(lines, 1, timeout=45)
            send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            response = _mcp_await(lines, 2, timeout=30)

            calls: tuple[tuple[str, dict[str, object]], ...] = (
                ("kb_search", {"query": "verify-packages-probe", "limit": 1}),
                ("sync_status", {}),
            )
            payloads: dict[str, dict[str, object]] = {}
            for request_id, (name, arguments) in enumerate(calls, start=3):
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": arguments},
                    }
                )
                reply = _mcp_await(lines, request_id, timeout=30)
                payloads[name] = _tool_payload(reply)
        finally:
            with contextlib.suppress(Exception):
                process.stdin.close()
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    result = response.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
        raise RuntimeError(f"tools/list 响应格式不对：{response}")
    names: list[str] = []
    for tool in result["tools"]:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
            raise RuntimeError(f"工具条目格式不对：{tool!r}")
        names.append(str(tool["name"]))
    return sorted(names), payloads


# ----------------------------------------------------------------------- 单包验证


def _check_install_script(package: Path, kind: str, env: dict[str, str], report: Report) -> None:
    result = _run(["sh", str(package / "install.sh"), "--check"], env=env, cwd=package, timeout=120)
    detail = f"exit={result.returncode}"
    ok = result.returncode == 0
    try:
        payload = _last_json(result.stdout)
    except (ValueError, json.JSONDecodeError) as exc:
        report.add(kind, "check", False, f"{detail}；无法解析 JSON：{exc}")
        return
    ready = payload.get("ready") is True
    checks = payload.get("checks")
    failed_items = []
    if isinstance(checks, list):
        failed_items = [
            str(item.get("id"))
            for item in checks
            if isinstance(item, dict) and item.get("ok") is False
        ]
    ok = ok and ready
    detail = f"{detail} ready={payload.get('ready')}"
    if failed_items:
        detail += f"；非阻断项未通过={','.join(failed_items)}"
    report.add(kind, "check", ok, detail)


def _install(package: Path, kind: str, home: Path, env: dict[str, str], report: Report) -> Path:
    result = _run(
        ["sh", str(package / "install.sh"), "--no-service"],
        env=env,
        cwd=package,
        timeout=180,
    )
    prefix = _default_prefix(kind, home)
    detail = f"exit={result.returncode} prefix={prefix}"
    ok = result.returncode == 0 and prefix.is_dir()
    try:
        receipt = _last_json(result.stdout)
        detail += f" result={receipt.get('result')}"
    except (ValueError, json.JSONDecodeError):
        detail += "（回执无法解析）"
    if not ok:
        stderr = " ".join(result.stderr.split())[-300:]
        detail += f"；stderr={stderr}"
    report.add(kind, "install", ok, detail)
    return prefix


def _check_version(kind: str, prefix: Path, env: dict[str, str], report: Report) -> None:
    if kind == "admin":
        report.add(kind, "version", True, "admin 包无二进制（纯 Skill），跳过 --version")
        return
    binary = prefix / "bin" / f"coglink-{kind}"
    if not binary.is_file():
        report.add(kind, "version", False, f"缺少已安装二进制：{binary}")
        return
    result = _run([str(binary), "--version"], env=env, timeout=60)
    output = result.stdout.strip()
    report.add(
        kind,
        "version",
        result.returncode == 0 and output == EXPECTED_VERSION,
        f"exit={result.returncode} output={output!r} 期望={EXPECTED_VERSION!r}",
    )


def _verify_ok(prefix: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return _run(
        ["sh", str(prefix / "install.sh"), "--verify", "--prefix", str(prefix)],
        env=env,
        cwd=prefix,
        timeout=120,
    )


def _pick_tamper_file(prefix: Path, kind: str) -> Path | None:
    preferred = {
        "edge": prefix / "config" / "edge.example.yaml",
        "client": prefix / "config" / "client.example.yaml",
        "admin": prefix / "connect" / "coglink-admin.json",
    }[kind]
    if preferred.is_file():
        return preferred
    candidates = [
        path
        for path in prefix.rglob("*")
        if path.is_file() and path.name not in {"checksums.txt", "manifest.json"}
    ]
    return min(candidates, key=lambda path: path.stat().st_size) if candidates else None


def _check_verify_and_tamper(kind: str, prefix: Path, env: dict[str, str], report: Report) -> None:
    result = _verify_ok(prefix, env)
    output = result.stdout + result.stderr
    report.add(
        kind,
        "verify",
        result.returncode == 0 and "verify: OK" in output,
        f"exit={result.returncode} output={' '.join(output.split())[-200:]}",
    )

    target = _pick_tamper_file(prefix, kind)
    if target is None:
        report.add(kind, "tamper", False, "安装树里找不到可篡改文件")
        return
    relative = target.relative_to(prefix).as_posix()
    original = target.read_bytes()
    try:
        target.write_bytes(original + b"\n# tampered-by-verify-packages\n")
        result = _verify_ok(prefix, env)
        output = result.stdout + result.stderr
        ok = result.returncode != 0 and relative in output
        named = "是" if relative in output else "否"
        detail = f"篡改 {relative}：exit={result.returncode} 点名={named}"
        if not ok:
            detail += f"；output={' '.join(output.split())[-300:]}"
        report.add(kind, "tamper", ok, detail)
    finally:
        target.write_bytes(original)


def _check_reinstall(
    package: Path,
    kind: str,
    home: Path,
    prefix: Path,
    env: dict[str, str],
    report: Report,
) -> None:
    before = _file_set(home)
    result = _run(
        ["sh", str(package / "install.sh"), "--no-service"],
        env=env,
        cwd=package,
        timeout=180,
    )
    after = _file_set(home)
    ok = result.returncode == 0 and before == after and prefix.is_dir()
    detail = f"exit={result.returncode} 文件数 {len(before)} -> {len(after)}"
    if before != after:
        added = sorted(after - before)
        removed = sorted(before - after)
        detail += f"；新增={added} 缺失={removed}"
    report.add(kind, "reinstall", ok, detail)


def _special_edge(
    kind: str,
    package: Path,
    prefix: Path,
    home: Path,
    work: Path,
    env: dict[str, str],
    report: Report,
    center: LocalCenter | ExternalCenter,
) -> None:
    installed_config = home / ".config" / "coglink-edge" / "edge.yaml"
    if not installed_config.is_file():
        report.add(kind, "enroll", False, f"缺少已安装配置：{installed_config}")
        report.add(kind, "status_secret", False, "前置 enroll 未完成")
        return

    try:
        base = center.start() if isinstance(center, LocalCenter) else center.base
        token = center.create_token()
    except Exception as exc:  # noqa: BLE001 - 失败原因要原样进报告
        report.add(kind, "enroll", False, f"center 准备失败：{exc}")
        report.add(kind, "status_secret", False, "前置 enroll 未完成")
        return

    config = work / "edge.yaml"
    data = _load_yaml(installed_config)
    agent = _section(data, "agent")
    agent["state_dir"] = str(work / "edge-state")
    data["agent"] = agent
    center_block = _section(data, "center")
    center_block["ws_url"] = f"{base.replace('http://', 'ws://')}/ws/v1/edge"
    center_block["enroll_url"] = f"{base}/api/v1/edge/enroll"
    center_block["tls_verify"] = False
    data["center"] = center_block
    logging_block = _section(data, "logging")
    logging_block["dir"] = str(work / "edge-log")
    data["logging"] = logging_block
    _write_yaml(config, data)

    binary = prefix / "bin" / "coglink-edge"
    result = _run(
        [
            str(binary),
            "enroll",
            "--config",
            str(config),
            "--token",
            token,
            "--center",
            base,
            "--json",
        ],
        env=env,
        timeout=60,
    )
    try:
        receipt = _last_json(result.stdout)
        registered = receipt.get("registered") is True
    except (ValueError, json.JSONDecodeError):
        receipt = {}
        registered = False
    detail = f"exit={result.returncode} registered={registered}"
    if result.returncode != 0:
        detail += f"；stderr={' '.join(result.stderr.split())[-300:]}"
    report.add(kind, "enroll", result.returncode == 0 and registered, detail)

    status = _run(
        [str(binary), "status", "--config", str(config), "--json"],
        env=env,
        timeout=60,
    )
    output = status.stdout
    no_secret = "device_secret" not in output
    report.add(
        kind,
        "status_secret",
        status.returncode == 0 and no_secret,
        f"exit={status.returncode} 含 device_secret={'是' if not no_secret else '否'}",
    )


def _special_client(
    kind: str,
    prefix: Path,
    home: Path,
    work: Path,
    env: dict[str, str],
    report: Report,
) -> None:
    installed_config = home / ".config" / "coglink" / "client.yaml"
    if not installed_config.is_file():
        report.add(kind, "mcp_tools", False, f"缺少已安装配置：{installed_config}")
        return

    config = work / "client.yaml"
    data = _load_yaml(installed_config)
    center_block = _section(data, "center")
    # center 不可达是**故意**的：要求工具面在离线时也能列出来。
    center_block["ws_url"] = "ws://127.0.0.1:1/ws/v1/client"
    center_block["api_url"] = "http://127.0.0.1:1/api/v1"
    center_block["tls_verify"] = False
    center_block["connect_timeout_ms"] = 500
    center_block["reconnect_min_ms"] = 200
    center_block["reconnect_max_ms"] = 1000
    data["center"] = center_block
    knowledge = _section(data, "knowledge")
    knowledge["state_dir"] = str(work / "client-state")
    knowledge["workspace"] = str(work / "client-workspace")
    data["knowledge"] = knowledge
    logging_block = _section(data, "logging")
    logging_block["file"] = str(work / "client.log")
    data["logging"] = logging_block
    _write_yaml(config, data)

    binary = prefix / "bin" / "coglink-client"
    try:
        names, payloads = mcp_probe(binary, config, work / "mcp-stderr.log")
    except Exception as exc:  # noqa: BLE001 - 启动失败要带 stderr 进报告
        stderr = ""
        log = work / "mcp-stderr.log"
        if log.is_file():
            stderr = " ".join(log.read_text(encoding="utf-8", errors="replace").split())[-300:]
        detail = f"{exc}；stderr={stderr}"
        report.add(kind, "mcp_tools", False, detail)
        report.add(kind, "kb_search", False, detail)
        report.add(kind, "sync_status", False, detail)
        return
    report.add(
        kind,
        "mcp_tools",
        len(names) == EXPECTED_MCP_TOOLS,
        f"工具数={len(names)}（期望 {EXPECTED_MCP_TOOLS}）：{', '.join(names)}",
    )

    search = payloads.get("kb_search", {})
    search_ok = "error" not in search and isinstance(search.get("total"), int)
    search_detail = f"total={search.get('total')} reason={search.get('reason')}"
    if "error" in search:
        search_detail += f" error={search['error']}"
    report.add(kind, "kb_search", search_ok, search_detail)

    status = payloads.get("sync_status", {})
    blocked = status.get("blocked_reason")
    status_ok = "error" not in status and blocked == "center_unreachable"
    report.add(
        kind,
        "sync_status",
        status_ok,
        f"blocked_reason={blocked} can_download={status.get('can_download')}",
    )


def _special_admin(kind: str, package: Path, prefix: Path, report: Report) -> None:
    bad_paths: list[str] = []
    mcp_servers: list[str] = []
    for root in (package, prefix):
        for path in root.rglob("*"):
            if path.name == "mcp":
                bad_paths.append(str(path.relative_to(root)))
        for path in root.rglob("*"):
            if path.is_file() and path.suffix in {".json", ".yaml", ".sh", ".md", ".py", ".toml"}:
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if "mcpServers" in text:
                    mcp_servers.append(str(path.relative_to(root)))
    ok = not bad_paths and not mcp_servers
    detail = f"mcp 文件/目录={len(bad_paths)} mcpServers={len(mcp_servers)}"
    if bad_paths:
        detail += f"；{bad_paths[:5]}"
    if mcp_servers:
        detail += f"；{mcp_servers[:5]}"
    report.add(kind, "no_mcp", ok, detail)


def verify_package(
    kind: str,
    archive: Path,
    work: Path,
    report: Report,
    center: LocalCenter | ExternalCenter,
) -> None:
    package = work / "pkg"
    home = work / "home"
    home.mkdir(parents=True, exist_ok=True)

    try:
        files = _extract(archive, package)
    except Exception as exc:  # noqa: BLE001 - 解压失败本身就是一条结果
        report.add(kind, "unpack", False, f"解压失败：{exc}")
        return

    missing: list[str] = []
    extra: list[str] = []
    try:
        listed = _manifest_paths(package)
        missing = sorted(path for path in listed if not (package / path).is_file())
        extra = sorted(set(files) - listed - {"manifest.json"})
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        report.add(kind, "unpack", False, f"manifest.json 不可用：{exc}")
    else:
        ok = not missing and not extra
        detail = f"解压 {len(files)} 个文件；manifest {len(listed)} 项"
        if missing:
            detail += f"；缺失={missing}"
        if extra:
            detail += f"；清单外={extra}"
        report.add(kind, "unpack", ok, detail)

    offline = _home_env(home, offline=True)
    online = _home_env(home, offline=False)

    _check_install_script(package, kind, offline, report)
    prefix = _install(package, kind, home, offline, report)
    _check_version(kind, prefix, online, report)
    if prefix.is_dir():
        _check_verify_and_tamper(kind, prefix, online, report)
        _check_reinstall(package, kind, home, prefix, offline, report)
    else:
        report.add(kind, "verify", False, "前置安装失败，安装树不存在")
        report.add(kind, "tamper", False, "前置安装失败，安装树不存在")
        report.add(kind, "reinstall", False, "前置安装失败，安装树不存在")

    if kind == "edge":
        _special_edge(kind, package, prefix, home, work, online, report, center)
    elif kind == "client":
        _special_client(kind, prefix, home, work, online, report)
    else:
        _special_admin(kind, package, prefix, report)


# --------------------------------------------------------------------------- 输出


def _print_summary(report: Report, json_path: str) -> None:
    print("CogLink 产物验证")
    current = ""
    for item in report.checks:
        package = item.id.split(".", 1)[0]
        if package != current:
            current = package
            print(f"\n[{package}]")
        status = "ok  " if item.ok else "FAIL"
        detail = " ".join(item.detail.split())
        print(f"  [{status}] {item.id:<22} {detail}")
    passed = sum(1 for item in report.checks if item.ok)
    verdict = "PASS" if report.ok else "FAIL"
    print(f"\nJSON: {json_path}")
    print(f"RESULT: {verdict}  {passed}/{len(report.checks)} checks passed")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="验证 dist/ 下已构建的 CogLink 交付包")
    parser.add_argument("--dist", type=Path, default=DEFAULT_DIST, help="产物目录（默认 dist/）")
    parser.add_argument(
        "--json",
        dest="json_path",
        default=None,
        help="JSON 报告路径（默认 <dist>/verify-report.json；'-' 表示 stdout）",
    )
    parser.add_argument(
        "--only",
        choices=PACKAGE_KINDS,
        action="append",
        help="只验证指定包（可重复给），默认三个都验证",
    )
    parser.add_argument("--center", default=None, help="复用已运行的 center 基址")
    parser.add_argument("--center-config", type=Path, default=None, help="已运行 center 的配置文件")
    parser.add_argument("--keep", action="store_true", help="保留临时工作目录，便于排查")
    args = parser.parse_args(argv)

    dist = args.dist.resolve()
    kinds = tuple(args.only) if args.only else PACKAGE_KINDS
    json_path = args.json_path or str(dist / "verify-report.json")

    report = Report()
    work_root = Path(tempfile.mkdtemp(prefix="coglink-verify-"))
    if args.center:
        center: LocalCenter | ExternalCenter = ExternalCenter(args.center, args.center_config)
    else:
        center = LocalCenter(work_root / "center-work")

    try:
        for kind in kinds:
            archive = _package_zip(dist, kind)
            if archive is None:
                report.add(kind, "discover", False, f"{dist} 下找不到 coglink-{kind}-*.zip")
                continue
            work = work_root / kind
            work.mkdir(parents=True, exist_ok=True)
            try:
                verify_package(kind, archive, work, report, center)
            except Exception as exc:  # noqa: BLE001 - 单包异常不掩盖其它包
                report.add(kind, "internal", False, f"验证脚本异常：{exc}")
    finally:
        center.stop()
        if args.keep:
            print(f"临时目录：{work_root}", file=sys.stderr)
        else:
            shutil.rmtree(work_root, ignore_errors=True)

    payload = report.payload(dist)
    if json_path == "-":
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        _print_summary(report, "stdout")
    else:
        path = Path(json_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        _print_summary(report, str(path))

    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
