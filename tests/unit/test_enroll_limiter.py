"""`EnrollRateLimiter` 的滑动窗口行为（`10` TOK-010 的机制层）。

限流器本身没有 IO，用假时钟就能验「窗口到期后恢复」——这条不验，一个永不重置的计数器
和正确的限流器在 TOK-010 上表现完全一样，但前者会把设备永久挡在门外。
"""

from __future__ import annotations

import pytest

from coglink.center.forward.enroll import EnrollRateLimiter


def test_allows_up_to_limit_then_blocks() -> None:
    limiter = EnrollRateLimiter(limit=3, window_seconds=60.0, clock=lambda: 1000.0)

    assert limiter.check("ip:a") is None
    assert limiter.check("ip:a") is None
    assert limiter.check("ip:a") is None
    retry_after = limiter.check("ip:a")

    assert retry_after is not None
    assert 1 <= retry_after <= 60_000


def test_window_expiry_restores_capacity() -> None:
    now = {"t": 0.0}
    limiter = EnrollRateLimiter(limit=2, window_seconds=10.0, clock=lambda: now["t"])

    assert limiter.check("ip:a") is None
    assert limiter.check("ip:a") is None
    assert limiter.check("ip:a") is not None

    now["t"] = 10.1  # 两条记录都滑出窗口
    assert limiter.check("ip:a") is None, "窗口到期必须恢复，否则等于永久封禁"


def test_retry_after_shrinks_as_window_slides() -> None:
    now = {"t": 0.0}
    limiter = EnrollRateLimiter(limit=1, window_seconds=60.0, clock=lambda: now["t"])

    assert limiter.check("ip:a") is None
    first = limiter.check("ip:a")
    now["t"] = 30.0
    second = limiter.check("ip:a")

    assert first is not None and second is not None
    assert second < first, "越接近窗口末尾，建议退避时间应越短"


def test_dimensions_are_independent() -> None:
    """IP 与批次是两个维度：换个 IP 不能绕过批次限制，反之亦然。"""
    limiter = EnrollRateLimiter(limit=1, window_seconds=60.0, clock=lambda: 5.0)

    assert limiter.check("ip:a", "batch:x") is None
    assert limiter.check("ip:b", "batch:x") is not None, "同批次换 IP 仍应被拦"
    assert limiter.check("ip:a", "batch:y") is not None, "同 IP 换批次仍应被拦"


def test_blocked_attempt_is_not_counted() -> None:
    """被拒的请求不记账：否则客户端越重试、封得越久。"""
    now = {"t": 0.0}
    limiter = EnrollRateLimiter(limit=1, window_seconds=10.0, clock=lambda: now["t"])

    assert limiter.check("ip:a") is None
    assert limiter.check("ip:a") is not None
    assert limiter.check("ip:a") is not None
    now["t"] = 10.0  # 只滑出一次命中，若被拒的两次也记了账，这里仍然会被拦

    assert limiter.check("ip:a") is None


def test_many_distinct_keys_do_not_grow_without_bound() -> None:
    """大量一次性 IP 不应该把字典撑爆（只丢空桶，不丢还有命中的桶）。"""
    limiter = EnrollRateLimiter(limit=5, window_seconds=1.0, clock=lambda: 0.0)
    for index in range(1200):
        assert limiter.check(f"ip:{index}") is None

    assert len(limiter._hits) > 1024  # noqa: SLF001 - 这条用例就是验内部结构的回收
    # 走一次清扫：所有桶都已过了 1 秒窗口，应当被清空
    limiter._clock = lambda: 10.0  # noqa: SLF001
    assert limiter.check("ip:new") is None
    assert len(limiter._hits) < 100, f"清扫后仍残留 {len(limiter._hits)} 个桶"


@pytest.mark.parametrize("limit", [1, 100])
def test_retry_after_is_positive_integer(limit: int) -> None:
    limiter = EnrollRateLimiter(limit=limit, window_seconds=60.0, clock=lambda: 0.0)
    for _ in range(limit):
        assert limiter.check("ip:a") is None

    retry_after = limiter.check("ip:a")
    assert isinstance(retry_after, int)
    assert retry_after >= 1
