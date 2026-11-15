"""P6-07：`install.sh --rollback` 的版本目录行为。

用组装好的包目录 + 假 onefile 二进制跑真实安装器，不依赖 PyInstaller，也不联网：

- 首次安装建 `versions/<version>/` 与 `current`，`previous` 不存在；
- 升级后 `current` 指向新版本、`previous` 指向旧版本，回执 `rollback_available=true`；
- 重装同一版本不产生重复目录；
- `--rollback` 把 `current` 切回旧版本并输出切换后的版本；
- 没有 `previous` 时明确报错。
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

from tools import assemble as assemble_mod
from tools import release_common as rc

ROOT = Path(__file__).resolve().parents[2]
FAKE_BINARY = '#!/bin/sh\nif [ "$1" = "--version" ]; then echo 1.0.0; exit 0; fi\nexit 0\n'


def run_installer(
    package: Path, *args: str, home: Path | None = None
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(home or (package.parent / "home")),
            "XDG_CONFIG_HOME": "",
            "XDG_STATE_HOME": "",
            "http_proxy": "http://127.0.0.1:1",
            "https_proxy": "http://127.0.0.1:1",
            "HTTP_PROXY": "http://127.0.0.1:1",
            "HTTPS_PROXY": "http://127.0.0.1:1",
        }
    )
    return subprocess.run(
        ["sh", str(package / "install.sh"), *args],
        cwd=package,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def receipt_of(stdout: str) -> dict[str, object]:
    marker = stdout.rfind("\n{")
    text = stdout[marker + 1 :] if marker >= 0 else stdout[stdout.find("{") :]
    assert text.startswith("{"), stdout
    return json.loads(text)


def make_version_package(tmp_path: Path, version: str) -> Path:
    """装配一个指定版本的 edge 包（用假二进制，不跑 PyInstaller）。"""
    binary = tmp_path / f"fake-edge-{version}"
    binary.write_text(FAKE_BINARY, encoding="utf-8")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    release = rc.load_release()
    versioned = rc.Release(version=version, packs=release.packs)
    return assemble_mod.assemble_pack(
        "edge",
        binary=binary,
        output_root=tmp_path / f"packs-{version}",
        release=versioned,
    )


def versions_in(prefix: Path) -> list[str]:
    root = prefix / "versions"
    return sorted(path.name for path in root.iterdir() if path.is_dir())


def test_rollback_switches_to_previous_version(tmp_path: Path) -> None:
    v1 = make_version_package(tmp_path, "1.0.0")
    v2 = make_version_package(tmp_path, "2.0.0")
    prefix = tmp_path / "install"
    home = tmp_path / "home"

    first = run_installer(v1, "--no-service", "--prefix", str(prefix), home=home)
    assert first.returncode == 0, first.stderr
    receipt = receipt_of(first.stdout)
    assert receipt["version"] == "1.0.0"
    assert receipt["rollback_available"] is False
    assert (prefix / "versions" / "1.0.0").is_dir()
    assert os.readlink(prefix / "current") == "versions/1.0.0"
    assert not (prefix / "previous").exists()

    second = run_installer(v2, "--no-service", "--prefix", str(prefix), home=home)
    assert second.returncode == 0, second.stderr
    receipt = receipt_of(second.stdout)
    assert receipt["version"] == "2.0.0"
    assert receipt["rollback_available"] is True
    assert os.readlink(prefix / "current") == "versions/2.0.0"
    assert os.readlink(prefix / "previous") == "versions/1.0.0"

    # 重装同一版本：versions/ 不得多出目录，previous 也不得被改写。
    again = run_installer(v2, "--no-service", "--prefix", str(prefix), home=home)
    assert again.returncode == 0, again.stderr
    assert versions_in(prefix) == ["1.0.0", "2.0.0"]
    assert os.readlink(prefix / "previous") == "versions/1.0.0"

    rollback = run_installer(v2, "--rollback", "--prefix", str(prefix), home=home)
    assert rollback.returncode == 0, rollback.stderr
    receipt = receipt_of(rollback.stdout)
    assert receipt["result"] == "rolled_back"
    assert receipt["version"] == "1.0.0"
    assert os.readlink(prefix / "current") == "versions/1.0.0"
    assert os.readlink(prefix / "previous") == "versions/2.0.0"
    install_json = json.loads((prefix / "install.json").read_text(encoding="utf-8"))
    assert install_json["version"] == "1.0.0"


def test_rollback_without_previous_errors(tmp_path: Path) -> None:
    v1 = make_version_package(tmp_path, "1.0.0")
    prefix = tmp_path / "install"

    installed = run_installer(v1, "--no-service", "--prefix", str(prefix))
    assert installed.returncode == 0, installed.stderr

    rollback = run_installer(v1, "--rollback", "--prefix", str(prefix))
    assert rollback.returncode != 0
    assert "没有可回滚的上一版本" in (rollback.stdout + rollback.stderr)
