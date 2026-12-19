"""R7 / P7-02：`ssh_exec` 的参数、主机密钥策略、密码通道、超时与输出截断。

`ssh_exec` 是 `ljb_call(action="ssh_exec", params=…)` 的一个 action，不是新的 MCP 工具
（17 个工具的判据见 `tests/integration/test_mcp_surface.py::test_mcp_001`）。

按任务书要求，本版本不引入 paramiko（`uv.lock` 里没有），走系统 `ssh` 子进程：

- 主机密钥默认 `StrictHostKeyChecking=accept-new`，不允许无校验连接（`05` 的安全要求）；
- 密码进 argv 的路径被彻底堵死：plink 走 `-pwfile` 临时文件，OpenSSH 走 `SSHPASS` 环境变量；
  askpass 机制在 R28 已删除，Windows 也不再随包 OpenSSH；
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
from unittest.mock import AsyncMock

import pytest

from coglink.common.ids import new_conn_id, new_request_id, new_task_id
from coglink.common.log import configure_logging
from coglink.edge import putty_resolve, ssh_exec, ssh_resolve
from coglink.edge.process import StreamCapture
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


@pytest.fixture
def posix_sshpass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把 sshpass 桩成"剥掉 -e、把剩下的交给 ssh"，让 POSIX 口令路径可测。"""
    helper = tmp_path / "sshpass"
    helper.write_text('#!/bin/sh\nshift 1\nexec "$@"\n', encoding="utf-8")
    helper.chmod(0o755)
    monkeypatch.setattr(ssh_resolve, "sshpass_binary", lambda **_: helper)
    return helper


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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, posix_sshpass: Path
) -> None:
    """假 ssh 只从环境变量读密码，证明密码通道不是 argv。"""
    secret = "P7-02-ssh-password-marker"
    script = _fake_ssh(
        tmp_path,
        'if [ "$SSHPASS" = "P7-02-ssh-password-marker" ]; '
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, posix_sshpass: Path
) -> None:
    """顶层 `password` 与 `auth.password` 走同一条 SSHPASS 环境通道。"""
    secret = "P7-03-top-level-password-marker"
    script = _fake_ssh(
        tmp_path,
        'if [ "$SSHPASS" = "P7-03-top-level-password-marker" ]; '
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, posix_sshpass: Path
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
async def test_compat_retry_requires_an_unexecuted_remote_command(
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
    monkeypatch.setenv("COGLINK_SSH_KEX_COMPAT", setting)
    calls = []

    async def execute(argv, *, password, use_sshpass, timeout, diag=None):
        # 新契约只给拼好的 argv：ssh 可执行文件是 argv[0]，兼容选项通过 `-o` 传入。
        compat = tuple(arg.partition("=")[2] and arg for arg in argv if "+ssh-rsa" in arg)
        calls.append((Path(argv[0]), compat))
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
    assert details["handshake_relaxed"] == (count == 3)
    if count == 3:
        assert calls[1] == (first, ssh_resolve.compat_profile((9, 6)))
        assert calls[2] == (second, ())
        assert details["source"] == "path"
    if classification != "remote_failed":
        assert result.outcome is TaskOutcome.FAILED
        assert result.error.details["failure_kind"] == classification


async def test_compat_success_adds_options_to_argv(tmp_path, monkeypatch):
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
    monkeypatch.delenv("COGLINK_SSH_KEX_COMPAT", raising=False)
    _set_candidates(monkeypatch, script)
    result = await _run({"host": "target", "username": "u", "command": "id"})
    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data["stdout"] == "success\n"
    assert result.data["details"]["handshake_relaxed"] is True
    assert [item["compat"] for item in result.data["details"]["attempts"]] == [False, True]


@pytest.mark.parametrize("resolved", [False, True])
async def test_resolution_failures_have_a_fix_command(tmp_path, monkeypatch, resolved):
    _set_candidates(monkeypatch, *((tmp_path / "ssh",) if resolved else ()))
    monkeypatch.setattr(ssh_resolve, "probe", lambda path: ssh_resolve.SshProbe(False, None, ""))
    result = await _run({"host": "target", "username": "u", "command": "id"})
    assert result.error.code is ErrorCode.E_TASK_FAILED
    assert result.error.details["reason"] == ("unusable" if resolved else "missing")
    assert "failure_kind" not in result.error.details
    assert "doctor --json" in result.error.hint


async def test_password_length_counts_utf8_bytes():
    result = await _run(
        {"host": "target", "username": "u", "command": "id", "password": "中" * 342}
    )
    assert result.error.code is ErrorCode.E_INVALID_PARAMS
    assert "1024 B" in result.error.message


# ------------------------------------------------------- POSIX：sshpass 优先


def _fake_sshpass(tmp_path: Path, body: str) -> Path:
    """假 sshpass：`-e` 时把 SSHPASS 与 argv 记下来，再把剩下的交给 ssh。"""
    script = tmp_path / "sshpass"
    script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    script.chmod(0o755)
    return script


async def test_posix_password_prefers_sshpass_and_keeps_it_out_of_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = tmp_path / "record"
    record.mkdir()
    helper = _fake_sshpass(
        tmp_path,
        'printf %s "$SSHPASS" > "$RECORD/pw"\n'
        'printf "%s\\n" "$@" > "$RECORD/argv"\n'
        'shift 1\n'
        'exec "$@"\n',
    )
    shim = _fake_ssh(tmp_path, 'echo "remote-ok"\n')
    _set_candidates(monkeypatch, shim)
    monkeypatch.setattr(ssh_exec, "IS_WINDOWS", False)
    monkeypatch.setattr(ssh_resolve, "sshpass_binary", lambda **_: helper)
    monkeypatch.setenv("RECORD", str(record))

    result = await _run({"host": "h", "username": "u", "command": "id", "password": "p@ss"})

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data["stdout"] == "remote-ok\n"
    assert (record / "pw").read_text(encoding="utf-8") == "p@ss"
    forwarded = (record / "argv").read_text(encoding="utf-8").splitlines()
    # argv[0] 是 `-e`，argv[1] 才是真的 ssh：口令只经环境，不进命令行。
    assert forwarded[0] == "-e"
    assert forwarded[1] == str(shim)
    assert "p@ss" not in " ".join(forwarded)
    assert result.data["details"]["password_channel"]["kind"] == "sshpass"


async def test_posix_password_without_sshpass_fails_before_running_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POSIX 只剩 sshpass 一条口令通道：没有它就直接报可执行的错，不假装在跑。"""
    shim = _fake_ssh(tmp_path, 'echo "should-not-run"\n')
    _set_candidates(monkeypatch, shim)
    monkeypatch.setattr(ssh_exec, "IS_WINDOWS", False)
    monkeypatch.setattr(ssh_resolve, "sshpass_binary", lambda **_: None)
    # 两个分支给的修法不同，必须把"没装"和"装了没 pty"分开打桩。
    monkeypatch.setattr(ssh_resolve, "sshpass_found", lambda **_: None)

    result = await _run({"host": "h", "username": "u", "command": "id", "password": "pw"})

    assert result.error.code is ErrorCode.E_TASK_FAILED
    assert result.error.details["reason"] == "sshpass_missing"
    assert "COGLINK_SSHPASS_BIN" in result.error.message


async def test_posix_sshpass_without_pty_points_at_devpts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """装了 sshpass 但容器没有 /dev/ptmx：提示要挂 devpts，而不是让人再装一遍。"""
    shim = _fake_ssh(tmp_path, 'echo "should-not-run"\n')
    _set_candidates(monkeypatch, shim)
    monkeypatch.setattr(ssh_exec, "IS_WINDOWS", False)
    monkeypatch.setattr(ssh_resolve, "sshpass_binary", lambda **_: None)
    monkeypatch.setattr(ssh_resolve, "sshpass_found", lambda **_: Path("/usr/bin/sshpass"))

    result = await _run({"host": "h", "username": "u", "command": "id", "password": "pw"})

    assert result.error.details["reason"] == "sshpass_missing"
    assert "devpts" in result.error.message


async def test_sshpass_local_failure_is_not_reported_as_a_remote_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    helper = _fake_sshpass(
        tmp_path,
        'echo "Failed to get a pseudo terminal: No such file or directory" >&2\n'
        "exit 3\n",
    )
    shim = _fake_ssh(tmp_path, 'echo "should-not-run"\n')
    _set_candidates(monkeypatch, shim)
    monkeypatch.setattr(ssh_exec, "IS_WINDOWS", False)
    monkeypatch.setattr(ssh_resolve, "sshpass_binary", lambda **_: helper)

    result = await _run({"host": "h", "username": "u", "command": "id", "password": "pw"})

    assert result.error.code is ErrorCode.E_TASK_FAILED
    assert result.error.details["reason"] == "sshpass_failed"
    # 关键：不能落成"远端命令失败"，也不能为兼容旧设备而放宽握手算法。
    assert "failure_kind" not in (result.data or {}).get("details", {})
    assert "handshake_relaxed" not in (result.data or {}).get("details", {})


@pytest.mark.parametrize(
    ("code", "stderr", "failure_kind"),
    [
        (5, "Permission denied (password).", "auth_failed"),
        (6, "Host key verification failed.", "handshake_failed"),
        (5, "remote application exit", "remote_failed"),
    ],
)
async def test_sshpass_exit_codes_require_matching_ssh_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, stderr: str, failure_kind: str
) -> None:
    helper = _fake_sshpass(tmp_path, f'echo "{stderr}" >&2\nexit {code}\n')
    shim = _fake_ssh(tmp_path, 'echo "remote output"\n')
    _set_candidates(monkeypatch, shim)
    monkeypatch.setattr(ssh_exec, "IS_WINDOWS", False)
    monkeypatch.setattr(ssh_resolve, "sshpass_binary", lambda **_: helper)
    result = await _run({"host": "h", "username": "u", "command": "id", "password": "pw"})
    assert result.data["details"]["failure_kind"] == failure_kind
    expected = TaskOutcome.SUCCEEDED if failure_kind == "remote_failed" else TaskOutcome.FAILED
    assert result.outcome is expected


async def test_sshpass_exit_three_is_local_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    helper = _fake_sshpass(
        tmp_path, 'echo "Failed to get a pseudo terminal" >&2\nexit 3\n'
    )
    shim = _fake_ssh(tmp_path, 'echo "should-not-run"\n')
    _set_candidates(monkeypatch, shim)
    monkeypatch.setattr(ssh_exec, "IS_WINDOWS", False)
    monkeypatch.setattr(ssh_resolve, "sshpass_binary", lambda **_: helper)
    result = await _run({"host": "h", "username": "u", "command": "id", "password": "pw"})
    assert result.error.details["reason"] == "sshpass_failed"
    assert "failure_kind" not in result.error.details


def test_host_key_rejection_on_255_is_a_handshake_failure() -> None:
    """主机密钥被拒也是 255；落成 remote_failed 会被当成任务成功返回。"""
    outcome = ssh_exec.SshOutcome(
        exit_code=255,
        stdout=StreamCapture(data=b"", truncated=False),
        stderr=StreamCapture(data=b"@@@\nHost key verification failed.\n", truncated=False),
        duration_ms=1,
        timed_out=False,
    )
    assert ssh_exec.OpenSSHEngine().classify(outcome) == "handshake_failed"


def test_sshpass_classification_reads_the_pty_stream() -> None:
    """sshpass 把 pty 输出转到自己的 stdout，判定不能要求 stdout 为空。

    真实 sshpass 不 exec ssh，而是从 pty 主端读回一切写到自己的 stdout；
    照搬 OpenSSHEngine 的 `not stdout` 前提，口令失败会变成“任务成功”。
    """
    def outcome(stdout: bytes, stderr: bytes, code: int = 255) -> ssh_exec.SshOutcome:
        return ssh_exec.SshOutcome(
            exit_code=code,
            stdout=StreamCapture(data=stdout, truncated=False),
            stderr=StreamCapture(data=stderr, truncated=False),
            duration_ms=1,
            timed_out=False,
        )

    assert ssh_exec._classify_sshpass(outcome(b"Permission denied (password).\n", b"")) == (
        "auth_failed"
    )
    assert ssh_exec._classify_sshpass(
        outcome(b"Host key verification failed.\n", b"")
    ) == "handshake_failed"


async def test_host_key_rejection_does_not_trigger_compat_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """主机密钥被拒不是算法问题：放宽算法只会多烧两次连接，还可能把原因盖成超时。"""
    shim = _fake_ssh(tmp_path, 'echo "Host key verification failed." >&2\nexit 255\n')
    _set_candidates(monkeypatch, shim)
    monkeypatch.setenv("COGLINK_SSH_KEX_COMPAT", "auto")

    result = await _run({"host": "h", "username": "u", "command": "id"})

    details = result.data["details"]
    assert details["host_key_rejected"] is True
    assert details["failure_kind"] == "handshake_failed"
    assert len(details["attempts"]) == 1
    # 该键默认就是 False，只关心有没有被置真。
    assert details.get("handshake_relaxed") is not True


# ------------------------------------------------------- Windows：内置 plink


def _fingerprint(char: str = "A") -> str:
    return "SHA256:" + char * 43


def test_plink_argv_keeps_the_password_out_of_the_command_line() -> None:
    params = parse_params({"host": "10.0.0.20", "username": "admin", "command": "id"})
    argv = ssh_exec.PlinkEngine().build_argv(
        params,
        plink="C:\\Program Files\\coglink\\putty\\plink.exe",
        password_file=Path("/tmp/pw.txt"),
        hostkey=_fingerprint(),
    )

    assert argv == [
        "C:\\Program Files\\coglink\\putty\\plink.exe",
        "-batch",
        "-ssh",
        "-P",
        "22",
        "-l",
        "admin",
        "-pwfile",
        "/tmp/pw.txt",
        "-hostkey",
        _fingerprint(),
        "10.0.0.20",
        "id",
    ]
    # 密码文件路径可以出现在 argv 里，密码本身不行；plink 也没有 sshpass 那种 -e 通道。
    assert "-pw" not in argv and all("password" not in arg for arg in argv)


def test_plink_argv_uses_the_private_key_when_given(tmp_path: Path) -> None:
    key = tmp_path / "id.ppk"
    key.write_text("PuTTY-User-Key-File-3: ssh-ed25519\n", encoding="utf-8")
    params = parse_params(
        {"host": "target", "username": "u", "command": "id", "auth": {"private_key_path": str(key)}}
    )
    argv = ssh_exec.PlinkEngine().build_argv(params, plink="plink", ppk=str(key))

    assert argv[argv.index("-i") + 1] == str(key)
    assert "-pwfile" not in argv


def test_plink_rejects_openssh_only_compat_options() -> None:
    """plink 没有 `-o HostKeyAlgorithms=` 这种开关，硬塞会失败在 argv 解析阶段。"""
    params = parse_params({"host": "target", "username": "u", "command": "id"})
    with pytest.raises(ValueError):
        ssh_exec.PlinkEngine().build_argv(params, plink="plink", compat_options=("-o", "x"))


@pytest.mark.parametrize(
    ("code", "stderr", "expected"),
    [
        (0, b"", None),
        (1, b"Unable to open connection: Host does not exist", "remote_failed"),
        (1, b"FATAL ERROR: Network error: Connection refused", "remote_failed"),
        (1, b"Access denied", "auth_failed"),
        (1, b"Authentication failed: no supported authentication method", "auth_failed"),
        (1, b"FATAL ERROR: Cannot confirm a host key in batch mode", "handshake_failed"),
        (1, b"WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!", "handshake_failed"),
        (255, b"some other failure", "remote_failed"),
    ],
)
def test_plink_classification(code: int, stderr: bytes, expected: str | None) -> None:
    outcome = ssh_exec.SshOutcome(
        exit_code=code,
        stdout=StreamCapture(data=b"", truncated=False),
        stderr=StreamCapture(data=stderr, truncated=False),
        duration_ms=1,
        timed_out=False,
    )
    assert ssh_exec.PlinkEngine().classify(outcome) == expected


def test_plink_timeout_is_its_own_failure() -> None:
    outcome = ssh_exec.SshOutcome(
        exit_code=None,
        stdout=StreamCapture(data=b"", truncated=False),
        stderr=StreamCapture(data=b"", truncated=False),
        duration_ms=1,
        timed_out=True,
    )
    assert ssh_exec.PlinkEngine().classify(outcome) == "timeout"


@pytest.fixture
def plink_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Windows 场景：包里有 plink，口令走 -pwfile。"""
    monkeypatch.setattr(putty_resolve, "engine_choice", lambda **_: "plink")
    monkeypatch.setattr(putty_resolve, "connect_probe_enabled", lambda: False)
    tool = putty_resolve.PuttyTool(tmp_path / "putty" / "plink.exe", "bundled", "Release 0.85")
    monkeypatch.setattr(putty_resolve, "plink_state", lambda **_: (tool, ""))
    return tool.path


def _ok_outcome() -> ssh_exec.SshOutcome:
    return ssh_exec.SshOutcome(
        exit_code=0,
        stdout=StreamCapture(data=b"output\n", truncated=False),
        stderr=StreamCapture(data=b"", truncated=False),
        duration_ms=1,
        timed_out=False,
    )


async def test_plink_delivers_the_password_through_a_deleted_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plink_env: Path
) -> None:
    execute = AsyncMock(return_value=_ok_outcome())
    monkeypatch.setattr(ssh_exec, "_execute", execute)

    result = await _run(
        {
            "host": "target",
            "username": "u",
            "command": "id",
            "password": "pw-secret",
            "ssh_cache_root": str(tmp_path / "state" / "ssh"),
        }
    )

    assert result.outcome is TaskOutcome.SUCCEEDED
    argv = execute.await_args.args[0]
    assert argv[0] == str(plink_env) and argv[1] == "-batch"
    password_file = Path(argv[argv.index("-pwfile") + 1])
    assert "pw-secret" not in argv and not password_file.exists()
    details = result.data["details"]  # type: ignore[index]
    assert details["engine"] == "plink" and details["source"] == "bundled"
    assert details["version"] == "Release 0.85"
    assert details["password_channel"]["kind"] == "pwfile"


async def test_plink_retries_once_with_the_learned_host_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plink_env: Path
) -> None:
    """首连没有 -batch 可确认的主机密钥：从 stderr 取指纹再连一次，而不是直接失败。"""
    rejected = ssh_exec.SshOutcome(
        exit_code=1,
        stdout=StreamCapture(data=b"", truncated=False),
        stderr=StreamCapture(
            data=(
                b"The server's host key is not cached in the registry.\n"
                + _fingerprint().encode()
                + b"\nFATAL ERROR: Cannot confirm a host key in batch mode\n"
            ),
            truncated=False,
        ),
        duration_ms=1,
        timed_out=False,
    )
    execute = AsyncMock(side_effect=[rejected, _ok_outcome()])
    monkeypatch.setattr(ssh_exec, "_execute", execute)

    result = await _run({"host": "target", "username": "u", "command": "id"})

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert execute.await_count == 2
    first, second = (call.args[0] for call in execute.await_args_list)
    assert "-hostkey" not in first
    assert second[second.index("-hostkey") + 1] == _fingerprint()
    assert result.data["details"]["hostkey_retry"] is True  # type: ignore[index]


