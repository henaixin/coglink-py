"""Center URL display masking and scoped diagnostic redaction."""

import pytest

from coglink.common.redact import mask_center_url, mask_center_url_in_text

CENTER_URL_CASES = [
    ("", ""),
    (" \t", ""),
    ("10.1.2.3:8083", "10.***.***.3:8083"),
    ("https://10.1.2.3:8083", "https://10.***.***.3:8083"),
    ("172.19.11.152:8081", "172.***.***.152:8081"),
    ("http://172.19.11.152:8081/api", "http://172.***.***.152:8081/api"),
    ("coglink.example.com", "co***.example.com"),
    ("localhost:8081", "lo***:8081"),
    ("::1", "::***"),
    ("[2001:db8::1]:8080/api", "[2001:***]:8080/api"),
    ("https://[::1]:443/", "https://[::***]:443/"),
    ("http://demo-user:demo-pass@10.0.0.5:8080/x", "http://10.***.***.5:8080/x"),
    ("https://c.example.com/p?token=abc#f", "https://c***.example.com/p"),
    ("https://c.example.com/?private=abc", "https://c***.example.com/"),
]


@pytest.mark.parametrize(("url", "masked"), CENTER_URL_CASES)
def test_center_url_masking(url: str, masked: str) -> None:
    assert mask_center_url(url) == masked
    assert mask_center_url(masked) == masked


def test_center_url_masking_in_diagnostics() -> None:
    text = (
        'Failed "wss://demo-user:demo-pass@CENTER.example.net:8443/ws?session=abc#f"; '
        "center.example.net, https://center.example.net:8444/ and "
        "https://other-center.example.net:8443/ remain available"
    )
    masked = mask_center_url_in_text(text, "https://center.example.net:8443/api")
    assert masked == (
        'Failed "wss://CE***.example.net:8443/ws"; '
        "ce***.example.net, https://center.example.net:8444/ and "
        "https://other-center.example.net:8443/ remain available"
    )
    assert mask_center_url_in_text(masked, "https://center.example.net:8443/api") == masked


def test_center_ipv6_in_diagnostics() -> None:
    assert (
        mask_center_url_in_text(
            "connect [2001:db8::1]:443 or 2001:db8::1", "https://[2001:db8::1]:443/"
        )
        == "connect [2001:***]:443 or 2001:***"
    )


@pytest.mark.parametrize(
    ("center", "url", "display"),
    [
        ("http://center.example", "http://center.example:080/a", "http://ce***.example:080/a"),
        ("https://center.example:443", "wss://CENTER.example./a", "wss://CE***.example./a"),
        ("ws://center.example", "http://center.example:80/a", "http://ce***.example:80/a"),
        ("wss://center.example", "center.example:443/a", "ce***.example:443/a"),
        ("https://center.example", "http://center.example/a", "http://center.example/a"),
        (
            "https://center.example",
            "https://center.example:8443/a",
            "https://center.example:8443/a",
        ),
        ("https://[2001:db8::1]", "https://[2001:0db8:0:0::1]:443/", "https://[2001:***]:443/"),
    ],
)
def test_center_matching_uses_normalized_host_and_effective_port(
    center: str, url: str, display: str
) -> None:
    assert mask_center_url_in_text(f'failed at "{url}"', center) == f'failed at "{display}"'


def test_center_diagnostic_removes_entire_query_and_fragment() -> None:
    text = (
        'failed at "https://center.example/a,b;c(d)?key=first,second;third(4)!\'five#six,seven" '
        'while "https://other.example/?keep=yes,no" is reachable'
    )
    assert mask_center_url_in_text(text, "https://center.example") == (
        'failed at "https://ce***.example/a,b;c(d)" '
        'while "https://other.example/?keep=yes,no" is reachable'
    )


def test_center_diagnostic_preserves_single_quotes_around_url() -> None:
    assert (
        mask_center_url_in_text(
            "failed at 'https://center.example/a?key=first,second'", "https://center.example"
        )
        == "failed at 'https://ce***.example/a'"
    )


def test_center_ip_masks_second_and_third_octets_in_diagnostics() -> None:
    """CORE-78：诊断文本里的 center IP 与展示口径一致，只留首尾两段。"""
    text = "无法连接 center：https://10.1.2.3:8083/enroll 失败"
    assert mask_center_url_in_text(text, "https://10.1.2.3:8083") == (
        "无法连接 center：https://10.***.***.3:8083/enroll 失败"
    )


def test_center_ipv6_masking_keeps_literal_shape() -> None:
    """CORE-78：IPv6 掩码后仍是合括号的合法字面量，不压缩、不丢段。"""
    assert mask_center_url("https://[2001:db8::1]:8083") == "https://[2001:***]:8083"
    assert mask_center_url("[::1]:8083") == "[::***]:8083"
