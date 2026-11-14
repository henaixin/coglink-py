"""P0-01：可安装空包的最小自检。"""

from __future__ import annotations


def test_package_importable() -> None:
    """包可导入并暴露版本号（`07` P0-01「可安装空包」）。"""
    import coglink

    assert coglink.__version__ == "1.0.0"


def test_subpackages_importable() -> None:
    """六个子包都可在不触发副作用的情况下导入。"""
    import coglink.center
    import coglink.client
    import coglink.common
    import coglink.edge
    import coglink.kb
    import coglink.protocol

    assert coglink.center.__name__ == "coglink.center"
    assert coglink.client.__name__ == "coglink.client"
    assert coglink.common.__name__ == "coglink.common"
    assert coglink.edge.__name__ == "coglink.edge"
    assert coglink.kb.__name__ == "coglink.kb"
    assert coglink.protocol.__name__ == "coglink.protocol"
