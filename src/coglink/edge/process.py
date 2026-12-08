"""edge 侧子进程公共能力：起进程、杀进程组、有界读取输出（R7 / P7-01、P7-02）。

`exec` 与 `ssh_exec` 共用这里，**平台分支只在本模块判一次**：POSIX 用
`start_new_session=True` + `os.killpg`，Windows 用 `CREATE_NEW_PROCESS_GROUP` +
`taskkill /T /F`。动作模块只表达「跑什么」，不关心 `/bin/sh`、`cmd.exe` 或 `taskkill`。

输出读取刻意做成「边读边丢」：只保留前 `limit` 字节，但**必须读到底**，
否则子进程会在写满管道后阻塞。`truncated` 单独标记，不静默丢数据。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
from dataclasses import dataclass
from typing import Final

#: 平台分支只在这里判一次；`spawn` / `kill_process_group` 共用。
IS_WINDOWS: Final = os.name == "nt"

#: 读管道时每次取多少；与输出上限一致，既不会一次读爆内存，也不会频繁唤醒。
READ_CHUNK_BYTES: Final = 64 * 1024

#: `subprocess.CREATE_NEW_PROCESS_GROUP` 只在 Windows 的 typeshed/运行时里存在，
#: 用 `getattr` 取值让同一条 mypy 检查也能在 Linux 上通过。
_CREATE_NEW_PROCESS_GROUP: Final = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
CREATE_NO_WINDOW: Final = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))


@dataclass(frozen=True, slots=True)
class StreamCapture:
    """一个输出流的截断结果。`data` 是前 `limit` 字节。"""

    data: bytes
    truncated: bool


async def spawn(
    argv: list[str],
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> asyncio.subprocess.Process:
    """起子进程。POSIX 建新会话（= 新进程组），Windows 建新进程组。

    `stdin` 固定为 `DEVNULL`：交互式输入在无终端环境里只会把任务挂住。
    """
    if IS_WINDOWS:
        return await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
            creationflags=_CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW,
        )
    return await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=env,
        start_new_session=True,
    )


async def kill_process_group(process: asyncio.subprocess.Process) -> None:
    """超时/取消后的最后手段：连子进程带孙进程一起杀掉。

    POSIX 用 `os.killpg(process.pid, …)`：`start_new_session=True` 保证 pid 就是
    进程组 id，即使组长已经先退出，组里活着的成员仍能被找到。
    Windows 用 `taskkill /T /F` 才不会漏掉 `cmd.exe` 下面的进程树。
    """
    if IS_WINDOWS:
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/T",
                "/F",
                "/PID",
                str(process.pid),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
            )
            await killer.wait()
        except OSError:
            # taskkill 不存在或启动失败：退化为只杀直接子进程，至少不留本进程。
            with contextlib.suppress(ProcessLookupError):
                process.kill()
        return

    with contextlib.suppress(ProcessLookupError, PermissionError):
        # 进程/进程组已经消失：没有可杀的，不是错误。
        os.killpg(process.pid, signal.SIGKILL)


async def capture(stream: asyncio.StreamReader | None, limit: int) -> StreamCapture:
    """读干一个管道，只留前 `limit` 字节。

    **必须继续读到底**：只读够就停会让子进程在写满管道后阻塞，任务永远不结束。
    超出部分直接丢弃，但 `truncated` 要置真——不静默丢。
    """
    if stream is None:  # pragma: no cover - PIPE 已保证两个流都存在
        return StreamCapture(data=b"", truncated=False)

    kept = bytearray()
    truncated = False
    while True:
        chunk = await stream.read(READ_CHUNK_BYTES)
        if not chunk:
            break
        remaining = limit - len(kept)
        if remaining > 0:
            kept.extend(chunk[:remaining])
        if len(chunk) > max(remaining, 0):
            truncated = True
    return StreamCapture(data=bytes(kept), truncated=truncated)


def decode(data: bytes) -> str:
    """按 UTF-8 解码；截断可能切开多字节字符，用替换符而不是抛异常。"""
    return data.decode("utf-8", errors="replace")
