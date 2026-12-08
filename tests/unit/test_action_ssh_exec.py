"""R7 / P7-02：`ssh_exec` 的参数、主机密钥策略、密码通道、超时与输出截断。

`ssh_exec` 是 `ljb_call(action="ssh_exec", params=…)` 的一个 action，不是新的 MCP 工具
（17 个工具的判据见 `tests/integration/test_mcp_surface.py::test_mcp_001`）。

按任务书要求，本版本不引入 paramiko（`uv.lock` 里没有），走系统 `ssh` 子进程：

- 主机密钥默认 `StrictHostKeyChecking=accept-new`，不允许无校验连接（`05` 的安全要求）；
- 密码只能通过 `SSH_ASKPASS` 的环境变量传递，**绝不能出现在 argv 里**；
- `known_hosts` / `private_key_path` 只作为 `-o UserKnownHostsFile=…` / `-i …` 的参数；
- 超时杀整个进程组，输出各保留前 64 KiB。

测试用假 `ssh` 脚本替换系统二进制（注入候选与探测结果），
从而在不起真实 SSH 服务的前提下验证「argv 组装」与「子进程收尾」两条逻辑。
"""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from coglink.common.ids import new_conn_id, new_request_id, new_task_id
from coglink.common.log import configure_logging
from coglink.edge import ssh_exec, ssh_resolve
from coglink.edge.runner import ProgressSink
from coglink.edge.ssh_exec import (
    DEFAULT_TIMEOUT_MS,
    MAX_TIMEOUT_MS,
    OUTPUT_LIMIT_BYTES,
    ParamError,
    build_argv,
    parse_params,
    ssh_exec_action,
)
from coglink.protocol.errors import ErrorCode
from coglink.protocol.ws import ProgressMessage, ResultMessage, TaskMessage, TaskOutcome


def _task(params: dict[str, object]) -> TaskMessage:
    return TaskMessage(
        request_id=new_request_id(),
        task_id=new_task_id(),
        conn_id=new_conn_id(),
        action="ssh_exec",
        params=params,
        heartbeat_interval_ms=0,
        deadline_ms=1_800_000,
        stale_ttl_ms=60_000,
    )


def _sink() -> ProgressSink:
    async def _discard(message: ProgressMessage) -> None:
        return None

    return ProgressSink(task_id=new_task_id(), send=_discard)


async def _run(params: dict[str, object]) -> ResultMessage:
    return await ssh_exec_action(_task(params), _sink())


def _fake_ssh(tmp_path: Path, body: str = 'for last do :; done\nexec /bin/sh -c "$last"\n') -> Path:
    """写一个假 ssh：忽略所有选项，把最后一个参数当远端命令在本地执行。"""
    script = tmp_path / "fake-ssh"
    script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    script.chmod(0o755)
    return script


def _set_candidates(monkeypatch: pytest.MonkeyPatch, *paths: Path) -> None:
    options = [
        ssh_resolve.Candidate(path, "env" if not index else "path")
        for index, path in enumerate(paths)
    ]
    monkeypatch.setattr(ssh_resolve, "candidates", lambda **kwargs: options)
    monkeypatch.setattr(
        ssh_resolve,
        "probe",
        lambda path: ssh_resolve.SshProbe(True, (9, 6), "OpenSSH_9.6p1, OpenSSL"),
    )


def test_defaults_and_upper_bound_are_part_of_the_contract() -> None:
    assert DEFAULT_TIMEOUT_MS == 30_000
    assert MAX_TIMEOUT_MS == 600_000
    assert OUTPUT_LIMIT_BYTES == 64 * 1024

    parsed = parse_params({"host": "10.0.0.20", "username": "admin", "command": "uname -a"})
    assert parsed.port == 22
    assert parsed.timeout_ms == DEFAULT_TIMEOUT_MS
    assert parsed.password is None
    assert parsed.private_key_path is None
    assert parsed.known_hosts is None


