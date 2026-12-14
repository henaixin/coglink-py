"""R5-06：edge 身份只能来自 `<state_dir>/device.json`（`06` S19、`05` §3.2）。

没有身份时不建立 WS 连接。环境变量不能提供身份，也不能绕开落盘。
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import httpx
import pytest
import yaml
from starlette.testclient import TestClient

from coglink.common.config import EdgeConfig
from coglink.edge import __main__ as edge_main
from coglink.edge import gui
from coglink.edge.commands import enroll
from coglink.edge.state import load_or_create_install_id, read_device, read_runtime, write_runtime
from coglink.protocol.errors import ErrorCode, ErrorObject, ErrorSource

DEVICE_ID = "dev-0123456789abcdef0123456789abcdef"
DEVICE_SECRET = "device-secret-from-file"


def write_edge_config(tmp_path: Path) -> tuple[Path, EdgeConfig]:
    config = EdgeConfig.model_validate(
        {
            "version": 1,
            "agent": {
                "name": "显示名-不是身份",
                "state_dir": (tmp_path / "state").as_posix(),
            },
            "center": {
                "ws_url": "ws://127.0.0.1:1/ws/v1/edge",
                "enroll_url": "http://127.0.0.1:1/api/v1/edge/enroll",
            },
            "logging": {"dir": (tmp_path / "log").as_posix()},
        }
    )
    path = tmp_path / "edge.yaml"
    path.write_text(
        yaml.safe_dump(config.model_dump(mode="json"), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path, config


def write_device(
    state_dir: Path, *, device_code: str = "7K2M-9QX4-RBDV", local_password: str | None = None
) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "device.json"
    identity = {
        "device_id": DEVICE_ID,
        "device_code": device_code,
        "device_secret": DEVICE_SECRET,
        "center_url": "http://127.0.0.1:1",
        "enrolled_at": "2026-11-14T00:00:00.000Z",
    }
    if local_password is not None:
        identity["local_password"] = local_password
    path.write_text(json.dumps(identity), encoding="utf-8")
    path.chmod(0o600)
    return path


def test_credentials_come_from_device_file(tmp_path: Path) -> None:
    _, config = write_edge_config(tmp_path)
    write_device(Path(config.agent.state_dir))

    assert edge_main.agent_credentials(config) == (DEVICE_ID, DEVICE_SECRET)


def test_run_after_enroll_failure_does_not_connect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, _ = write_edge_config(tmp_path)
    connects: list[object] = []

    def forbidden_connect(*args: object, **kwargs: object) -> object:
        connects.append((args, kwargs))
        raise AssertionError("没有 device.json 时不得建立 WS 连接")

    monkeypatch.setattr(edge_main.websockets, "connect", forbidden_connect)

    assert edge_main.main(["run", "--no-gui", "--config", str(config_path)]) != 0
    assert connects == []


def test_env_cannot_supply_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path, _ = write_edge_config(tmp_path)
    monkeypatch.setenv("COGLINK_EDGE_SECRET", DEVICE_SECRET)
    monkeypatch.setenv("COGLINK_EDGE_ENTITY_ID", DEVICE_ID)
    connects: list[object] = []

    def forbidden_connect(*args: object, **kwargs: object) -> object:
        connects.append((args, kwargs))
        raise AssertionError("env 不得提供身份并建立 WS 连接")

    monkeypatch.setattr(edge_main.websockets, "connect", forbidden_connect)

    assert edge_main.main(["run", "--no-gui", "--config", str(config_path)]) != 0
    assert connects == []


def test_alias_function_removed() -> None:
    assert not hasattr(edge_main, "agent_secret")


@pytest.mark.parametrize("corruption", ["json", "missing-secret", "changed-secret", "directory"])
def test_run_reports_identity_corruption_without_enrollment(
    corruption: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path, config = write_edge_config(tmp_path)
    state_dir = Path(config.agent.state_dir)
    state_dir.mkdir()
    identity = state_dir / "device.json"
    if corruption == "directory":
        identity.mkdir()
    elif corruption == "json":
        identity.write_text("{not json", encoding="utf-8")
    elif corruption == "missing-secret":
        identity.write_text('{"device_id":"dev-x"}', encoding="utf-8")
    else:
        write_device(state_dir)
        device = json.loads(identity.read_text(encoding="utf-8"))
        device["device_secret"] = "changed-fixture"
        identity.write_text(json.dumps(device), encoding="utf-8")

    class RejectCredentials:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc: object) -> None:
            pass

        async def send(self, frame: str) -> None:
            assert json.loads(frame)["secret"] == "changed-fixture"

        async def recv(self) -> str:
            error = ErrorObject(
                code=ErrorCode.E_AUTH_UNAUTHORIZED, source=ErrorSource.CENTER,
                message="denied", retryable=False, request_id="test-auth",
            )
            return json.dumps({"type": "registered", "ok": False, "error": error.model_dump()})

    def connect(*args: object, **kwargs: object) -> RejectCredentials:
        assert corruption == "changed-secret"
        return RejectCredentials()

    def unexpected_enroll(*args: object, **kwargs: object) -> None:
        pytest.fail("已有状态目录时不得自动登记")

    monkeypatch.setattr(edge_main.websockets, "connect", connect)
    monkeypatch.setattr(httpx.Client, "post", unexpected_enroll)
    assert edge_main.main(["run", "--config", str(config_path)]) != 0
    error = capsys.readouterr().err
    assert "device.json" in error and ".bak" in error
    assert 'coglink-edge enroll --token <code> --state-dir "<当前状态目录>"' in error
    assert "Traceback" not in error
    if corruption == "changed-secret":
        assert "E_AUTH_UNAUTHORIZED" in error


def test_missing_identity_hint_names_packaged_executable(tmp_path: Path) -> None:
    _, config = write_edge_config(tmp_path)

    with pytest.raises(SystemExit, match="coglink-edge enroll"):
        edge_main.agent_credentials(config)


@pytest.mark.parametrize("mode", ["headless", "gui"])
def test_run_reads_and_prints_startup_information_each_time(
    mode: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, config = write_edge_config(tmp_path)
    state_dir = Path(config.agent.state_dir)

    async def stop_service(_config: EdgeConfig, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(edge_main, "serve_once", stop_service)
    monkeypatch.setattr(gui, "xcb_available", lambda: True)
    monkeypatch.setattr(gui, "run_gui", lambda state, **kwargs: 0)
    monkeypatch.setattr(threading.Thread, "start", threading.Thread.run)
    run = edge_main._run_gui if mode == "gui" else edge_main._run_headless

    codes = ("AAAA-BBBB-CCCC", "DDDD-EEEE-FFFF")
    for code in codes:
        write_device(state_dir, device_code=code)
        assert run(config) == 0

    captured = capsys.readouterr()
    assert captured.err.splitlines() == [
        f"[edge] 设备码：{code}  中心地址：http://127.***.***.1:1  日志目录：{config.logging.dir}"
        for code in codes
    ]
    assert captured.out == ""


def test_headless_startup_without_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, config = write_edge_config(tmp_path)
    write_device(Path(config.agent.state_dir))

    async def stop_service(_config: EdgeConfig, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(edge_main, "serve_once", stop_service)
    monkeypatch.setattr(sys, "stderr", None)

    assert edge_main._run_headless(config, qt_unavailable=True) == 0


def test_gui_shows_recovery_before_exiting_on_bad_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, config = write_edge_config(tmp_path)
    identity = write_device(Path(config.agent.state_dir))
    identity.write_bytes(b"")
    dialogs: list[str] = []

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("设备文件不可读时不得启动服务线程")

    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(gui, "xcb_available", lambda: True)
    monkeypatch.setattr(gui, "show_startup_error", dialogs.append)
    monkeypatch.setattr(threading.Thread, "start", unexpected)
    assert edge_main._run_gui(config) == 3
    (message,) = dialogs
    assert "device.json" in message and ".bak" in message and "coglink-edge enroll" in message


@pytest.mark.parametrize(
    ("tty", "local_password"),
    [(True, f"{42:06d}"), (False, f"{42:06d}"), (True, None), (True, "")],
    ids=["tty", "redirected", "unset", "empty"],
)
async def test_startup_password_only_goes_to_terminal_stderr(
    tty: bool,
    local_password: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    _, config = write_edge_config(tmp_path)
    write_device(Path(config.agent.state_dir), local_password=local_password)

    async def stop_service(_config: EdgeConfig, **_kwargs: object) -> None:
        edge_main.logger.debug("测试服务已启动")
        raise asyncio.CancelledError

    monkeypatch.setattr(sys.stderr, "isatty", lambda: tty)
    monkeypatch.setattr(edge_main, "serve_once", stop_service)
    caplog.set_level(logging.DEBUG, logger=edge_main.__name__)
    log_path = Path(config.logging.dir) / "edge.log"
    log_path.parent.mkdir()
    logger = logging.getLogger(edge_main.__name__)
    with (
        closing(logging.FileHandler(log_path, encoding="utf-8")) as handler,
        monkeypatch.context() as patch,
    ):
        patch.setattr(logger, "handlers", [*logger.handlers, handler])
        with pytest.raises(asyncio.CancelledError):
            await edge_main.run_forever(config)

    captured = capsys.readouterr()
    lines = captured.err.splitlines()
    assert lines[0].startswith("[edge] 设备码：")
    expected = [f"[edge] 本地口令：{local_password or '（未设置）'}"] if tty else []
    assert lines[1:] == expected
    assert captured.out == ""
    assert any(record.getMessage() == "测试服务已启动" for record in caplog.records)
    log_contents = log_path.read_text(encoding="utf-8")
    assert "测试服务已启动" in log_contents
    for contents in [log_contents, *(repr(vars(record)) for record in caplog.records)]:
        assert "本地口令" not in contents
        if local_password:
            assert local_password not in contents


def test_quiet_enroll_has_no_console_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, config = write_edge_config(tmp_path)
    assert enroll(config, token=None, center=None, as_json=False, quiet=True) == 1
    write_device(Path(config.agent.state_dir))
    assert enroll(config, token=None, center=None, as_json=False, quiet=True) == 0
    assert capsys.readouterr() == ("", "")


async def test_connection_retries_and_recovery_are_printed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, config = write_edge_config(tmp_path)
    config = config.model_copy(
        update={"center": config.center.model_copy(update={"reconnect_min_ms": 1})}
    )
    write_device(Path(config.agent.state_dir))
    failures = iter([None, OSError("中心不可达"), OSError("连接超时")])

    class Socket:
        async def send(self, message: str) -> None:
            pass

        async def recv(self) -> str:
            return '{"type":"registered","ok":true}'

        async def __aenter__(self) -> Socket:
            failure = next(failures, None)
            if failure is not None:
                raise failure
            return self

        async def __aexit__(self, *_exc: object) -> None:
            pass

    sessions = 0

    async def stop_after_registration(*args: object) -> None:
        nonlocal sessions
        sessions += 1
        if sessions == 2:
            raise asyncio.CancelledError
        raise OSError("连接断开")

    monkeypatch.setattr(edge_main.websockets, "connect", lambda *args, **kwargs: Socket())
    monkeypatch.setattr(edge_main, "_run_until", stop_after_registration)

    with pytest.raises(asyncio.CancelledError):
        await edge_main.run_forever(config)

    assert capsys.readouterr().err.splitlines()[1:] == [
        "[edge] 已连接",
        "[edge] 连接失败：连接断开",
        "[edge] 连接失败：中心不可达",
        "[edge] 连接失败：连接超时",
        "[edge] 已连接",
    ]


@pytest.mark.parametrize("mode", ["headless", "gui"])
@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (ErrorCode.E_DEVICE_RESET, "本设备已被注销，请向管理员索取新令牌"),
        (ErrorCode.E_DEVICE_EVICTED, "本设备已被禁用或清理，请联系管理员恢复设备"),
    ],
)
def test_device_state_rejection_stops_after_one_ws_attempt(
    mode: str,
    code: ErrorCode,
    reason: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, config = write_edge_config(tmp_path)
    state_dir = Path(config.agent.state_dir)
    identity = write_device(state_dir)
    original = identity.read_bytes()
    attempts = []

    async def reject(config: EdgeConfig, **_kwargs: object) -> None:
        if attempts:
            pytest.fail("终态错误后不得再次尝试连接")
        attempts.append(config)
        raise edge_main.EdgeConnectionError(
            ErrorObject(
                code=code,
                source=ErrorSource.CENTER,
                message="reset",
                retryable=False,
                request_id="test-reset",
            )
        )

    def unexpected_enroll(*args: object, **kwargs: object) -> None:
        pytest.fail("reset must never enroll automatically")

    def show_reset(
        state: gui.GuiState,
        *,
        provider: Callable[[], gui.GuiState],
        exit_status: Callable[[], int | None],
    ) -> int:
        assert exit_status() == 1
        latest = provider()
        assert latest.stopped and not latest.online
        assert reason in latest.last_error
        return 0

    monkeypatch.setattr(httpx.Client, "post", unexpected_enroll)
    monkeypatch.setattr(edge_main, "serve_once", reject)
    monkeypatch.setattr(gui, "xcb_available", lambda: True)
    monkeypatch.setattr(gui, "run_gui", show_reset)
    monkeypatch.setattr(threading.Thread, "start", threading.Thread.run)
    run = edge_main._run_gui if mode == "gui" else edge_main._run_headless
    assert run(config) == 1
    assert attempts == [config]
    err = capsys.readouterr().err
    assert reason in err
    if code == ErrorCode.E_DEVICE_RESET:
        assert f"当前状态目录为 {state_dir}" in err
        assert '--state-dir "<当前状态目录>"' in err
        assert "--config" in err and "systemctl restart coglink-edge.service" in err
    assert identity.read_bytes() == original


@pytest.mark.parametrize("allowed", [True, False])
def test_explicit_replace_backs_up_identity_and_sends_one_request(
    allowed: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, config = write_edge_config(tmp_path)
    state_dir = Path(config.agent.state_dir)
    identity = write_device(state_dir)
    original = identity.read_bytes()
    install_id = load_or_create_install_id(state_dir)
    write_runtime(state_dir, connection="connected", last_error=None)
    requests = []

    def post(client: httpx.Client, url: str, *, json: dict[str, object]) -> httpx.Response:
        requests.append(json)
        assert json["install_id"] == install_id
        assert json["rotate_identity"] is True
        assert identity.read_bytes() == original
        if not allowed:
            return httpx.Response(403, json={"error": {"code": "E_EDGE_TOKEN"}})
        return httpx.Response(
            201,
            json={
                "device_id": "new-id",
                "device_code": "NEW1-2222-3333",
                "device_secret": "new-secret",
            },
        )

    monkeypatch.setattr(httpx.Client, "post", post)
    assert enroll(config, token="new-token", center=None, as_json=False) == 0
    assert enroll(config, token=None, center=None, as_json=False, replace=True) == 1
    assert requests == []
    assert enroll(config, token="new-token", center=None, as_json=False, replace=True) == (
        0 if allowed else 1
    )
    assert len(requests) == 1
    assert (state_dir / "device.json.bak").read_bytes() == original
    assert load_or_create_install_id(state_dir) == install_id
    if allowed:
        assert read_device(state_dir).device_id == "new-id"
        assert read_runtime(state_dir) is None
    else:
        assert identity.read_bytes() == original
        assert read_runtime(state_dir) is not None


def test_replace_at_batch_limit_preserves_used_count(
    tmp_path: Path,
    center: TestClient,
    creds: dict[str, str],
    enroll_batch: Callable[..., str],
    forward_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, config = write_edge_config(tmp_path)
    state_dir = Path(config.agent.state_dir)
    token = creds["edge_token"]
    enroll_id = enroll_batch(raw_token=token, max_uses=1)
    requests: list[dict[str, object]] = []

    def post(client: httpx.Client, url: str, *, json: dict[str, object]) -> httpx.Response:
        requests.append(json)
        return center.request("POST", "/api/v1/edge/enroll", json=json)

    with monkeypatch.context() as patch:
        patch.setattr(httpx.Client, "post", post)
        args = ["enroll", "--config", str(config_path), "--token", token, "--json"]
        assert edge_main.main(args) == 0
        original = read_device(state_dir)
        identity = (state_dir / "device.json").read_bytes()
        assert edge_main.main([*args, "--replace"]) == 0
        assert edge_main.main([*args, "--state-dir", str(tmp_path)]) == 1

    replacement = read_device(state_dir)
    assert (state_dir / "device.json.bak").read_bytes() == identity
    assert requests[0]["install_id"] == requests[1]["install_id"]
    assert [request["rotate_identity"] for request in requests] == [False, True, False]
    assert original.device_id != replacement.device_id
    with closing(sqlite3.connect(forward_db)) as db:
        assert db.execute(
            "SELECT used_count FROM edge_enroll_token WHERE enroll_id = ?", (enroll_id,)
        ).fetchone() == (1,)
        assert db.execute(
            "SELECT enabled, superseded_by FROM principal WHERE entity_id = ?",
            (original.device_id,),
        ).fetchone() == (0, replacement.device_id)
        assert db.execute(
            "SELECT result, COUNT(*) FROM edge_enroll_event WHERE enroll_id = ? GROUP BY result",
            (enroll_id,),
        ).fetchall() == [("registered", 2), ("rejected", 1)]


@pytest.mark.parametrize("failure", ["invalid-runtime", "local-commit"])
def test_replacement_can_recover_without_second_request(
    failure: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path, config = write_edge_config(tmp_path)
    state_dir = Path(config.agent.state_dir)
    identity = write_device(state_dir)
    original = identity.read_bytes()
    install_id = load_or_create_install_id(state_dir)
    runtime = state_dir / "runtime.json"
    if failure == "invalid-runtime":
        runtime.mkdir()
    requests = []

    def post(client: httpx.Client, url: str, *, json: dict[str, object]) -> httpx.Response:
        requests.append(json)
        assert json["install_id"] == install_id
        if failure == "local-commit":
            runtime.mkdir()
        return httpx.Response(
            201,
            json={
                "device_id": "new-id",
                "device_code": "NEW1-2222-3333",
                "device_secret": "new-secret",
            },
        )

    monkeypatch.setattr(httpx.Client, "post", post)
    args = [
        "enroll",
        "--config",
        str(config_path),
        "--state-dir",
        str(state_dir),
        "--token",
        "test-token",
        "--replace",
    ]
    assert edge_main.main(args) == 1
    assert identity.read_bytes() == original
    pending = state_dir / "device.json.pending"
    if failure == "invalid-runtime":
        assert not requests and not pending.exists()
        assert "runtime.json 必须为普通文件" in capsys.readouterr().err
        return

    assert len(requests) == 1 and pending.is_file()
    assert pending.stat().st_mode & 0o777 == 0o600
    assert "中心已完成登记，但本地提交失败" in capsys.readouterr().err
    with pytest.raises(edge_main.StateError, match="待提交"):
        edge_main._startup_device(config)
    runtime.rmdir()
    assert edge_main.main(args) == 0
    assert len(requests) == 1 and not pending.exists()
    assert read_device(state_dir).device_id == "new-id"
    assert (state_dir / "device.json.bak").read_bytes() == original


def test_first_enroll_guidance_uses_effective_state_dir(tmp_path: Path) -> None:
    _, config = write_edge_config(tmp_path)
    with pytest.raises(edge_main.StateError) as error:
        edge_main._startup_device(config)
    assert f"当前状态目录为 {config.agent.state_dir}" in str(error.value)
    assert 'enroll --token <code> --state-dir "<当前状态目录>"' in str(error.value)
    assert "--config" in str(error.value) and "systemctl restart" in str(error.value)


def test_replace_in_empty_state_directory_does_not_enroll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, config = write_edge_config(tmp_path)
    state_dir = Path(config.agent.state_dir)
    state_dir.mkdir()

    def unexpected_post(*args: object, **kwargs: object) -> None:
        pytest.fail("换码不能在错误目录发起新登记")

    monkeypatch.setattr(httpx.Client, "post", unexpected_post)
    assert (
        edge_main.main(
            [
                "enroll",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--token",
                "test-token",
                "--replace",
            ]
        )
        == 1
    )
    assert "需要原设备的状态目录" in capsys.readouterr().err
    assert not (state_dir / "install_id").exists()
    assert not (state_dir / "device.json").exists()


def test_concurrent_replace_exits_before_contacting_center(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, config = write_edge_config(tmp_path)
    state_dir = Path(config.agent.state_dir)
    write_device(state_dir)
    load_or_create_install_id(state_dir)
    args = [
        "enroll",
        "--config",
        str(config_path),
        "--state-dir",
        str(state_dir),
        "--token",
        "test-token",
        "--replace",
    ]

    def post(client: httpx.Client, url: str, *, json: dict[str, object]) -> httpx.Response:
        concurrent = subprocess.run(
            [sys.executable, "-m", "coglink.edge", *args],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert concurrent.returncode == 1
        assert "该状态目录已有登记操作" in concurrent.stderr
        return httpx.Response(
            201,
            json={
                "device_id": "new-id",
                "device_code": "NEW1-2222-3333",
                "device_secret": "new-secret",
            },
        )

    monkeypatch.setattr(httpx.Client, "post", post)
    assert edge_main.main(args) == 0
    assert read_device(state_dir).device_id == "new-id"


@pytest.mark.parametrize("pause_at", ["before-mkdir", "after-mkdir", "during-request"])
def test_concurrent_first_run_reports_enrollment_under_lock(
    pause_at: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path, config = write_edge_config(tmp_path)
    token = "edge_enroll-" + "12" * 16
    state_dir = Path(config.agent.state_dir)
    settings = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    settings["tokens"] = {"edge_token": token}
    settings["logging"]["dir"] = str(state_dir / "logs")
    embedded = yaml.safe_dump(settings).encode()
    requests: list[str] = []
    child_script = """
