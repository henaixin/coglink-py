"""P5-PKG-08：产物真跑验证脚本 `tools/verify_packages.py` 的验收。

用 `tools/build.py` 组装出来的 **admin** 包跑通脚本的完整链路（admin 无二进制，
不需要 PyInstaller 与网络）：

- 解压 → `--check` → `--no-service` → `--verify` → 篡改 → 还原 → 连装两次；
- 报告必须是机器可读 JSON，每条结果带 `id` / `ok` / `detail`；
- 删掉包内一个文件后，脚本必须失败并点名该文件。
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
VERIFY = ROOT / "tools" / "verify_packages.py"


def _load_build_module() -> ModuleType:
    path = ROOT / "tools" / "build.py"
    spec = importlib.util.spec_from_file_location("coglink_tools_build_verify", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def build_module() -> ModuleType:
    return _load_build_module()


def run_verify(dist: Path, report: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(VERIFY),
            "--dist",
            str(dist),
            "--json",
            str(report),
            *args,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )


def remove_from_zip(archive: Path, member: str) -> None:
    """把 zip 里的一个成员删掉，模拟交付包缺文件。"""
    with zipfile.ZipFile(archive) as source:
        entries = [(info, source.read(info.filename)) for info in source.infolist()]
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as target:
        for info, payload in entries:
            if info.filename == member:
                continue
            target.writestr(info, payload)


def test_verify_admin_package_all_green(build_module: ModuleType, tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    package = build_module.assemble_package("admin", None, dist=dist)
    assert package.is_dir()
    assert (dist / f"{package.name}.zip").is_file()

    report = tmp_path / "report.json"
    result = run_verify(dist, report, "--only", "admin")
    assert result.returncode == 0, result.stdout + result.stderr

    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["ok"] is True
    assert payload["summary"]["failed"] == 0
    checks = payload["checks"]
    assert checks and all(set(item) >= {"id", "ok", "detail"} for item in checks)
    assert all(item["ok"] is True for item in checks)
    ids = {item["id"] for item in checks}
    assert {
        "admin.unpack",
        "admin.check",
        "admin.install",
        "admin.version",
        "admin.verify",
        "admin.tamper",
        "admin.reinstall",
        "admin.no_mcp",
    } <= ids


def test_verify_reports_missing_package_file(build_module: ModuleType, tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    package = build_module.assemble_package("admin", None, dist=dist)
    archive = dist / f"{package.name}.zip"
    remove_from_zip(archive, "connect/coglink-admin.json")

    report = tmp_path / "report.json"
    result = run_verify(dist, report, "--only", "admin")
    assert result.returncode != 0

    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["ok"] is False
    failed = [item for item in payload["checks"] if item["ok"] is False]
    assert failed, payload
    assert any("connect/coglink-admin.json" in item["detail"] for item in failed), failed
    assert "connect/coglink-admin.json" in result.stdout