def test_timeout_above_the_cap_is_clamped_not_rejected() -> None:
    parsed = parse_params(
        {
            "host": "10.0.0.20",
            "username": "admin",
            "command": "uname -a",
            "timeout_ms": MAX_TIMEOUT_MS + 1,
        }
    )
    assert parsed.timeout_ms == MAX_TIMEOUT_MS


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"host": "", "username": "admin", "command": "id"},
        {"host": "10.0.0.1", "username": "", "command": "id"},
        {"host": "10.0.0.1", "username": "admin"},
        {"host": "10.0.0.1", "username": "admin", "command": "id", "port": 0},
        {"host": "10.0.0.1", "username": "admin", "command": "id", "port": "22"},
        {"host": "10.0.0.1", "username": "admin", "command": "id", "timeout_ms": 0},
        {"host": "10.0.0.1", "username": "admin", "command": "id", "timeout_ms": "30000"},
        {"host": "-oProxyCommand=evil", "username": "admin", "command": "id"},
        {"host": "10.0.0.1", "username": "ad min", "command": "id"},
        {"host": "10.0.0.1", "username": "admin", "command": "id\x00"},
        {"host": "10.0.0.1", "username": "admin", "command": "id", "auth": {"password": ""}},
        {
            "host": "10.0.0.1",
            "username": "admin",
            "command": "id",
            "auth": {"password": "p", "private_key_path": "/k"},
        },
        {"host": "10.0.0.1", "username": "admin", "command": "id", "auth": "password"},
        {"host": "10.0.0.1", "username": "admin", "command": "id", "password": ""},
        {"host": "10.0.0.1", "username": "admin", "command": "id", "password": 123},
        {"host": "10.0.0.1", "username": "admin", "command": "id", "password": "p\x00"},
        {
            "host": "10.0.0.1",
            "username": "admin",
            "command": "id",
            "password": "p",
            "auth": {"password": "q"},
        },
        {
            "host": "10.0.0.1",
            "username": "admin",
            "command": "id",
            "password": "p",
            "auth": {"private_key_path": "/k"},
        },
    ],
)
def test_invalid_params_are_rejected(params: dict[str, object]) -> None:
    with pytest.raises(ParamError):
        parse_params(params)


def test_top_level_password_is_equivalent_to_auth_password() -> None:
    """题面写法 `{host,username,password,command}` 必须被当成密码认证，不能静默丢弃。"""
    secret = "P7-03-top-level-password-marker"
    params = parse_params(
        {
            "host": "10.0.0.20",
            "username": "admin",
            "command": "id",
            "password": secret,
        }
    )

    assert params.password == secret
    assert params.private_key_path is None
    argv = build_argv(params)
    assert secret not in " ".join(argv), "密码绝不能出现在 argv 里"
    assert "BatchMode=no" in argv
    assert any(value.startswith("PreferredAuthentications=password") for value in argv)


def test_default_host_key_policy_is_accept_new_not_disabled() -> None:
    """`05` 的安全要求：默认 accept-new，绝不允许 `StrictHostKeyChecking=no`。"""
    argv = build_argv(parse_params({"host": "10.0.0.20", "username": "admin", "command": "id"}))

    assert "StrictHostKeyChecking=accept-new" in argv
    assert "StrictHostKeyChecking=no" not in argv


def test_known_hosts_and_private_key_are_passed_as_options() -> None:
    params = parse_params(
        {
            "host": "10.0.0.20",
            "username": "admin",
            "command": "id",
            "known_hosts": "/etc/coglink/known_hosts",
            "auth": {"private_key_path": "/home/admin/.ssh/id_ed25519"},
        }
    )
    argv = build_argv(params)

    assert "UserKnownHostsFile=/etc/coglink/known_hosts" in argv
    assert "-i" in argv
    assert "/home/admin/.ssh/id_ed25519" in argv
    assert "BatchMode=yes" in argv, "key 认证不应等待交互输入"


