"""edge `status` / `doctor` 的 `--json` 契约（P5-PKG-06，`12` §4.2 / §4.6 / §4.7）。

三条硬要求：

1. `status` 只给掩码后的 `device_code`，**任何输出都不出现 `device_secret`**；
2. `doctor` 逐项检查：`device.json` 存在且 0600、能连 center、能注册；
   注册失败只报（`status=blocked` + `next_action`），命令本身不抛、不非零退出；
3. 输出是稳定 JSON，测试直接 `json.loads` 断言字段，不匹配散文。
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import yaml

from coglink.common.config import EdgeConfig
from coglink.edge import __main__ as edge_entry
from coglink.edge import commands, putty_resolve, ssh_resolve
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


def test_missing_ssh_does_not_change_registration_verdict(tmp_path, monkeypatch, capsys):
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
    assert edge_main(["doctor", "--config", str(config_path), "--json"]) == 0
    payload = load_json(capsys.readouterr().out)
    assert payload["status"] == "ok" and payload["next_action"] is None
    ssh = next(item for item in payload["checks"] if item["id"] == "ssh_client")
    assert not ssh["ok"] and ssh["engine"] == "openssh"
    assert "--fix-ssh" not in ssh["fix_command"]
    assert ssh["source"] is None and ssh["path"] is None
    # POSIX 侧只报 sshpass 这条口令通道，askpass 已经不存在。
    assert "askpass" not in ssh
    assert ssh["password_channel"] in {None, "sshpass"}
    assert "sshpass" in ssh and "sshpass_pty" in ssh
    assert edge_main(["status", "--config", str(config_path), "--json"]) == 0
    assert load_json(capsys.readouterr().out)["status"] == "ok"


def _windows_doctor(tmp_path, monkeypatch, capsys):
    config_path, _config = write_edge_config(
        tmp_path,
        ws_url="ws://example.test/ws/v1/edge",
        enroll_url="http://example.test/api/v1/edge/enroll",
    )
    write_device(Path(_config.agent.state_dir))
    monkeypatch.setattr(
        commands, "_check_outbound", lambda *args: {"id": "outbound_center", "ok": True}
    )
    monkeypatch.setattr(
        commands, "_check_registered", lambda *a, **kw: {"id": "registered", "ok": True}
    )
    monkeypatch.setattr(putty_resolve, "engine_choice", lambda **_: "plink")
    monkeypatch.setattr(ssh_resolve, "IS_WINDOWS", True)
    return config_path


def _ssh_check(capsys):
    payload = load_json(capsys.readouterr().out)
    return next(item for item in payload["checks"] if item["id"] == "ssh_client")


def test_windows_doctor_reports_bundled_plink(tmp_path, monkeypatch, capsys):
    config_path = _windows_doctor(tmp_path, monkeypatch, capsys)
    plink = putty_resolve.PuttyTool(tmp_path / "putty" / "plink.exe", "bundled", "Release 0.85")
    monkeypatch.setattr(putty_resolve, "plink_state", lambda **_: (plink, ""))
    monkeypatch.setattr(putty_resolve, "pscp", lambda **_: plink)
    monkeypatch.setattr(putty_resolve, "puttygen", lambda **_: None)

    assert edge_main(["doctor", "--config", str(config_path), "--json"]) == 0
    ssh = _ssh_check(capsys)
    assert ssh["ok"] is True
    assert ssh["engine"] == "plink" and ssh["source"] == "bundled"
    assert ssh["path"] == str(plink.path) and ssh["version"] == "Release 0.85"
    assert ssh["putty"] == {"plink": True, "pscp": True, "puttygen": False}
    assert "engine_fallback" not in ssh


@pytest.mark.parametrize("found", [False, True], ids=["missing", "unusable"])
def test_windows_doctor_reports_system_openssh_fallback(tmp_path, monkeypatch, capsys, found):
    config_path = _windows_doctor(tmp_path, monkeypatch, capsys)
    plink = tmp_path / "putty" / "plink.exe"
    tool = putty_resolve.PuttyTool(plink, "bundled") if found else None
    monkeypatch.setattr(putty_resolve, "_find", lambda *a, **kw: tool)
    failed_probe = putty_resolve.ToolProbe(False, None, "")
    monkeypatch.setattr(putty_resolve, "probe", lambda _path: failed_probe)
    monkeypatch.setattr(putty_resolve, "pscp", lambda **_: None)
    monkeypatch.setattr(putty_resolve, "puttygen", lambda **_: None)
    candidate = ssh_resolve.Candidate(tmp_path / "ssh.exe", "path")
    monkeypatch.setattr(ssh_resolve, "candidates", lambda **_: [candidate])
    monkeypatch.setattr(
        ssh_resolve, "probe", lambda path: ssh_resolve.SshProbe(True, (9, 6), "OpenSSH_9.6p1")
    )

    assert edge_main(["doctor", "--config", str(config_path), "--json"]) == 0
    ssh = _ssh_check(capsys)
    assert ssh["ok"] is True and ssh["engine"] == "openssh"
    assert ssh["engine_fallback"] == ("plink_unusable" if found else "plink_missing")
    assert ssh["path"] == str(candidate.path)
    assert "password_channel" not in ssh


def test_ssh_diag_reports_plink_on_windows(tmp_path, monkeypatch):
    _config_path, config = write_edge_config(
        tmp_path,
        ws_url="ws://example.test/ws/v1/edge",
        enroll_url="http://example.test/api/v1/edge/enroll",
    )
    monkeypatch.setattr(ssh_resolve, "IS_WINDOWS", True)
    plink = putty_resolve.PuttyTool(tmp_path / "putty" / "plink.exe", "bundled", "Release 0.85")
    monkeypatch.setattr(putty_resolve, "plink_state", lambda **_: (plink, ""))
    check = commands._ssh_diag_check(ssh_resolve.cache_root_for(config.agent.state_dir))
    assert check["ok"] is True
    plink_info = check["plink"]
    assert isinstance(plink_info, dict)
    assert plink_info["version"] == "Release 0.85"
    assert plink_info["non_ascii"] is False
    assert "askpass" not in check


@pytest.mark.parametrize("registered", [False, True])
def test_status_center_url_cli_contract(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], registered: bool
) -> None:
    config_path, config = write_edge_config(
        tmp_path,
        ws_url="ws://127.0.0.1:1/ws/v1/edge",
        enroll_url="http://127.0.0.1:1/api/v1/edge/enroll",
    )
    if registered:
        state_dir = Path(config.agent.state_dir)
        write_device(state_dir)
        write_runtime(
            state_dir, connection="disconnected", last_error="failed at http://127.0.0.1:1"
        )
    argv = ["status", "--config", str(config_path), "--json"]
    assert edge_main(argv) == 0
    output = capsys.readouterr()
    default = load_json(output.out)
    assert "127.0.0.1" not in output.out + output.err
    assert default["center_url"] == "http://127.***.***.1:1"
    assert default["center_url_masked"] is True
    assert edge_main([*argv, "--show-center-url"]) == 0
    output = capsys.readouterr()
    explicit = load_json(output.out)
    assert "127.0.0.1" not in output.out + output.err
    keys = {
        "status",
        "version",
        "registered",
        "device_code",
        "center_url",
        "state_dir",
        "connection",
        "last_error",
        "next_action",
    }
    if not registered:
        keys.add("config_sha256")
    assert set(explicit) == keys
    assert set(default) == keys | {"center_url_masked"}
    assert explicit["center_url"] == "http://127.***.***.1:1"
    if registered:
        assert explicit["last_error"] == "failed at http://127.***.***.1:1"

    assert edge_main(["status", "--config", str(config_path), "--show-center-url"]) == 0
    output = capsys.readouterr()
    assert "127.0.0.1" not in output.out + output.err
    if registered:
        assert "最近错误：failed at http://127.***.***.1:1" in output.out


def test_doctor_center_url_cli_contract(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, _ = write_edge_config(
        tmp_path,
        ws_url="ws://127.0.0.1:1/ws/v1/edge",
        enroll_url="http://127.0.0.1:1/api/v1/edge/enroll",
    )

    def fail_get(self: httpx.Client, url: str) -> httpx.Response:
        assert url == "http://127.0.0.1:1"
        raise httpx.ConnectError(f"cannot reach {url}/?session=demo")

    monkeypatch.setattr(httpx.Client, "get", fail_get)
    monkeypatch.setattr(commands, "_check_ssh", lambda root: {"id": "ssh_client", "ok": True})
    argv = ["doctor", "--config", str(config_path), "--json"]
    assert edge_main(argv) == 0
    output = capsys.readouterr()
    default = load_json(output.out)
    assert "127.0.0.1" not in output.out + output.err
    assert "session=demo" not in output.out + output.err
    assert default["center_url"] == "http://127.***.***.1:1"
    assert default["center_url_masked"] is True
    assert edge_main([*argv, "--show-center-url"]) == 0
    output = capsys.readouterr()
    explicit = load_json(output.out)
    assert set(explicit) == {"status", "version", "platform", "checks", "next_action"}
    assert explicit["checks"] == default["checks"]
    assert "127.0.0.1" not in output.out + output.err
    assert output.err.strip() == "中心地址：http://127.***.***.1:1"

    assert edge_main(["doctor", "--config", str(config_path), "--show-center-url"]) == 0
    output = capsys.readouterr()
    assert "127.0.0.1" not in output.out + output.err
    assert "中心地址：http://127.***.***.1:1" in output.out


def test_enroll_existing_center_url_is_masked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, config = write_edge_config(
        tmp_path, ws_url="ws://127.0.0.1:1/ws", enroll_url="http://127.0.0.1:1"
    )
    write_device(Path(config.agent.state_dir))
    assert commands.enroll(config, token=None, center=None, as_json=True) == 0
    output = capsys.readouterr()
    assert load_json(output.out)["center_url"] == "http://127.***.***.1:1"
    assert "127.0.0.1" not in output.out + output.err


@pytest.mark.parametrize("as_json", [False, True])
def test_enroll_success_center_url_is_masked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], as_json: bool
) -> None:
    assert (
        commands._print_enrolled(
            tmp_path / "device.json", DEVICE_CODE, None, "http://127.0.0.1:1", as_json, False
        )
        == 0
    )
    output = capsys.readouterr()
    assert "127.0.0.1" not in output.out + output.err
    if as_json:
        assert load_json(output.out)["center_url"] == "http://127.***.***.1:1"
    else:
        assert "center: http://127.***.***.1:1" in output.out.splitlines()


def test_status_masks_diagnostic_url_with_explicit_default_port(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, config = write_edge_config(
        tmp_path,
        ws_url="wss://center.example.net/ws/v1/edge",
        enroll_url="https://center.example.net/api/v1/edge/enroll",
    )
    state_dir = Path(config.agent.state_dir)
    path = write_device(state_dir)
    device = load_json(path.read_text(encoding="utf-8"))
    device["center_url"] = "https://center.example.net"
    path.write_text(json.dumps(device), encoding="utf-8")
    detail = 'failed at "https://CENTER.example.net.:443/api?session=a,private-part#hidden;value"'
    write_runtime(state_dir, connection="disconnected", last_error=detail)

    assert edge_main(["status", "--config", str(config_path), "--json"]) == 0
    output = capsys.readouterr()
    payload = load_json(output.out)
    assert payload["center_url"] == "https://ce***.example.net"
    assert payload["center_url_masked"] is True
    assert payload["last_error"] == 'failed at "https://CE***.example.net.:443/api"'
    assert "private-part" not in output.out + output.err
    assert "hidden" not in output.out + output.err


@pytest.mark.parametrize(
    ("field", "invalid_url", "env_override", "show_url", "expected"),
    [
        (
            "ws_url",
            "https://review-user:review-pass@private.example.net/edge?key=review-query",
            False,
            False,
            "ws:// 或 wss://",
        ),
        (
            "enroll_url",
            "ftp://review-user:review-pass@private.example.net/enroll#review-fragment",
            True,
            True,
            "http:// 或 https://",
        ),
    ],
)
def test_status_does_not_disclose_invalid_center_url(
    field: str,
    invalid_url: str,
    env_override: bool,
    show_url: bool,
    expected: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path, _ = write_edge_config(
        tmp_path, ws_url="wss://example.net/ws", enroll_url="https://example.net/enroll"
    )
    if env_override:
        monkeypatch.setenv(f"COGLINK__CENTER__{field.upper()}", invalid_url)
    else:
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        center = config["center"]
        assert isinstance(center, dict)
        center[field] = invalid_url
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    args = ["status", "--config", str(config_path), "--json"]
    if show_url:
        args.append("--show-center-url")
    assert edge_main(args) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert f"center.{field}" in output.err
    for private in (
        invalid_url,
        "private.example.net",
        "review-user",
        "review-pass",
        "review-query",
        "review-fragment",
    ):
        assert private not in output.err
    assert expected in output.err