import sys
import httpx
from pathlib import Path
from coglink.edge import __main__ as edge

def reject_request(*args, **kwargs):
    print("unexpected enrollment request", file=sys.stderr)
    raise AssertionError("unexpected enrollment request")

httpx.Client.post = reject_request
edge._embedded_config_bytes = lambda: Path(sys.argv[1]).read_bytes()
raise SystemExit(edge.main(["run", "--no-gui"]))
"""
    config_path.write_bytes(embedded)

    def start_competitor() -> None:
        assert not (state_dir / "device.json").exists()
        concurrent = subprocess.run(
            [sys.executable, "-c", child_script, str(config_path)],
            capture_output=True, text=True, timeout=10, check=False,
        )
        assert concurrent.returncode == 3
        assert "另一个实例正在自动登记" in concurrent.stderr
        assert "缺少 device.json" not in concurrent.stderr
        assert "Traceback" not in concurrent.stderr
        assert "unexpected enrollment request" not in concurrent.stderr

    original_mkdir = Path.mkdir

    def mkdir(path: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False) -> None:
        if pause_at == "before-mkdir" and path == state_dir and not exist_ok:
            start_competitor()
            assert not state_dir.exists()
        original_mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)
        if pause_at == "after-mkdir" and path == state_dir and not exist_ok:
            assert not (state_dir / ".enroll.lock").exists()
            assert requests == []
            start_competitor()

    def post(client: httpx.Client, url: str, *, json: dict[str, object]) -> httpx.Response:
        requests.append(url)
        if pause_at == "during-request":
            start_competitor()
        return httpx.Response(201, json={
            "device_id": "test-first-device", "device_code": "TEST-EDGE-CODE",
            "device_secret": "fixture-device-credential",
        })

    async def serve(effective: EdgeConfig, *, on_connected: Callable[[], None]) -> None:
        assert read_device(Path(effective.agent.state_dir)).device_id == "test-first-device"
        on_connected()
        raise KeyboardInterrupt

    monkeypatch.setattr(edge_main, "_embedded_config_bytes", lambda: embedded)
    monkeypatch.setattr(Path, "mkdir", mkdir)
    monkeypatch.setattr(httpx.Client, "post", post)
    monkeypatch.setattr(edge_main, "serve_once", serve)
    monkeypatch.delenv("COGLINK_EDGE_CONFIG", raising=False)
    assert edge_main.main(["run", "--no-gui"]) == 0
    assert requests == [config.center.enroll_url]
    assert token not in capsys.readouterr().err


@pytest.mark.parametrize("identity_appears_during_lock", [False, True])
def test_default_enroll_reports_existing_identity_without_network(
    identity_appears_during_lock: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from contextlib import contextmanager

    from coglink.edge import commands

    _, config = write_edge_config(tmp_path)
    state_dir = Path(config.agent.state_dir)

    @contextmanager
    def lock_with_existing_identity(path: Path):
        assert identity_appears_during_lock, "已有身份的只读查询不能尝试锁定目录"
        write_device(path)
        yield

    def unexpected_http(*args: object, **kwargs: object) -> None:
        pytest.fail("回报现有身份时不得发送登记请求")

    if not identity_appears_during_lock:
        write_device(state_dir)
    monkeypatch.setattr(commands, "lock_enrollment", lock_with_existing_identity)
    monkeypatch.setattr(httpx, "Client", unexpected_http)
    assert enroll(config, token=None, center=None, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["already_registered"] is True
    assert sorted(path.name for path in state_dir.iterdir()) == ["device.json"]
