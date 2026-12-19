"""edge `status` / `doctor` 的 `--json` 契约（P5-PKG-06，`12` §4.2 / §4.6 / §4.7）。

三条硬要求：

1. `status` 只给掩码后的 `device_code`，**任何输出都不出现 `device_secret`**；
2. `doctor` 逐项检查：`device.json` 存在且 0600、能连 center、能注册；
   注册失败只报（`status=blocked` + `next_action`），命令本身不抛、不非零退出；
3. 输出是稳定 JSON，测试直接 `json.loads` 断言字段，不匹配散文。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from coglink.common.config import EdgeConfig
from coglink.edge import __main__ as edge_entry
from coglink.edge import commands, ssh_fetch, ssh_resolve
from coglink.edge.__main__ import build_registry, capabilities
from coglink.edge.__main__ import main as edge_main
from coglink.edge.state import write_runtime

DEVICE_SECRET = "device-secret-must-never-leak"
DEVICE_CODE = "7K2M-9QX4-RBDV"
DEVICE_ID = "dev-0123456789abcdef0123456789abcdef"


@pytest.fixture(autouse=True)
def _embedded_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`status` 会读内嵌配置指纹；用临时文件替代 clean clone 里不存在的构建期配置。"""
    embedded = tmp_path / "embedded-edge.yaml"
    embedded.write_text("version: 1\n", encoding="utf-8")
    monkeypatch.setattr(edge_entry, "embedded_config_path", lambda: embedded)
    monkeypatch.setattr(ssh_resolve, "candidates", lambda **kwargs: [])


