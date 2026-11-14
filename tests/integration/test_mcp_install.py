"""R5 / P5-PKG-04：client 安装器的 MCP 条目合并（`12` §7 / §10.3）。

这些用例跑的是真实的 `ops/packaging/install.sh`：包目录用 `tools/build.py` 组装，
`bin/coglink-client` 换成「转到当前解释器」的壳，MCP 合并逻辑本身仍是
`coglink.client` 的真实实现。所有目标配置都在临时 HOME 里，不碰用户环境。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_build_module() -> ModuleType:
    path = ROOT / "tools" / "build.py"
    spec = importlib.util.spec_from_file_location("coglink_tools_build_mcp", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def build_module() -> ModuleType:
    return _load_build_module()


@pytest.fixture()
def client_package(build_module: ModuleType, tmp_path: Path) -> Path:
    """组装 client 包，二进制壳转到当前解释器（真实 MCP 实现）。"""
    binary = tmp_path / "fake-coglink-client"
    binary.write_text(
        "#!/bin/sh\nexec " + str(Path(sys.executable)) + ' -m coglink.client "$@"\n',
        encoding="utf-8",
    )
    binary.chmod(0o755)
    return build_module.assemble_package("client", binary, dist=tmp_path / "dist")


def run_installer(
    package: Path,
    *args: str,
    home: Path,
    xdg_config: Path | None = None,
    xdg_state: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(xdg_config or (home / ".config")),
            "XDG_STATE_HOME": str(xdg_state or (home / ".local" / "state")),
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
        timeout=180,
    )


def receipt_of(stdout: str) -> dict[str, object]:
    marker = stdout.rfind("\n{")
    text = stdout[marker + 1 :] if marker >= 0 else stdout[stdout.find("{") :]
    assert text.startswith("{"), stdout
    return json.loads(text)


def write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def md5(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


def install_client(
    package: Path, home: Path, *extra: str
) -> tuple[subprocess.CompletedProcess[str], Path, dict[str, object]]:
    prefix = home / ".local" / "lib" / "coglink-client"
    result = run_installer(package, "--prefix", str(prefix), *extra, home=home)
    return result, prefix, receipt_of(result.stdout) if result.returncode == 0 else {}


def written_targets(receipt: dict[str, object]) -> list[dict[str, object]]:
    targets = receipt.get("targets")
    assert isinstance(targets, list)
    return [item for item in targets if isinstance(item, dict) and item.get("kind") == "written"]


# ---------------------------------------------------------------- MCPI-001


def test_mcpi_001_other_entries_are_preserved_byte_for_byte(
    client_package: Path, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    config = home / ".cursor" / "mcp.json"
    original = (
        "{\n"
        '  "theme": "dark",\n'
        '  "mcpServers": {\n'
        '    "other": {\n'
        '      "command": "/bin/true",\n'
        '      "args": ["--flag"]\n'
        "    },\n"
        '    "another": {"command": "/usr/bin/echo", "env": {"K": "V"}}\n'
        "  },\n"
        '  "window": {"zoom": 1.5}\n'
        "}\n"
    )
    config.parent.mkdir(parents=True)
    config.write_text(original, encoding="utf-8")

    result, _prefix, receipt = install_client(client_package, home)
    assert result.returncode == 0, result.stderr

    merged = config.read_text(encoding="utf-8")
    # 其它条目的原始文本（含缩进与换行）必须逐字节保留。
    assert '"other": {\n      "command": "/bin/true",\n      "args": ["--flag"]\n    }' in merged
    assert '"another": {"command": "/usr/bin/echo", "env": {"K": "V"}}' in merged
    assert '"theme": "dark"' in merged
    assert '"window": {"zoom": 1.5}' in merged
    parsed = json.loads(merged)
    assert parsed["mcpServers"]["other"]["command"] == "/bin/true"
    assert parsed["mcpServers"]["coglink"]["args"] == ["mcp"]
    assert written_targets(receipt)
    # 改前备份（`12` §7.4 规则 2）。
    backups = list(config.parent.glob("mcp.json.bak.*"))
    assert backups and backups[0].read_text(encoding="utf-8") == original
    # 文件权限 0600（规则 5）。
    assert stat.S_IMODE(config.stat().st_mode) == 0o600


# ---------------------------------------------------------------- MCPI-002


def test_mcpi_002_bad_json_is_refused_and_file_unchanged(
    client_package: Path, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    config = home / ".cursor" / "mcp.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"mcpServers": {"broken": }}\n', encoding="utf-8")
    before = md5(config)

    result, _prefix, _receipt = install_client(client_package, home)
    assert result.returncode != 0
    assert md5(config) == before
    assert not list(config.parent.glob("mcp.json.bak.*"))
    assert "JSON" in (result.stdout + result.stderr)


# ---------------------------------------------------------------- MCPI-003


def test_mcpi_003_targets_match_actual_written_paths(client_package: Path, tmp_path: Path) -> None:
    home = tmp_path / "home"
    configs = {
        "workbuddy": home / ".workbuddy" / "mcp.json",
        "claude-code": home / ".claude.json",
        "cursor": home / ".cursor" / "mcp.json",
        "pi": home / ".pi" / "agent" / "mcp.json",
    }
    for path in configs.values():
        write_json(path, {"mcpServers": {"keep": {"command": "/bin/true"}}})

    result, prefix, receipt = install_client(client_package, home)
    assert result.returncode == 0, result.stderr

    written = {str(item["client"]): item for item in written_targets(receipt)}
    assert set(written) == set(configs)
    for name, path in configs.items():
        target = written[name]
        assert Path(str(target["path"])) == path
        assert path.is_file()
        assert json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["coglink"]["command"] == (
            str(prefix / "bin" / "coglink-client")
        )
        assert json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["keep"]


# ---------------------------------------------------------------- MCPI-004


def test_mcpi_004_no_client_only_writes_share_and_manual_path(
    client_package: Path, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    result, prefix, receipt = install_client(client_package, home)
    assert result.returncode == 0, result.stderr

    share = prefix / "share" / "coglink" / "mcp"
    assert (share / "coglink.mcp.json").is_file()
    assert (share / "coglink.mcp.toml").is_file()
    assert (share / "targets.json").is_file()

    # 不新建任何用户级客户端配置目录。
    for relative in (".cursor", ".workbuddy", ".claude", ".claude.json", ".pi", ".trae"):
        assert not (home / relative).exists(), relative

    targets = receipt["targets"]
    assert isinstance(targets, list) and targets
    assert all(item["kind"] == "snippet" for item in targets)
    assert any(share.as_posix() in str(item.get("path", "")) for item in targets)
    actions = "\n".join(str(item) for item in receipt["next_actions"])
    assert str(share / "coglink.mcp.json") in actions


# ---------------------------------------------------------------- MCPI-005


def test_mcpi_005_trae_without_config_only_emits_snippet(
    client_package: Path, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    (home / ".trae").mkdir(parents=True)
    result, prefix, receipt = install_client(client_package, home)
    assert result.returncode == 0, result.stderr

    assert not (home / ".trae" / "mcp.json").exists()
    share = prefix / "share" / "coglink" / "mcp"
    snippet = share / "trae-work.snippet.json"
    assert snippet.is_file()
    payload = json.loads(snippet.read_text(encoding="utf-8"))
    assert payload["mcpServers"]["coglink"]["env"]["RUN_MCP_TIMEOUT_MS"] == "3600000"

    targets = receipt["targets"]
    assert isinstance(targets, list)
    trae = [item for item in targets if item.get("client") == "trae-work"]
    assert trae and trae[0]["kind"] == "snippet"
    actions = [str(item) for item in receipt["next_actions"]]
    assert len([item for item in actions if "步骤" in item or "Settings" in item]) >= 3


def test_mcpi_005_unknown_client_directory_is_snippet_only(
    client_package: Path, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    unknown = home / ".mysterytool" / "mcp.json"
    write_json(unknown, {"mcpServers": {"keep": {"command": "/bin/true"}}})
    before = md5(unknown)

    result, _prefix, receipt = install_client(client_package, home)
    assert result.returncode == 0, result.stderr
    assert md5(unknown) == before
    targets = receipt["targets"]
    assert isinstance(targets, list)
    assert targets and all(item["kind"] == "snippet" for item in targets)


# ---------------------------------------------------------------- MCPI-006


def test_mcpi_006_command_never_contains_spaces(client_package: Path, tmp_path: Path) -> None:
    home = tmp_path / "home"
    write_json(home / ".cursor" / "mcp.json", {"mcpServers": {}})
    prefix = tmp_path / "prefix with space"
    result = run_installer(client_package, "--prefix", str(prefix), home=home)
    assert result.returncode == 0, result.stderr
    receipt = receipt_of(result.stdout)

    written = written_targets(receipt)
    assert written
    commands = [str(item["command"]) for item in written]
    assert all(" " not in command for command in commands)
    assert "symlink" in json.dumps(receipt, ensure_ascii=False).lower() or (
        "软链接" in json.dumps(receipt, ensure_ascii=False)
    )
    config = json.loads((home / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
    command = config["mcpServers"]["coglink"]["command"]
    assert " " not in command
    assert Path(command).resolve() == prefix / "bin" / "coglink-client"


# ---------------------------------------------------------------- MCPI-007


def test_mcpi_007_next_actions_include_settings_switch(
    client_package: Path, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    write_json(home / ".cursor" / "mcp.json", {"mcpServers": {}})
    result, _prefix, receipt = install_client(client_package, home)
    assert result.returncode == 0, result.stderr
    actions = "\n".join(str(item) for item in receipt["next_actions"])
    assert "Settings > MCP 打开开关" in actions
