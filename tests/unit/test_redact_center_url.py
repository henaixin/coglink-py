"""Center URL display masking and scoped diagnostic redaction."""

import pytest

from coglink.common.redact import mask_center_url, mask_center_url_in_text

CENTER_URL_CASES = [
    ("", ""),
    (" \t", ""),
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
        "Failed wss://demo-user:demo-pass@CENTER.example.net:8443/ws?session=abc#f; "
        "center.example.net, https://center.example.net:8444/ and "
        "https://other-center.example.net:8443/ remain available"
    )
    masked = mask_center_url_in_text(text, "https://center.example.net:8443/api")
    assert masked == (
        "Failed wss://CE***.example.net:8443/ws; "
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