def write_edge_config(tmp_path: Path, *, ws_url: str, enroll_url: str) -> tuple[Path, EdgeConfig]:
    config = EdgeConfig.model_validate(
        {
            "version": 1,
            "agent": {
                # 显示名故意与 device_id 不同：任何地方把 name 当身份都会在集成用例里红。
                "name": "显示名-不是身份",
                "state_dir": (tmp_path / "state").as_posix(),
            },
            "center": {"ws_url": ws_url, "enroll_url": enroll_url},
            "logging": {"dir": (tmp_path / "log").as_posix()},
        }
    )
    path = tmp_path / "edge.yaml"
    path.write_text(
        yaml.safe_dump(config.model_dump(mode="json"), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path, config


def write_device(state_dir: Path, *, mode: int = 0o600) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "device.json"
    path.write_text(
        json.dumps(
            {
                "device_id": DEVICE_ID,
                "device_code": DEVICE_CODE,
                "device_secret": DEVICE_SECRET,
                "center_url": "http://127.0.0.1:1",
                "enrolled_at": "2026-11-14T00:00:00.000Z",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    path.chmod(mode)
    return path


def load_json(stdout: str) -> dict[str, object]:
    payload = json.loads(stdout)
    assert isinstance(payload, dict)
    return payload


def test_status_masks_device_code_and_never_prints_secret(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, config = write_edge_config(
        tmp_path,
        ws_url="ws://127.0.0.1:1/ws/v1/edge",
        enroll_url="http://127.0.0.1:1/api/v1/edge/enroll",
    )
    write_device(Path(config.agent.state_dir))

    assert edge_main(["status", "--config", str(config_path), "--json"]) == 0
    captured = capsys.readouterr()
    payload = load_json(captured.out)

    assert payload["registered"] is True
    assert payload["device_code"] == "7K2M-****-****"
    assert payload["connection"] == "unknown"
    assert payload["last_error"] is None
    assert payload["version"]
    assert DEVICE_SECRET not in captured.out + captured.err
    assert DEVICE_ID not in captured.out
    assert "device_secret" not in captured.out


def test_status_reports_runtime_connection_and_last_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, config = write_edge_config(
        tmp_path,
        ws_url="ws://127.0.0.1:1/ws/v1/edge",
        enroll_url="http://127.0.0.1:1/api/v1/edge/enroll",
    )
    state_dir = Path(config.agent.state_dir)
    write_device(state_dir)
    (state_dir / "runtime.json").write_text(
        json.dumps(
            {
                "connection": "disconnected",
                "last_error": "connection refused",
                "updated_at": "2026-11-14T00:00:01.000Z",
            }
        ),
        encoding="utf-8",
    )

    assert edge_main(["status", "--config", str(config_path), "--json"]) == 0
    payload = load_json(capsys.readouterr().out)
    assert payload["connection"] == "disconnected"
    assert payload["last_error"] == "connection refused"
    assert payload["status"] == "degraded"
    assert DEVICE_SECRET not in json.dumps(payload, ensure_ascii=False)


def test_status_without_device_file_is_blocked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, _ = write_edge_config(
        tmp_path,
        ws_url="ws://127.0.0.1:1/ws/v1/edge",
        enroll_url="http://127.0.0.1:1/api/v1/edge/enroll",
    )

    assert edge_main(["status", "--config", str(config_path), "--json"]) == 0
    payload = load_json(capsys.readouterr().out)
    assert payload["status"] == "blocked"
    assert payload["registered"] is False
    assert payload["device_code"] is None
    assert payload["next_action"] == "run_enroll"


def test_doctor_reports_unreachable_center_without_failing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, config = write_edge_config(
        tmp_path,
        ws_url="ws://127.0.0.1:1/ws/v1/edge",
        enroll_url="http://127.0.0.1:1/api/v1/edge/enroll",
    )
    write_device(Path(config.agent.state_dir))

    # 注册失败只报不退出：退出码必须是 0，结论放在 status/checks 里。
    assert edge_main(["doctor", "--config", str(config_path), "--json"]) == 0
    captured = capsys.readouterr()
    payload = load_json(captured.out)

    assert payload["status"] == "blocked"
    assert payload["next_action"] == "open_outbound"
    checks = {str(item["id"]): item for item in payload["checks"]}  # type: ignore[union-attr]
    assert set(checks) == {"device_file", "outbound_center", "registered", "ssh_client"}
    assert checks["device_file"]["ok"] is True
    assert checks["outbound_center"]["ok"] is False
    assert checks["registered"]["ok"] is False
    assert DEVICE_SECRET not in captured.out + captured.err


def test_doctor_flags_device_file_permissions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, config = write_edge_config(
        tmp_path,
        ws_url="ws://127.0.0.1:1/ws/v1/edge",
        enroll_url="http://127.0.0.1:1/api/v1/edge/enroll",
    )
    write_device(Path(config.agent.state_dir), mode=0o644)

    assert edge_main(["doctor", "--config", str(config_path), "--json"]) == 0
    payload = load_json(capsys.readouterr().out)
    checks = {str(item["id"]): item for item in payload["checks"]}  # type: ignore[union-attr]
    assert checks["device_file"]["ok"] is False
    assert checks["device_file"]["mode"] == "0644"
    assert payload["status"] == "blocked"
    assert payload["next_action"] == "run_enroll"


def test_capabilities_match_registry() -> None:
    """P10-017：注册表里的每个 action 都必须出现在 capabilities 里，不能少报。"""
    registry_actions = set(build_registry().actions())
    reported = capabilities()

    # 双向相等：既不能少报，也不能多报；先滤掉 os=/arch=/agent_version= 这类 k=v。
    reported_actions = {item for item in reported if "=" not in item}
    assert reported_actions == registry_actions
    assert {"crip_call", "crip_scan"} <= registry_actions
    assert any(item.startswith("os=") for item in reported)
    assert any(item.startswith("arch=") for item in reported)
    assert any(item.startswith("agent_version=") for item in reported)


@pytest.mark.parametrize("fix", [False, True])
def test_missing_ssh_does_not_change_registration_verdict(tmp_path, monkeypatch, capsys, fix):
    config_path, config = write_edge_config(
        tmp_path,
        ws_url="ws://example.test/ws/v1/edge",
        enroll_url="http://example.test/api/v1/edge/enroll",
    )
    state_dir = Path(config.agent.state_dir)
    write_device(state_dir)
    write_runtime(state_dir, connection="connected", last_error=None)
    monkeypatch.setattr(
        commands, "_check_outbound", lambda *args: {"id": "outbound_center", "ok": True}
    )
    monkeypatch.setattr(
        commands, "_check_registered", lambda *a, **kw: {"id": "registered", "ok": True}
    )
    monkeypatch.setattr(ssh_resolve, "IS_WINDOWS", False)
    args = ["doctor", "--config", str(config_path), "--json"]
    assert edge_main(args + (["--fix-ssh"] if fix else [])) == int(fix)
    payload = load_json(capsys.readouterr().out)
    assert payload["status"] == "ok" and payload["next_action"] is None
    ssh = next(item for item in payload["checks"] if item["id"] == "ssh_client")
    assert not ssh["ok"] and not ssh["askpass"]
    assert "askpass=missing" not in "\n".join(commands._ssh_check_lines(ssh))
    assert ssh["source"] == "none" and "doctor --fix-ssh" in ssh["fix_command"]
    assert edge_main(["status", "--config", str(config_path), "--json"]) == 0
    assert load_json(capsys.readouterr().out)["status"] == "ok"


def test_fix_ssh_dispatches_download_and_reports_new_client(tmp_path, monkeypatch, capsys):
    config_path, config = write_edge_config(
        tmp_path,
        ws_url="ws://example.test/ws/v1/edge",
        enroll_url="http://example.test/api/v1/edge/enroll",
    )
    cache = ssh_resolve.cache_root_for(config.agent.state_dir)
    candidate = ssh_resolve.Candidate(cache / ssh_fetch.CACHE_NAME / "ssh.exe", "cache")
    options = []
    calls = []
    monkeypatch.setattr(ssh_resolve, "IS_WINDOWS", True)
    monkeypatch.setattr(ssh_resolve, "askpass_for", lambda *a: None)
    monkeypatch.setattr(ssh_resolve, "candidates", lambda **kwargs: options)
    monkeypatch.setattr(
        ssh_resolve,
        "probe",
        lambda path: ssh_resolve.SshProbe(True, (10, 4), "OpenSSH_for_Windows_10.4p1, LibreSSL"),
    )
    monkeypatch.setattr(
        commands, "_check_outbound", lambda *args: {"id": "outbound_center", "ok": False}
    )

    async def fetch(root, *, budget, refresh, helpers):
        assert helpers == [ssh_resolve.exe_dir() / "ssh" / "coglink-askpass.exe"]
        calls.append((root, budget, refresh))
        options.append(candidate)
        return ssh_fetch.FetchResult(
            True, path=candidate.path, source="https://mirror.example/test"
        )

    monkeypatch.setattr(ssh_fetch, "fetch", fetch)
    assert edge_main(["doctor", "--config", str(config_path), "--json", "--fix-ssh"]) == 0
    assert calls == [(cache, 120, False)]
    payload = load_json(capsys.readouterr().out)
    ssh = next(item for item in payload["checks"] if item["id"] == "ssh_client")
    assert ssh["ok"] and ssh["source"] == "cache" and not ssh["askpass"]
    assert ssh["version"] == "OpenSSH_for_Windows_10.4p1"
    assert ssh["path"] == str(candidate.path)
    assert ssh["repair"]["source"] == "https://mirror.example/test"
    assert ssh["repair"]["path"] == str(candidate.path)
    assert ssh["repair"]["duration_ms"] >= 0


@pytest.mark.parametrize("condition", ["missing", "resolved", "override", "disabled", "posix"])
async def test_startup_prefetch_runs_in_background_once(tmp_path, monkeypatch, condition):
    _, config = write_edge_config(
        tmp_path,
        ws_url="ws://example.test/ws/v1/edge",
        enroll_url="http://example.test/api/v1/edge/enroll",
    )
    cache = ssh_resolve.cache_root_for(config.agent.state_dir)
    monkeypatch.setattr(edge_entry, "_ssh_prefetch_started", False)
    monkeypatch.setattr(ssh_resolve, "IS_WINDOWS", condition != "posix")
    monkeypatch.delenv(ssh_resolve.SSH_BINARY_ENV, raising=False)
    monkeypatch.delenv("COGLINK_SSH_PREFETCH", raising=False)
    if condition == "override":
        monkeypatch.setenv(ssh_resolve.SSH_BINARY_ENV, "")
    if condition == "disabled":
        monkeypatch.setenv("COGLINK_SSH_PREFETCH", "  OfF  ")
    if condition == "resolved":
        candidate = ssh_resolve.Candidate(tmp_path / "ssh.exe", "path")
        monkeypatch.setattr(ssh_resolve, "candidates", lambda **kwargs: [candidate])
        monkeypatch.setattr(
            ssh_resolve,
            "usable",
            lambda options: iter(
                [
                    (replace(candidate, version="OpenSSH_9.6p1"), (9, 6)),
                ]
            ),
        )
    entered, release = asyncio.Event(), asyncio.Event()

    async def fetch(root, *, budget, refresh, helpers):
        assert helpers == [ssh_resolve.exe_dir() / "ssh" / "coglink-askpass.exe"]
        assert root == cache and 0 < budget <= 20 and not refresh
        entered.set()
        await release.wait()
        return ssh_fetch.FetchResult(True)

    monkeypatch.setattr(ssh_fetch, "fetch", fetch)
    task = edge_entry._start_ssh_prefetch(config)
    if condition in {"override", "disabled", "posix"}:
        assert task is None
        return
    assert task is not None and edge_entry._start_ssh_prefetch(config) is None
    if condition == "missing":
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert not task.done()
        release.set()
    await task
    assert entered.is_set() == (condition == "missing")
