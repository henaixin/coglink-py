"""跨端共享的硬性上限（R30）。

`BUNDLED_TOKEN_MAX_USES` 是内嵌 edge 登记令牌的可用次数上限。它必须两处同源，
否则口径会漂：

- `center.tokens_sync` 把 `center.yaml` 里的内嵌令牌写进 `edge_enroll_token`；
- `center.admin.enroll_tokens.DEFAULT_MAX_USES` 是签发新批次时的默认额度。

只放「必须同源」的常量；与具体端点无关的阈值不要往这里堆。
"""

from __future__ import annotations

#: R30：内嵌登记令牌最多登记 5000 台设备（一码共用，额度用尽即拒绝）。
BUNDLED_TOKEN_MAX_USES = 5000

__all__ = ["BUNDLED_TOKEN_MAX_USES"]
