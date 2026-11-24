"""R5-P5 §2 的 EDGE-001/012：产物在剥离 Python 的环境可启动，三类现场错误可判。

- EDGE-001：`ldd` 不出现 libpython，`env -i PATH=/usr/bin <binary> --version` 正常。
  本机无法真的卸载系统 Python，「目标机确实没装 Python」留真机；这里证明产物不依赖它。
- EDGE-012：非 root（目标目录不可写）、无 systemd（`--no-service`）、center 不可达
  三条同时出现时，各自给出登记过的错误码 / `next_action`，且都不向用户索取 token。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from coglink.common.config import EdgeConfig

ROOT = Path(__file__).resolve().parents[2]
EDGE_BINARY = ROOT / "dist" / "coglink-edge"
#: 编译期只认 `ops/packaging/edge.yaml`；测试内置的那枚就从这份 yaml 读，
#: 保证「二进制里内嵌的」与「center 库里登记的」是同一个值。
EDGE_TOKEN = str(
    yaml.safe_load((ROOT / "ops" / "packaging" / "edge.yaml").read_text(encoding="utf-8"))[
        "tokens"
    ]["edge_token"]
)


def _release_version() -> str:
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[2]
    return str(yaml.safe_load((root / "release-v1.yaml").read_text(encoding="utf-8"))["version"])


_RELEASE_VERSION = _release_version()


def _load_build_module():
    import importlib.util
    from types import ModuleType

    path = ROOT / "tools" / "build.py"
    spec = importlib.util.spec_from_file_location("coglink_tools_build_edge_binary", path)
    assert spec is not None and spec.loader is not None
    module: ModuleType = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def build_module():
    return _load_build_module()


@pytest.fixture(scope="module")
def edge_binary() -> Path:
    """真实 onefile 产物；CI 里没有 dist 时按同一入口补一次构建。"""
    if EDGE_BINARY.is_file():
        return EDGE_BINARY
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tools" / "build.py"),
            "--only",
            "edge",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert EDGE_BINARY.is_file()
    return EDGE_BINARY


def base_env(home: Path, *, resource_root: Path | None = None) -> dict[str, str]:
    env = {
        "HOME": str(home),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TMPDIR": str(home.parent / "tmp"),
        "NO_PROXY": "*",
        "no_proxy": "*",
    }
    Path(env["TMPDIR"]).mkdir(parents=True, exist_ok=True)
    if resource_root is not None:
        env["COGLINK_RESOURCE_ROOT"] = str(resource_root)
    return env


def write_edge_config(tmp_path: Path, home: Path, base: str) -> tuple[Path, EdgeConfig]:
    data = {
        "version": 1,
        "agent": {
            "name": "edge-r5-edge-012",
            "state_dir": (home / ".local" / "state" / "coglink-edge").as_posix(),
        },
        "center": {
            "ws_url": f"{base.replace('http://', 'ws://')}/ws/v1/edge",
            "enroll_url": f"{base}/api/v1/edge/enroll",
            "tls_verify": False,
        },
        "logging": {"dir": (tmp_path / "edge-log").as_posix()},
        "tokens": {"edge_token": EDGE_TOKEN},
    }
    config = EdgeConfig.model_validate(data)
    path = home / ".config" / "coglink-edge" / "edge.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    # 同上：SecretStr 不能经 model_dump 回写，否则令牌变成掩码。
    path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path, config


def write_bundle(tmp_path: Path) -> Path:
    bundle = tmp_path / "bundle"
    bundle.mkdir(exist_ok=True)
    (bundle / "edge_token.txt").write_text(EDGE_TOKEN, encoding="utf-8")
    return bundle


def run_installer(
    package: Path, home: Path, *, prefix: Path, resource_root: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(package / "install.sh"), "--no-service", "--prefix", str(prefix)],
        cwd=package,
        env=base_env(home, resource_root=resource_root),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )


def run_edge(
    binary: Path, home: Path, *args: str, resource_root: Path, timeout: float = 30.0
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(binary), *args],
        env=base_env(home, resource_root=resource_root),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def receipt_of(stdout: str) -> dict[str, object]:
    marker = stdout.rfind("\n{")
    text = stdout[marker + 1 :] if marker >= 0 else stdout[stdout.find("{") :]
    assert text.startswith("{"), stdout
    return json.loads(text)


def test_edge_001(edge_binary: Path) -> None:
    """EDGE-001：产物不链接 libpython，剥离环境变量后仍能启动。"""
    ldd = subprocess.run(["ldd", str(edge_binary)], capture_output=True, text=True, timeout=30)
    assert ldd.returncode == 0, ldd.stderr
    libraries = (ldd.stdout + ldd.stderr).lower()
    assert "libpython" not in libraries, ldd.stdout
    assert "python3" not in libraries, ldd.stdout

    version = subprocess.run(
        ["env", "-i", "PATH=/usr/bin", str(edge_binary), "--version"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert version.returncode == 0, version.stderr
    assert version.stdout.strip() == _RELEASE_VERSION


def test_edge_012(edge_binary: Path, build_module, tmp_path: Path) -> None:
    """EDGE-012：非 root 不可写、无 systemd、center 不可达三错各自可判，且不索要 token。"""
    package = build_module.assemble_package("edge", edge_binary, dist=tmp_path / "dist")
    home = tmp_path / "home"
    outputs: list[str] = []

    # 1. 非 root + 目标目录不可写：E_EDGE_PERM + rerun_as_root。
    if os.geteuid() != 0:
        blocked = tmp_path / "blocked"
        blocked.mkdir()
        blocked.chmod(0o555)
        try:
            denied = run_installer(package, home, prefix=blocked / "pkg")
        finally:
            blocked.chmod(0o755)
        assert denied.returncode == 2, denied.stdout + denied.stderr
        assert "E_EDGE_PERM" in denied.stderr
        assert "next_action=rerun_as_root" in denied.stderr
        outputs.append(denied.stdout + denied.stderr)
    else:
        pytest.skip("root 环境无法复现「非 root + 目标目录不可写」")

    # 2. 无 systemd：--no-service 只装文件，回执明确说明服务未安装。
    prefix = tmp_path / "install"
    installed = run_installer(package, home, prefix=prefix)
    assert installed.returncode == 0, installed.stderr
    receipt = receipt_of(installed.stdout)
    assert receipt["service"]["installed"] is False
    warnings = " ".join(str(item) for item in receipt["warnings"])
    assert "--no-service" in warnings or "systemd" in warnings
    outputs.append(installed.stdout + installed.stderr)

    # 3. center 不可达：E_EDGE_NET + open_outbound。
    config_path, _ = write_edge_config(tmp_path, home, "http://127.0.0.1:1")
    enroll = run_edge(
        edge_binary,
        home,
        "enroll",
        "--config",
        str(config_path),
        "--json",
        resource_root=write_bundle(tmp_path),
        timeout=30.0,
    )
    assert enroll.returncode == 1, enroll.stdout + enroll.stderr
    payload = json.loads(enroll.stdout)
    assert payload["status"] == "blocked"
    assert payload["error"]["code"] == "E_EDGE_NET"
    assert payload["next_action"] == "open_outbound"
    outputs.append(enroll.stdout + enroll.stderr)

    combined = "\n".join(outputs)
    assert EDGE_TOKEN not in combined
    for phrase in ("--token", "请提供", "请输入", "输入令牌", "提供令牌"):
        assert phrase not in combined, f"三错场景向用户索取 token：{phrase!r}\n{combined}"
