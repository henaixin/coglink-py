"""随包分发的 center 自签 CA：运行时自动并入信任链。

包内位置固定：`<包根>/certs/coglink-center-ca.crt`（与 `bin/` 同级）。
启动时把它追加到默认信任库，写成一份合并 bundle，再通过 `SSL_CERT_FILE` 交给
`ssl` / `httpx` / `websockets` —— 不需要用户改系统设置，也不要求管理员权限。
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - 仅用于类型注解
    import ssl
import sys
import tempfile
from pathlib import Path

CA_FILENAME = "coglink-center-ca.crt"
_ENV = "SSL_CERT_FILE"


def bundled_ca() -> Path | None:
    """找随包的 CA 文件；找不到返回 `None`。"""
    exe = Path(sys.argv[0]).resolve()
    roots = (exe.parent.parent, exe.parent, Path(__file__).resolve().parents[3])
    for root in roots:
        for candidate in (
            root / "certs" / CA_FILENAME,
            root / "ops" / "packaging" / "certs" / CA_FILENAME,
        ):
            if candidate.is_file():
                return candidate
    return None


def _default_bundle() -> str:
    """默认信任库的路径（任一可用即可）。"""
    import ssl

    for candidate in ssl.get_default_verify_paths():
        if candidate and Path(candidate).is_file():
            return candidate
    try:
        import certifi

        return certifi.where()
    except ModuleNotFoundError:
        return ""


def install_bundled_ca() -> Path | None:
    """永不抛异常：CA 只是锦上添花，不能因为信任库处理失败就让程序起不来
    （2026-11-21 Windows 构建实测到 `--version` 因此 exit=1）。"""
    try:
        return _install_bundled_ca()
    except Exception:  # noqa: BLE001 — 启动路径上的兜底，任何失败都退回系统默认信任库
        return None


def _install_bundled_ca() -> Path | None:
    """把随包 CA 并入信任链，返回合并后的 bundle 路径。

    幂等：`SSL_CERT_FILE` 已被外部设置时不覆盖（尊重用户显式配置）。
    """
    configured = os.environ.get(_ENV)
    if configured:
        return Path(configured)
    ca = bundled_ca()
    if ca is None:
        return None
    base = _default_bundle()
    parts = []
    if base:
        parts.append(Path(base).read_bytes())
    parts.append(ca.read_bytes())
    handle, name = tempfile.mkstemp(prefix="coglink-ca-", suffix=".pem")
    with os.fdopen(handle, "wb") as stream:
        stream.write(b"\n".join(parts))
    os.environ[_ENV] = name
    return Path(name)


def ssl_context_for(ws_url: str, tls_verify: bool) -> ssl.SSLContext | bool | None:
    """按 `ws_url` 的 scheme 决定要不要自带 `SSLContext`。

    - `ws://`：返回 `None`（websockets 不接受 `ws://` + `ssl=`）。
    - `wss://` + `tls_verify: true`：返回 `True`（建默认校验上下文；**不能返回 `None`**，
      否则新版 websockets 抛 `ssl=None is incompatible with a wss:// URI`）。
    - `wss://` + `tls_verify: false`：返回关闭校验的上下文。
    """
    import ssl

    if not ws_url.lower().startswith("wss://"):
        return None
    if tls_verify:
        return True
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


__all__ = ["CA_FILENAME", "bundled_ca", "install_bundled_ca", "ssl_context_for"]