def test_password_never_appears_in_argv() -> None:
    secret = "P7-02-ssh-password-marker"
    params = parse_params(
        {
            "host": "10.0.0.20",
            "username": "admin",
            "command": "id",
            "auth": {"password": secret},
        }
    )
    argv = build_argv(params)

    assert secret not in " ".join(argv), "密码绝不能出现在进程列表可见的 argv 里"
    assert any(value.startswith("PreferredAuthentications=password") for value in argv)
    assert "BatchMode=no" in argv


async def test_password_is_delivered_through_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """假 ssh 只从环境变量读密码，证明密码通道不是 argv。"""
    secret = "P7-02-ssh-password-marker"
    script = _fake_ssh(
        tmp_path,
        'if [ "$COGLINK_SSH_PASSWORD" = "P7-02-ssh-password-marker" ]; '
        "then echo password-ok; else echo missing; exit 9; fi\n",
    )
    _set_candidates(monkeypatch, script)

    result = await _run(
        {
            "host": "10.0.0.20",
            "username": "admin",
            "command": "ignored",
            "auth": {"password": secret},
        }
    )

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data is not None
    assert result.data["exit_code"] == 0
    assert result.data["stdout"].strip() == "password-ok"


async def test_top_level_password_is_delivered_through_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """顶层 `password` 与 `auth.password` 走同一条 askpass 环境通道。"""
    secret = "P7-03-top-level-password-marker"
    script = _fake_ssh(
        tmp_path,
        'if [ "$COGLINK_SSH_PASSWORD" = "P7-03-top-level-password-marker" ]; '
        "then echo password-ok; else echo missing; exit 9; fi\n",
    )
    _set_candidates(monkeypatch, script)

    result = await _run(
        {
            "host": "10.0.0.20",
            "username": "admin",
            "command": "ignored",
            "password": secret,
        }
    )

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data is not None
    assert result.data["exit_code"] == 0
    assert result.data["stdout"].strip() == "password-ok"


async def test_success_captures_both_streams_and_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _fake_ssh(tmp_path)
    _set_candidates(monkeypatch, script)

    result = await _run(
        {"host": "10.0.0.20", "username": "admin", "command": "printf out; printf err >&2"}
    )

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.error is None
    assert result.data is not None
    assert set(result.data) == {
        "exit_code",
        "stdout",
        "stderr",
        "stdout_truncated",
        "stderr_truncated",
        "duration_ms",
        "timed_out",
        "details",
    }
    assert result.data["details"]["engine"] == "openssh"
    assert result.data["details"]["source"] == "env"
    assert result.data["exit_code"] == 0
    assert result.data["stdout"] == "out"
    assert result.data["stderr"] == "err"
    assert result.data["timed_out"] is False


async def test_nonzero_exit_is_a_successful_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _fake_ssh(tmp_path)
    _set_candidates(monkeypatch, script)

    result = await _run({"host": "10.0.0.20", "username": "admin", "command": "exit 255"})

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.error is None
    assert result.data is not None
    assert result.data["exit_code"] == 255


@pytest.mark.skipif(os.name == "nt", reason="进程组语义用 POSIX 验证")
async def test_timeout_kills_the_whole_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _fake_ssh(tmp_path)
    _set_candidates(monkeypatch, script)
    marker = tmp_path / "leaked"

    result = await _run(
        {
            "host": "10.0.0.20",
            "username": "admin",
            "command": f"/bin/sh -c 'sleep 0.8; touch {marker}'",
            "timeout_ms": 100,
        }
    )

    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_TASK_FAILED
    assert result.data is not None
    assert result.data["timed_out"] is True

    await asyncio.sleep(1.0)
    assert not marker.exists(), "进程组没有被完整终止，孙进程漏了出来"


