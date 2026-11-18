"""P14-013：无显示环境时不加载 Qt，启动路径零 Qt 副作用。"""

from __future__ import annotations

import os
import subprocess
import sys


def test_headless_no_qt() -> None:
    env = os.environ.copy()
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)
    code = (
        "import sys\n"
        "import coglink.edge.__main__\n"
        "from coglink.edge.gui import has_display\n"
        "assert has_display() is False\n"
        "bad = sorted(m for m in sys.modules if m.split('.')[0] == 'PySide6')\n"
        "assert not bad, bad\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
