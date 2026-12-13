"""Center 自签 CA 的加载与 TLS 上下文构造。

包内位置固定：`<包根>/certs/coglink-center-ca.crt`（与 `bin/` 同级）。
启动时把它追加到默认信任库，写成一份合并 bundle，再通过 `SSL_CERT_FILE` 交给
`ssl` / `httpx` / `websockets` —— 不需要用户改系统设置，也不要求管理员权限。

除随包 CA 外，v2 `client.yaml` 还允许在 `center.ca_pem` 内联同一份 CA。内联值
必须显式加载，不能依赖启动时的 `SSL_CERT_FILE`，否则配置文件与进程环境的信任
链会各说各话。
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


def install_bundled_ca(*, directory: Path | None = None) -> Path | None:
    """永不抛异常：CA 只是锦上添花，不能因为信任库处理失败就让程序起不来
    （2026-11-21 Windows 构建实测到 `--version` 因此 exit=1）。"""
    try:
        return _install_bundled_ca(directory=directory)
    except Exception:  # noqa: BLE001 — 启动路径上的兜底，任何失败都退回系统默认信任库
        return None


def _install_bundled_ca(*, directory: Path | None = None) -> Path | None:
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
    if directory is not None:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle, name = tempfile.mkstemp(prefix="coglink-ca-", suffix=".pem", dir=directory)
    with os.fdopen(handle, "wb") as stream:
        stream.write(b"\n".join(parts))
    os.environ[_ENV] = name
    return Path(name)


def _load_inline_ca(context: ssl.SSLContext, ca_pem: str) -> None:
    """把内联 PEM CA 加入 `context`；非法输入必须显式失败。"""
    import ssl

    if not isinstance(ca_pem, str) or not ca_pem.strip():
        raise ValueError("center.ca_pem 必须是非空 PEM 字符串")
    try:
        context.load_verify_locations(cadata=ca_pem)
    except (ssl.SSLError, ValueError) as exc:
        detail = str(exc).strip()
        suffix = f"（{detail}）" if detail else ""
        raise ValueError(f"center.ca_pem 不是合法的 PEM CA 证书{suffix}") from exc


def validate_ca_pem(ca_pem: str) -> str:
    """校验内联 PEM CA；返回原值，错误信息不回显证书内容。"""
    import ssl

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    _load_inline_ca(context, ca_pem)
    return ca_pem


def inline_ca_context(ca_pem: str) -> ssl.SSLContext:
    """构造校验上下文：系统信任库 + `ca_pem` 内联 CA。"""
    import ssl

    context = ssl.create_default_context()
    _load_inline_ca(context, ca_pem)
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return context


def https_verify_for(tls_verify: bool, ca_pem: str | None) -> ssl.SSLContext | bool:
    """`httpx` 的 `verify=` 取值。

    - `tls_verify=false` → `False`（保持现有自签/内网关闭校验的行为）；
    - 未提供 `ca_pem` → `True`（保持系统默认信任库）；
    - 提供 `ca_pem` → 带内联 CA 的校验上下文；非法 CA 直接抛错，不静默回退。
    """
    if not tls_verify:
        return False
    if ca_pem is None:
        return True
    return inline_ca_context(ca_pem)


def ssl_context_for(
    ws_url: str, tls_verify: bool, ca_pem: str | None = None
) -> ssl.SSLContext | bool | None:
    """按 `ws_url` 的 scheme 决定要不要自带 `SSLContext`。

    - `ws://`：返回 `None`（websockets 不接受 `ws://` + `ssl=`）。
    - `wss://` + `tls_verify: true`：没有 `ca_pem` 时返回 `True`（建默认校验上下文；
      **不能返回 `None`**，否则新版 websockets 抛
      `ssl=None is incompatible with a wss:// URI`）；有 `ca_pem` 时返回已加载内联
      CA 的校验上下文。
    - `wss://` + `tls_verify: false`：返回关闭校验的上下文。
    """
    import ssl

    if not ws_url.lower().startswith("wss://"):
        return None
    if tls_verify:
        return https_verify_for(True, ca_pem)
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


__all__ = [
    "CA_FILENAME",
    "bundled_ca",
    "https_verify_for",
    "inline_ca_context",
    "install_bundled_ca",
    "ssl_context_for",
    "validate_ca_pem",
]