@pytest.mark.skipif(os.name == "nt", reason="本用例的脚本引号按 POSIX shell 写")
async def test_output_is_capped_per_stream_and_flagged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _fake_ssh(tmp_path)
    _set_candidates(monkeypatch, script)
    inner = "import sys;sys.stdout.write('a'*70000);sys.stderr.write('b'*70000)"
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(inner)}"

    result = await _run({"host": "10.0.0.20", "username": "admin", "command": command})

    assert result.data is not None
    assert result.data["stdout"] == "a" * OUTPUT_LIMIT_BYTES
    assert result.data["stderr"] == "b" * OUTPUT_LIMIT_BYTES
    assert result.data["stdout_truncated"] is True
    assert result.data["stderr_truncated"] is True


async def test_command_and_password_are_not_logged_in_plaintext(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _fake_ssh(tmp_path)
    _set_candidates(monkeypatch, script)
    command_marker = "P7-02-command-secret-marker"
    password_marker = "P7-02-password-secret-marker"
    configure_logging(component="edge-ssh-test", level="info", log_dir=tmp_path / "log")

    result = await _run(
        {
            "host": "10.0.0.20",
            "username": "admin",
            "command": f"echo {command_marker}",
            "auth": {"password": password_marker},
        }
    )

    assert result.data is not None
    assert result.data["stdout"].strip() == command_marker, "命令确实执行了"
    for handler in logging.getLogger("coglink").handlers:
        handler.flush()
    log_text = (tmp_path / "log" / "edge-ssh-test.log").read_text(encoding="utf-8")
    assert command_marker not in log_text, "命令明文进了日志"
    assert password_marker not in log_text, "密码明文进了日志"
    assert "command_length" in log_text
    assert "command_sha256" in log_text


@pytest.fixture(autouse=True)
def _reset_logging() -> Iterator[None]:
    yield
    logger = logging.getLogger("coglink")
    for handler in list(logger.handlers):
        if getattr(handler, "_coglink_owned", False):
            logger.removeHandler(handler)
            handler.close()


@pytest.mark.parametrize(
    "code, stdout, stderr, setting, count, classification",
    [
        (255, b"", b"no matching host key type found", "auto", 3, "handshake_failed"),
        (255, b"", b"No matching MAC found", "auto", 3, "handshake_failed"),
        (255, b"", b"no common algorithms", "auto", 3, "handshake_failed"),
        (255, b"remote output", b"no matching host key", "auto", 1, "remote_failed"),
        (1, b"", b"no common algorithm", "auto", 1, "remote_failed"),
        (255, b"", b"Permission denied (publickey).", "auto", 1, "auth_failed"),
        (255, b"", b"no matching cipher", "off", 1, "handshake_failed"),
    ],
)
async def test_legacy_retry_requires_an_unexecuted_remote_command(
    tmp_path,
    monkeypatch,
    code,
    stdout,
    stderr,
    setting,
    count,
    classification,
):
    first, second, third = (tmp_path / name for name in ("first", "second", "third"))
    _set_candidates(monkeypatch, first, second, third)
    monkeypatch.setenv("COGLINK_SSH_LEGACY", setting)
    calls = []

    async def execute(params, ssh, engine, legacy_options, **kwargs):
        calls.append((ssh, legacy_options))
        return ssh_exec.SshOutcome(
            code,
            ssh_exec.StreamCapture(stdout, False),
            ssh_exec.StreamCapture(stderr, False),
            0,
            False,
        )

    monkeypatch.setattr(ssh_exec, "_execute", execute)
    result = await _run({"host": "target", "username": "u", "command": "id"})
    assert len(calls) == count
    assert calls[0] == (first, ())
    assert result.data["details"]["failure_kind"] == classification
    details = result.data["details"]
    assert details["engine"] == "openssh" and details["version"] == "OpenSSH_9.6p1"
    assert details["candidates"] == list(map(str, (first, second, third)))
    assert len(details["attempts"]) == count and "reason" not in details
    assert details["legacy_fallback"] == (count == 3)
    if count == 3:
        assert calls[1] == (first, ssh_resolve.legacy_profile((9, 6)))
        assert calls[2] == (second, ())
        assert details["source"] == "path"
    if classification != "remote_failed":
        assert result.outcome is TaskOutcome.FAILED
        assert result.error.details["failure_kind"] == classification


async def test_legacy_success_adds_options_to_argv(tmp_path, monkeypatch):
    script = _fake_ssh(
        tmp_path,
        body="""
for arg do
    if [ "$arg" = 'HostKeyAlgorithms=+ssh-rsa' ]; then echo success; exit 0; fi
done
echo 'no matching key exchange method found' >&2
exit 255
""",
    )
    monkeypatch.delenv("COGLINK_SSH_LEGACY", raising=False)
    _set_candidates(monkeypatch, script)
    result = await _run({"host": "target", "username": "u", "command": "id"})
    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data["stdout"] == "success\n"
    assert result.data["details"]["legacy_fallback"] is True
    assert [item["legacy"] for item in result.data["details"]["attempts"]] == [False, True]


@pytest.mark.parametrize("resolved", [False, True])
async def test_resolution_failures_have_a_fix_command(tmp_path, monkeypatch, resolved):
    _set_candidates(monkeypatch, *((tmp_path / "ssh",) if resolved else ()))
    monkeypatch.setattr(ssh_resolve, "probe", lambda path: ssh_resolve.SshProbe(False, None, ""))
    result = await _run({"host": "target", "username": "u", "command": "id"})
    assert result.error.code is ErrorCode.E_TASK_FAILED
    assert result.error.details["reason"] == ("unusable" if resolved else "missing")
    assert "failure_kind" not in result.error.details
    assert "doctor --fix-ssh" in result.error.hint


async def test_password_length_counts_utf8_bytes():
    result = await _run(
        {"host": "target", "username": "u", "command": "id", "password": "中" * 342}
    )
    assert result.error.code is ErrorCode.E_INVALID_PARAMS
    assert "1024 B" in result.error.message


@pytest.mark.parametrize(
    "password", ["a&b%PATH%c", 'p@ss"word', "ends in a space ", "中文", "p" * 1024]
)
async def test_windows_uses_independent_askpass_exe(tmp_path, monkeypatch, password):
    client = tmp_path / "System32" / "ssh.exe"
    _set_candidates(monkeypatch, client)
    monkeypatch.setattr(ssh_exec, "IS_WINDOWS", True)
    monkeypatch.setattr(ssh_resolve, "IS_WINDOWS", True)
    monkeypatch.setattr(ssh_exec.sys, "platform", "win32")
    monkeypatch.setattr(ssh_resolve, "exe_dir", lambda: tmp_path / "bin")
    helper = tmp_path / "bin" / "ssh" / "coglink-askpass.exe"
    helper.parent.mkdir(parents=True)
    helper.touch()
    monkeypatch.delenv(ssh_exec.PASSWORD_ENV, raising=False)

    async def spawn(argv, *, env):
        assert argv[0] == str(client)
        assert password not in argv
        assert env["SSH_ASKPASS"] == str(helper)
        assert env["SSH_ASKPASS_REQUIRE"] == "force" and env[ssh_exec.PASSWORD_ENV] == password
        raise PermissionError("simulated Windows spawn failure")

    monkeypatch.setattr(ssh_exec, "spawn", spawn)
    params = {"host": "target", "username": "u", "command": "id", "password": password}
    result = await _run(params)
    assert result.error.details["reason"] == "not_executable"
    assert ssh_exec.PASSWORD_ENV not in os.environ
    helper.unlink()
    result = await _run(params)
    assert result.error.details["reason"] == "missing"
    assert "doctor --fix-ssh" in result.error.hint
