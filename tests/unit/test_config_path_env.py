"""R6 返修：`COGLINK_CONFIG` 决定配置文件路径（安装器写入的 MCP env）。

安装器在 MCP 条目里写 `env: {COGLINK_CONFIG: <安装路径>/client.yaml}`，因此三个入口
都必须按同一优先级解析路径：**`--config` > `COGLINK_CONFIG` > 默认路径**。

- 显式参数永远优先：两者都给且不同时以 `--config` 为准；
- 环境变量只补「没有显式参数」的位置，不覆盖显式选择；
- 两者都没有才回落到各自文档里的默认落点。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coglink.center import __main__ as center_main_module
from coglink.center.__main__ import main as center_main
from coglink.client.__main__ import main as client_main
from coglink.common.config import resolve_config_path
from coglink.edge import bundled
from coglink.edge.__main__ import main as edge_main

# ------------------------------------------------------------------ 路径解析


def test_env_path_is_used_when_config_is_not_given(tmp_path: Path) -> None:
    default = tmp_path / "default.yaml"
    env_path = tmp_path / "installed" / "client.yaml"

    resolved = resolve_config_path(None, default, env={"COGLINK_CONFIG": str(env_path)})

    assert resolved == env_path


def test_explicit_config_wins_over_env(tmp_path: Path) -> None:
    explicit = tmp_path / "explicit.yaml"
    env_path = tmp_path / "installed" / "client.yaml"

    resolved = resolve_config_path(
        explicit, tmp_path / "default.yaml", env={"COGLINK_CONFIG": str(env_path)}
    )

    assert resolved == explicit


def test_blank_env_falls_back_to_default(tmp_path: Path) -> None:
    default = tmp_path / "default.yaml"

    assert resolve_config_path(None, default, env={"COGLINK_CONFIG": "  "}) == default
    assert resolve_config_path(None, default, env={}) == default


def test_env_path_expands_user(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("COGLINK_CONFIG", "~/.config/coglink/client.yaml")

    assert resolve_config_path(None, "~/.config/coglink/client.yaml") == (
        tmp_path / ".config" / "coglink" / "client.yaml"
    )


# ------------------------------------------------------------------ 三个入口


def _client_config(tmp_path: Path, *, client_id: str = "client-env") -> Path:
    base = tmp_path / client_id
    state = base / "state"
    workspace = base / "workspace"
    log = base / "log"
    for directory in (state, workspace, log):
        directory.mkdir(parents=True, exist_ok=True)
    raw = {
        "version": 1,
        "client": {"id": client_id, "name": client_id},
        "center": {
            "ws_url": "ws://127.0.0.1:1/ws/v1/client",
            "api_url": "http://127.0.0.1:1",
        },
        "credentials": {"token_store": "inline", "token": "test-token"},
        "knowledge": {
            "node_id": client_id,
            "workspace": workspace.as_posix(),
            "state_dir": state.as_posix(),
        },
        "logging": {"level": "error", "file": (log / "client.log").as_posix()},
    }
    path = base / "client.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def _edge_config(tmp_path: Path) -> Path:
    state = tmp_path / "state"
    log = tmp_path / "log"
    state.mkdir(parents=True, exist_ok=True)
    log.mkdir(parents=True, exist_ok=True)
    raw = {
        "version": 1,
        "agent": {"name": "edge-env", "state_dir": state.as_posix()},
        "center": {
            "ws_url": "ws://127.0.0.1:1/ws/v1/edge",
            "enroll_url": "http://127.0.0.1:1/api/v1/edge/enroll",
        },
        "logging": {"level": "error", "dir": log.as_posix()},
    }
    path = tmp_path / "edge.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def _center_config(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    log = tmp_path / "log"
    data.mkdir(parents=True, exist_ok=True)
    log.mkdir(parents=True, exist_ok=True)
    raw = {
        "version": 1,
        "server": {"public_url": "https://coglink.test"},
        "storage": {
            "admin_db": (data / "admin.db").as_posix(),
            "forward_db": (data / "forward.db").as_posix(),
            "knowledge_db": (data / "knowledge.db").as_posix(),
            "blob_dir": (data / "blobs").as_posix(),
        },
        "security": {"secret_key_file": (tmp_path / "secret_key").as_posix()},
        "logging": {"level": "error", "dir": log.as_posix()},
    }
    path = tmp_path / "center.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def test_client_entry_reads_env_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _client_config(tmp_path)
    monkeypatch.setenv("COGLINK_CONFIG", str(config))

    assert client_main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "配置：client-env" in out
    # 17 工具枚举必须真做：既不能写「未覆盖」，也不能只回显一个数字。
    assert "17 个工具" in out
    assert "未覆盖" not in out
    for name in ("ljb_call", "kb_search", "sync_status"):
        assert name in out


def test_client_entry_prefers_explicit_config_over_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    explicit = _client_config(tmp_path, client_id="client-explicit")
    monkeypatch.setenv("COGLINK_CONFIG", str(tmp_path / "does-not-exist.yaml"))

    assert client_main(["doctor", "--config", str(explicit)]) == 0
    assert "配置：client-explicit" in capsys.readouterr().out


def test_edge_entry_reads_env_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _edge_config(tmp_path)
    state_dir = Path(yaml.safe_load(config.read_text(encoding="utf-8"))["agent"]["state_dir"])
    (state_dir / "device.json").write_text(
        json.dumps(
            {
                "device_id": "dev-0123456789abcdef0123456789abcdef",
                "device_code": "7K2M-9QX4-RBDV",
                "device_secret": "device-secret-for-env-test",
                "center_url": "http://127.0.0.1:1",
                "enrolled_at": "2026-11-14T00:00:00.000Z",
            }
        ),
        encoding="utf-8",
    )
    (state_dir / "device.json").chmod(0o600)
    monkeypatch.setenv("COGLINK_EDGE_CONFIG", str(config))

    assert edge_main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["registered"] is True


@pytest.mark.parametrize("source", ["cli", "env"])
def test_unregistered_edge_status_without_embedded_config(
    source: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _edge_config(tmp_path)
    monkeypatch.setattr(bundled, "EMBEDDED_CONFIG", None)
    monkeypatch.delenv("COGLINK_EDGE_CONFIG", raising=False)
    args = ["status", "--json"]
    if source == "cli":
        args.extend(["--config", str(config)])
    else:
        monkeypatch.setenv("COGLINK_EDGE_CONFIG", str(config))

    assert edge_main(args) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "blocked"
    assert payload["registered"] is False
    assert payload["config_sha256"] == ""
    assert captured.err == ""


def test_center_entry_reads_env_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _center_config(tmp_path)
    monkeypatch.setenv("COGLINK_CONFIG", str(config))
    monkeypatch.setattr(center_main_module, "_read_password", lambda: "correct-horse-battery")

    assert center_main(["create-admin", "--username", "root"]) == 0
    assert "管理员已创建：root" in capsys.readouterr().out