async def test_plink_missing_puttygen_fails_private_key_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plink_env: Path
) -> None:
    key = tmp_path / "id_ed25519"
    key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n", encoding="utf-8")
    monkeypatch.setattr(putty_resolve, "puttygen", lambda **_: None)
    execute = AsyncMock(return_value=_ok_outcome())
    monkeypatch.setattr(ssh_exec, "_execute", execute)

    result = await _run(
        {"host": "target", "username": "u", "command": "id", "auth": {"private_key_path": str(key)}}
    )

    assert result.outcome is TaskOutcome.FAILED
    assert result.error.details["reason"] == "puttygen_missing"  # type: ignore[index]
    assert "puttygen.exe" in result.error.hint
    execute.assert_not_called()


@pytest.mark.parametrize("reason", ["plink_missing", "plink_unusable"])
async def test_plink_failure_falls_back_to_system_openssh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    script = _fake_ssh(tmp_path)
    _set_candidates(monkeypatch, script)
    monkeypatch.setattr(putty_resolve, "engine_choice", lambda **_: "plink")
    monkeypatch.setattr(putty_resolve, "plink_state", lambda **_: (None, reason))

    result = await _run({"host": "10.0.0.20", "username": "u", "command": "printf out"})

    assert result.outcome is TaskOutcome.SUCCEEDED
    details = result.data["details"]  # type: ignore[index]
    assert details["engine"] == "openssh"
    assert details["engine_fallback"] == reason


