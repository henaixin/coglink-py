"""R6 / P6-01：PLAT-001（`12` §10.4，`specs/R6-P6.md` §2）。

用 `dist/coglink-client` 的冻结 onefile 产物验收：`ldd` 只允许出现 glibc 基线库，
在 `PATH=/nonexistent` 的环境里仍能启动并列出 17 个工具。若产物缺失，用例直接失败，
不静默跳过——PLAT-001 的证据就是这份产物。
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult

from coglink.protocol.tools import ToolName

ROOT = Path(__file__).resolve().parents[2]
BINARY = ROOT / "dist" / "coglink-client"

#: 允许出现在 onefile 产物里的动态库：glibc 基线 + PyInstaller 自带的 zlib。
ALLOWED_LIBS = {
    "linux-vdso.so.1",
    "libdl.so.2",
    "libz.so.1",
    "libm.so.6",
    "libpthread.so.0",
    "libc.so.6",
    "ld-linux-x86-64.so.2",
    "ld-linux-aarch64.so.1",
}

_LIB_LINE = re.compile(r"^\s*([^\s]+)(?:\s+=>| \(0x)")


def _release_version() -> str:
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[2]
    return str(yaml.safe_load((root / "release-v1.yaml").read_text(encoding="utf-8"))["version"])


_RELEASE_VERSION = _release_version()


def _libs_of(binary: Path) -> set[str]:
    completed = subprocess.run(
        ["ldd", str(binary)],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    libraries: set[str] = set()
    for line in completed.stdout.splitlines():
        matched = _LIB_LINE.match(line)
        if matched is not None:
            libraries.add(Path(matched.group(1)).name)
    return libraries


def _client_config(root: Path) -> Path:
    config = {
        "version": 1,
        "client": {"id": "client-lab", "name": "lab"},
        "center": {
            "ws_url": "ws://127.0.0.1:1/ws/v1/client",
            "api_url": "http://127.0.0.1:1",
            "tls_verify": True,
        },
        "credentials": {"token_store": "inline", "token": "test-client-token"},
        "knowledge": {
            "node_id": "client-lab",
            "workspace": (root / "workspace").as_posix(),
            "state_dir": (root / "state").as_posix(),
        },
        "logging": {"level": "error", "file": (root / "log" / "client.log").as_posix()},
    }
    path = root / "client.yaml"
    path.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


async def test_plat_001(tmp_path: Path) -> None:
    """PLAT-001：冻结产物不依赖额外系统包，17 个工具全部可用。"""
    assert BINARY.is_file(), f"缺少冻结产物：{BINARY}（先跑 tools/build.py --only client）"
    assert os.access(BINARY, os.X_OK)

    libraries = _libs_of(BINARY)
    print(f"[PLAT-001] ldd={sorted(libraries)}")
    assert "libc.so.6" in libraries, libraries
    assert libraries <= ALLOWED_LIBS, f"出现基线之外的动态库：{sorted(libraries - ALLOWED_LIBS)}"
    for forbidden in ("python", "ssl", "sqlite", "crypto", "ffi"):
        assert not any(forbidden in name.lower() for name in libraries), (forbidden, libraries)

    # 清空 PATH：不依赖任何系统包/外部命令也能跑出版本号。
    clean_env = {"PATH": "/nonexistent", "HOME": str(tmp_path)}
    version = subprocess.run(
        [str(BINARY), "--version"],
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert version.returncode == 0, version.stderr
    assert version.stdout.strip() == _RELEASE_VERSION

    config = _client_config(tmp_path)
    params = StdioServerParameters(
        command=str(BINARY),
        args=["mcp", "--config", str(config)],
        env=clean_env,
        cwd=str(ROOT),
    )
    with open(os.devnull, "w", encoding="utf-8") as errlog:
        async with (
            stdio_client(params, errlog=errlog) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            listed = await session.list_tools()
            call: CallToolResult = await session.call_tool("ljb_devices", {})

    names = {tool.name for tool in listed.tools}
    print(f"[PLAT-001] version={version.stdout.strip()} tools={len(names)}")
    assert len(names) == 17, names
    assert names == {tool.value for tool in ToolName}
    assert call.is_error is False, call


__all__ = ["test_plat_001"]
