"""G-1：`tls_verify: false` 的 `SSLContext` 只在 `wss://` 下构造。

`websockets` 对 `ws://` 传 `ssl=` 会抛
`ValueError: ssl argument is incompatible with a ws:// URI`。本机联调用的就是
`ws://`，而 `tls_verify: false` 是自签证书场景的标准配置——两者一撞，进程直接崩在
`connect()`，连重连都轮不到。

这一组只验**判定**（给哪个 scheme 配什么 ssl），真实连接另见
`tests/integration/test_e2e_three_tier.py::test_e2e_6_ws_with_tls_verify_false_still_connects`。
"""

from __future__ import annotations

import ssl

from coglink.client.runtime import ssl_context_for

WS_CLIENT_URL = "ws://127.0.0.1:18181/ws/v1/client"
WSS_CLIENT_URL = "wss://center.example.test/ws/v1/client"


def test_ws_url_never_gets_an_ssl_context() -> None:
    """`ws://` 下无论 `tls_verify` 是什么，都不能把 ssl 传给 websockets。"""
    assert ssl_context_for(WS_CLIENT_URL, tls_verify=False) is None
    assert ssl_context_for(WS_CLIENT_URL, tls_verify=True) is None


def test_wss_url_with_tls_verify_true_uses_the_library_default() -> None:
    """默认不许关校验（`05` §二 末条）：返回 `True` 让库建默认校验上下文。

    **不能返回 `None`**：新版 `websockets` 对 `wss://` + 显式 `ssl=None` 会抛
    `ValueError: ssl=None is incompatible with a wss:// URI`（R15 实测）。
    """
    assert ssl_context_for(WSS_CLIENT_URL, tls_verify=True) is True


def test_wss_url_with_tls_verify_false_still_disables_verification() -> None:
    """`wss://` + `tls_verify: false`：真的关掉校验（自签证书要能连上）。

    两个开关都要显式关：只 `verify_mode = CERT_NONE` 而 `check_hostname` 仍为 True 时，
    `ssl` 会在握手阶段直接抛 `ValueError: check_hostname requires server_hostname`——
    这正是「关了等于没关」的典型写法。
    """
    context = ssl_context_for(WSS_CLIENT_URL, tls_verify=False)
    assert context is not None, "wss:// + tls_verify=false 必须自带上下文"
    assert context.verify_mode == ssl.CERT_NONE
    assert context.check_hostname is False