@pytest.mark.parametrize("reason", ["plink_missing", "plink_unusable"])
async def test_windows_password_auth_without_plink_refuses_to_fall_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """Windows 回退的 OpenSSH 没有口令通道（askpass 已删），不能假装能连。"""
    monkeypatch.setattr(putty_resolve, "engine_choice", lambda **_: "plink")
    monkeypatch.setattr(putty_resolve, "plink_state", lambda **_: (None, reason))
    monkeypatch.setattr(ssh_exec, "IS_WINDOWS", True)
    monkeypatch.setattr(ssh_resolve, "IS_WINDOWS", True)
    _set_candidates(monkeypatch, tmp_path / "ssh.exe")

    result = await _run({"host": "target", "username": "u", "command": "id", "password": "pw"})

    assert result.outcome is TaskOutcome.FAILED
    assert result.error.details["reason"] == reason  # type: ignore[index]
    # 回退说明要给出可行路径：装/带 plink，或显式改用 PATH 里的 OpenSSH。
    assert "plink" in result.error.hint and "COGLINK_SSH_ENGINE=openssh" in result.error.hint


@pytest.mark.parametrize(
    ("spawn_error", "reason"),
    [(PermissionError, "plink_unusable"), (FileNotFoundError, "plink_missing")],
)
async def test_plink_spawn_oserror_is_reported_and_cleans_up_password_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    plink_env: Path,
    spawn_error: type[OSError],
    reason: str,
) -> None:
    if spawn_error is PermissionError:
        plink_env.parent.mkdir()
        plink_env.touch()
    execute = AsyncMock(side_effect=spawn_error())
    monkeypatch.setattr(ssh_exec, "_execute", execute)

    result = await _run(
        {
            "host": "target",
            "username": "u",
            "command": "id",
            "password": "pw-secret",
            "ssh_cache_root": str(tmp_path / "state" / "ssh"),
        }
    )

    assert result.outcome is TaskOutcome.FAILED
    assert result.error.details["reason"] == reason  # type: ignore[index]
    assert result.error.details["attempts"][0]["reason"] == reason  # type: ignore[index]
    assert "COGLINK_PLINK_BIN" in result.error.hint
    argv = execute.await_args.args[0]
    assert not Path(argv[argv.index("-pwfile") + 1]).exists()
