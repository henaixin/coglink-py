"""SSH 密码认证失败的诊断材料采集。

现场症状是「口令没送达 sshd」，但三种根因（askpass 起不来 / 管道拿不到输出 /
该版 ssh 的 askpass 通道不可用）在结果上完全一样，靠 `exit_code` 与 stderr
反推不了。本模块把判断所需的材料一次性采全：askpass 自检结果、安装路径编码、
真实调用时 ssh 自己的 debug 日志。

三条设计原则：

1. **零契约变化**。诊断只写 `details.*`（自由 dict）与独立日志文件；`data.*`
   的键与取值形状一律不动。手法是把 ``LogLevel=DEBUG3`` 带出来的 ``debugN:``
   行从 stderr 里**拆出去另存**，可见部分（`Permission denied`、主机密钥提示）
   原样留在 `data.stderr`。
2. **默认关闭**。只有 ``COGLINK_SSH_DEBUG=1`` 才采集；常开会在每次调用留一个
   日志文件，也不该让排障设施变成常驻负担。
3. **口令与命令不落盘**。口令只出现长度与 sha256 前 8 位；远端命令整串替换成
   ``<command>``。

**为什么不用 `ssh -E <file>`**（实测 2026-12-09，OpenSSH 10.2p1）：`-E` 会把
**致命错误也重定向进文件**，`stderr` 变成 0 字节。那样诊断模式下 `data.stderr`
会凭空变空，比不开诊断时信息更少，是契约回归。另外 `-E` 的路径若含中文，
ssh 自己的 ANSI 文件接口可能打不开——而那正是我们要诊断的场景，不能让它
先把诊断弄挂。所以改由 Python 侧写文件（宽字符接口，中文路径安全）。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from coglink.common.redact import redact_text
from coglink.edge.process import capture, decode, kill_process_group, spawn

#: 打开后才会采集诊断材料。值只要不是 ``"0"`` / ``"false"`` / ``""`` 即视为开启。
DEBUG_ENV: Final = "COGLINK_SSH_DEBUG"
#: 进 `details` 的日志尾部长度。够看到 `debug1: ... askpass` 那几行。
TAIL_CHARS: Final = 4096
#: askpass 自检的超时。它只读环境变量写 stdout，正常在 50 ms 内结束。
CHECK_TIMEOUT_S: Final = 5.0
#: 口令传给 helper 用的环境变量名。必须与 `tools/askpass/askpass.c` 里的字面量一致；
#: `ssh_exec.PASSWORD_ENV` 是同一个名字的另一份定义，由单测锁住两者相等。
PASSWORD_ENV: Final = "COGLINK_SSH_PASSWORD"

AskpassStatus = Literal["ok", "spawn_failed", "exit_nonzero", "empty", "mismatch", "timeout"]


def enabled() -> bool:
    """诊断开关是否打开。默认关闭，只有显式设置才采集。"""
    raw = os.environ.get(DEBUG_ENV, "")
    return raw.strip().lower() not in {"", "0", "false", "no", "off"}


def has_non_ascii(path: Path | str) -> bool:
    """路径是否含非 ASCII 字符。

    Win32-OpenSSH 在部分版本里用 ANSI 接口创建 askpass 子进程，路径一旦含中文，
    由 ``ssh`` 自己去起这个 helper 就会失败——而我们从 Python 用宽字符接口起同一个
    文件是成功的。这个差异是候选根因之一，所以要单独判定。
    """
    try:
        str(path).encode("ascii")
    except UnicodeEncodeError:
        return True
    return False


def fingerprint(password: str) -> str:
    """口令指纹：长度 + sha256 前 8 位。够比对，不可反推。"""
    digest = hashlib.sha256(password.encode("utf-8")).hexdigest()[:8]
    return f"len={len(password)} sha256={digest}"


#: ssh 的 debug 行前缀。`-vvv` 只给 `debug1`~`debug3` 这几个级别。
_DEBUG_LINE = re.compile(rb"^debug[123]: ")


def split_debug(data: bytes) -> tuple[bytes, str]:
    """把 stderr 拆成「用户可见消息」与「debug 行」。

    ``LogLevel=DEBUG3`` 会把几万字节的 ``debug1:`` 行混进 stderr。它们若原样留在
    `data.stderr`，调用方按这个字段判断就会看到一堆自己没写过的内容——那是契约
    回归。拆开之后：

    - 可见部分（`Permission denied`、主机密钥提示、`Connection refused`）原样返回，
      与不带诊断时**逐字一致**；
    - debug 部分另存进 `details.ssh_log` 与本地日志文件。

    **按字节切、不做 encode/decode 往返**：`decode(...).splitlines()` 会把单独出现的
    ``\\r`` 当成换行、把 ``\\r\\n`` 压成 ``\\n``、还会给末尾补一个换行——那已经不叫
    "逐字一致"了（进度类输出 `50%\\r100%\\n` 就会被改写）。

    注意 ``debug3: Started with: ssh ...`` 这一行含完整远端命令，所以它天然落在
    debug 侧、不会进 `data.stderr`；写盘前还会再按命令原文替换一次。
    """
    if not data:
        return b"", ""
    visible: list[bytes] = []
    debug_lines: list[str] = []
    for line in data.split(b"\n"):
        if _DEBUG_LINE.match(line):
            debug_lines.append(decode(line))
        else:
            visible.append(line)
    return b"\n".join(visible), "\n".join(debug_lines)


@dataclass(frozen=True, slots=True)
class AskpassCheck:
    """askpass 自检结论。"""

    status: AskpassStatus
    detail: str
    exit_code: int | None = None

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def as_details(self) -> dict[str, object]:
        return {"status": self.status, "detail": self.detail, "exit_code": self.exit_code}


async def check_askpass(
    askpass: Path, password: str, *, timeout: float = CHECK_TIMEOUT_S
) -> AskpassCheck:
    """用**生产同款**的启动方式跑一次 askpass，比对它吐出的字节。

    `tools/askpass/askpass.c` 的入口是 ``wmain(void)``——不接参数、只读
    ``COGLINK_SSH_PASSWORD`` 环境变量、把口令以 UTF-8+CRLF 写 stdout。所以这里
    拉起它的方式与 ``ssh`` 拉起它时**没有场景差异**，结论可以直接采信。
    """
    env = dict(os.environ)
    env[PASSWORD_ENV] = password
    try:
        process = await spawn([str(askpass)], env=env)
    except OSError as exc:
        # 这个分支对「路径含中文 → CreateProcess 失败」是决定性的证据。
        return AskpassCheck("spawn_failed", f"{type(exc).__name__}: {exc}", None)

    stdout_task = asyncio.create_task(capture(process.stdout, 4096), name="coglink-askpass-out")
    stderr_task = asyncio.create_task(capture(process.stderr, 4096), name="coglink-askpass-err")
    try:
        await asyncio.wait_for(process.wait(), timeout=timeout)
    except TimeoutError:
        await kill_process_group(process)
        with contextlib.suppress(ProcessLookupError):
            await process.wait()
        stdout_task.cancel()
        stderr_task.cancel()
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        return AskpassCheck("timeout", f"{timeout:.1f}s 内未结束", None)

    stdout = await stdout_task
    stderr = await stderr_task
    code = process.returncode if process.returncode is not None else -1
    if code != 0:
        message = decode(stderr.data).strip()[:200] or "（无 stderr）"
        return AskpassCheck("exit_nonzero", message, code)

    expected = password.encode("utf-8")
    # askpass 固定写 CRLF；这里容忍换行差异，因为它不影响 ssh 取口令。
    if stdout.data in (expected + b"\r\n", expected + b"\n"):
        return AskpassCheck("ok", "", code)
    if not stdout.data:
        # 这一条是「管道拿不到输出」那个候选根因的直接证据。
        return AskpassCheck("empty", "stdout 为空：进程起来了但没吐出任何字节", code)
    return AskpassCheck(
        "mismatch",
        f"输出 {len(stdout.data)} 字节，与口令（{len(expected)} 字节）不符；"
        f"期望 {fingerprint(password)}",
        code,
    )


# --------------------------------------------------------------------- 日志会话


@dataclass(frozen=True, slots=True)
class DiagSession:
    """一次 `ssh_exec` 的诊断落点。``log_path`` 为 None 表示只记 details、不落文件。"""

    log_path: Path | None
    secret: str = ""

    def scrub(self, text: str) -> str:
        """把远端命令整串抹掉，再按凭据规则脱敏。

        命令明文绝不能进任何日志（`_log_params` 连日志都只记 sha256）。而
        ``debug3: Started with: ssh ...`` 会把完整 argv 抄一遍，所以这里按命令原文
        精确替换，比用正则猜哪些片段敏感可靠。
        """
        if self.secret:
            text = text.replace(self.secret, "<command>")
        return redact_text(text)

    def append(self, text: str) -> Path | None:
        """追加一段 debug 文本，返回落点。写不了就算了——诊断不该打断主流程。"""
        if self.log_path is None or not text:
            return None
        try:
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(self.scrub(text.rstrip()) + "\n")
        except OSError:
            return None
        return self.log_path

    def tail(self, limit: int = TAIL_CHARS) -> str | None:
        """读回落盘内容的尾部。内容是我们自己写的，已经脱敏过。

        只从文件末尾读 ``limit`` 字节：日志按次追加、开着诊断时会一直长，
        整读会把 WS 事件循环按在磁盘上。
        """
        if self.log_path is None:
            return None
        try:
            with self.log_path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - limit))
                data = handle.read(limit)
        except OSError:
            return None
        return data.decode("utf-8", errors="replace") or None


def session_for(cache_root: Path | None, task_id: str, *, secret: str = "") -> DiagSession:
    """给本次调用准备一个日志文件。

    落在 ``<cache_root>/diag/`` 下而不是系统 TEMP：那个目录我们已经在
    `doctor --fix-ssh` 里整理，运维不用再记一个新路径。写文件走 Python 的宽字符
    接口，所以 edge 装在中文路径下也不影响——这一点不能用 `ssh -E` 代替。
    """
    if cache_root is None:
        return DiagSession(None, secret)
    directory = cache_root / "diag"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:8]
        stamp = time.strftime("%Y%m%d-%H%M%S")
        return DiagSession(directory / f"ssh-{stamp}-{digest}.log", secret)
    except OSError:
        return DiagSession(None, secret)


def prune(cache_root: Path | None, *, keep: int = 20) -> int:
    """只保留最近 ``keep`` 份诊断日志，返回删除数。

    常开诊断开关的现场一天能攒出几千个文件，所以在每次采集后顺手修剪一次。
    """
    if cache_root is None:
        return 0
    directory = cache_root / "diag"
    try:
        files = sorted(
            (item for item in directory.glob("ssh-*.log") if item.is_file()),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return 0
    removed = 0
    for stale in files[keep:]:
        with contextlib.suppress(OSError):
            stale.unlink()
            removed += 1
    return removed


# --------------------------------------------------------------------- 环境快照

#: 会改变 ssh 口令通道行为的变量。只记「有没有值」，不记值本身——
#: `SSH_ASKPASS` 是路径（可记），其余可能带敏感信息。
_ENV_OF_INTEREST: Final = (
    "SSH_ASKPASS",
    "SSH_ASKPASS_REQUIRE",
    "DISPLAY",
    "SSH_AUTH_SOCK",
    "SSH_ASKPASS_PROMPT",
    "COGLINK_SSH_BIN",
    "COGLINK_SSH_LEGACY",
)


def environment_snapshot() -> dict[str, dict[str, object]]:
    """当前进程里与口令通道相关的环境变量。

    这是判断「是不是被外部 `SSH_ASKPASS` 抢掉了」的唯一材料：ssh 只在
    ``SSH_ASKPASS`` **未设置**时才用我们传入的那个，而我们是把它设上去的——
    但如果运维在系统层面预设了 ``SSH_ASKPASS_REQUIRE=never``，我们设的
    ``force`` 会被覆盖（取决于 ssh 读配置的顺序），表现为「口令永远不被问」。
    """
    snapshot: dict[str, dict[str, object]] = {}
    for name in _ENV_OF_INTEREST:
        value = os.environ.get(name)
        snapshot[name] = {
            "present": value is not None,
            "value": value if name in {"SSH_ASKPASS", "COGLINK_SSH_BIN"} else None,
        }
    return snapshot


def runtime_snapshot() -> dict[str, object]:
    """老设备兼容 / 平台差异里最容易忽略的几个事实。"""
    return {
        "platform": sys.platform,
        "frozen": bool(getattr(sys, "frozen", False)),
        "executable": str(sys.executable),
        "executable_non_ascii": has_non_ascii(sys.executable),
        "meipass": getattr(sys, "_MEIPASS", None),
    }
