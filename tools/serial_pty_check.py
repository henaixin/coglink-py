"""P12-024 的可复现脚本：用真 PTY 对验证 serial_exec（写 ping → 期待 pong）。

用法（需要一个能开 PTY 的终端）：

    .venv/bin/python tools/serial_pty_check.py

容器内 /dev/ptmx 无权限时，在宿主上跑同一个脚本。
退出码 0 = PASS。
"""

import asyncio
import contextlib
import os
import pty
import threading
import time
import tty

from coglink.actions import serial_exec
from coglink.common.ids import new_conn_id, new_request_id, new_task_id
from coglink.edge.runner import ProgressSink
from coglink.protocol.ws import TaskMessage

master, slave = pty.openpty()
tty.setraw(slave)
port = os.ttyname(slave)
print("[pty] port =", port)

stop = threading.Event()


def responder():
    buf = b""
    deadline = time.time() + 8
    while not stop.is_set() and time.time() < deadline:
        try:
            chunk = os.read(master, 256)
        except OSError:
            break
        if not chunk:
            break
        buf += chunk
        if b"ping\r" in buf:
            os.write(master, b"pong\r\n")
            buf = b""


threading.Thread(target=responder, daemon=True).start()


def task():
    return TaskMessage(
        request_id=new_request_id(),
        task_id=new_task_id(),
        conn_id=new_conn_id(),
        action="serial_exec",
        params={
            "op": "exec",
            "port": port,
            "baudrate": 115200,
            "write": "ping\r",
            "encoding": "text",
            "expect": "pong",
            "read_timeout_ms": 3000,
            "target": "client",
            "confirmed": True,
            "allow": ["/dev/pts/*"],
        },
        heartbeat_interval_ms=0,
        deadline_ms=60000,
        stale_ttl_ms=60000,
    )


async def sink_cb(m):
    return None


async def main():
    res = await serial_exec.serial_exec_action(
        task(), ProgressSink(task_id=new_task_id(), send=sink_cb)
    )
    d = res.data or {}
    print("[result] outcome =", res.outcome)
    print("[result] matched =", d.get("matched"))
    print("[result] rx_text =", repr(d.get("rx_text")))
    print("[result] rx_hex  =", d.get("rx_hex"))
    print("[result] bytes_written =", d.get("bytes_written"), "elapsed_ms =", d.get("elapsed_ms"))
    if d.get("bytes_written") != 5:
        print("[result] 警告：写出应为 5 字节（ping + CR），实际", d.get("bytes_written"))
    return (
        d.get("matched") is True
        and "pong" in (d.get("rx_text") or "")
        and d.get("bytes_written") == 5
    )


ok = asyncio.run(main())
stop.set()
for fd in (master, slave):
    with contextlib.suppress(OSError):
        os.close(fd)
print("[verdict]", "PASS" if ok else "FAIL")
raise SystemExit(0 if ok else 1)
