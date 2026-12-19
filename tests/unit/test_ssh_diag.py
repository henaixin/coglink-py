"""`ssh_diag` 与 `build_argv` 诊断分支的单测。

覆盖纯逻辑与 POSIX 上可执行的子进程行为。Windows 专属的部分（真实的
`coglink-askpass.exe`、中文路径下的 `CreateProcess`）由真机验收，单测不假装
覆盖——那正是这次要定位的东西，用 mock 测它等于自问自答。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coglink.edge import ssh_diag
from coglink.edge.commands import _ssh_diag_check
from coglink.edge.ssh_exec import SshParams, build_argv
from coglink.edge.ssh_resolve import IS_WINDOWS


def _script(tmp_path: Path, body: str) -> Path:
    """一个可执行的 shell 替身，用来模拟 askpass 的输出行为。"""
    path = tmp_path / "askpass.sh"
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o700)
    return path


def _params(**overrides: object) -> SshParams:
    base: dict[str, object] = {
        "host": "10.0.0.1",
        "port": 22,
        "username": "root",
        "command": "echo ok",
        "timeout_ms": 30_000,
        "password": "s3cret",
        "private_key_path": None,
        "known_hosts": None,
    }
    base.update(overrides)
    return SshParams(**base)  # type: ignore[arg-type]


# --------------------------------------------------------------------- 开关与判据


def test_debug_switch_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ssh_diag.DEBUG_ENV, raising=False)
    assert ssh_diag.enabled() is False


@pytest.mark.parametrize("value", ["1", "true", "YES", "on", "anything"])
def test_debug_switch_accepts_truthy_values(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(ssh_diag.DEBUG_ENV, value)
    assert ssh_diag.enabled() is True


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off", "  OFF  "])
def test_debug_switch_rejects_falsey_values(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(ssh_diag.DEBUG_ENV, value)
    assert ssh_diag.enabled() is False


def test_non_ascii_path_detection() -> None:
    assert ssh_diag.has_non_ascii(Path("/opt/coglink/ssh/coglink-askpass.exe")) is False
    assert ssh_diag.has_non_ascii(Path("C:/用户/张三/ssh/coglink-askpass.exe")) is True


def test_fingerprint_never_contains_the_password() -> None:
    fingerprint = ssh_diag.fingerprint("hunter2-very-secret")
    assert "hunter2" not in fingerprint
    assert "len=19" in fingerprint
    assert "sha256=" in fingerprint


# --------------------------------------------------------------------- askpass 自检


async def test_askpass_selfcheck_ok(tmp_path: Path) -> None:
    helper = _script(tmp_path, 'printf "%s\\r\\n" "$COGLINK_SSH_PASSWORD"')
    check = await ssh_diag.check_askpass(helper, "p@ss word")
    assert check.status == "ok"
    assert check.ok is True


async def test_askpass_selfcheck_tolerates_lf_only(tmp_path: Path) -> None:
    """ssh 取首行，LF 与 CRLF 都能用；自检不该因为行尾差异判死。"""
    helper = _script(tmp_path, 'printf "%s\\n" "$COGLINK_SSH_PASSWORD"')
    check = await ssh_diag.check_askpass(helper, "abc")
    assert check.status == "ok"


async def test_askpass_selfcheck_preserves_trailing_carriage_return(tmp_path: Path) -> None:
    helper = _script(tmp_path, 'printf "%s\\r\\n" "$COGLINK_SSH_PASSWORD"')
    check = await ssh_diag.check_askpass(helper, "secret\\r")
    assert check.status == "ok"


async def test_askpass_selfcheck_detects_empty_output(tmp_path: Path) -> None:
    """这一条是「管道拿不到输出」那条根因的直接证据。"""
    helper = _script(tmp_path, "exit 0")
    check = await ssh_diag.check_askpass(helper, "abc")
    assert check.status == "empty"
    assert check.ok is False


async def test_askpass_selfcheck_detects_mismatch(tmp_path: Path) -> None:
    helper = _script(tmp_path, 'printf "something-else\\n"')
    check = await ssh_diag.check_askpass(helper, "abc")
    assert check.status == "mismatch"


async def test_askpass_selfcheck_reports_nonzero_exit(tmp_path: Path) -> None:
    helper = _script(tmp_path, 'echo "password is missing or empty" >&2; exit 2')
    check = await ssh_diag.check_askpass(helper, "abc")
    assert check.status == "exit_nonzero"
    assert check.exit_code == 2
    assert "missing" in check.detail


async def test_askpass_selfcheck_reports_spawn_failure(tmp_path: Path) -> None:
    """起不来的 helper：这正是「中文路径让 CreateProcess 失败」在现场的样子。"""
    check = await ssh_diag.check_askpass(tmp_path / "missing-askpass.exe", "abc")
    assert check.status == "spawn_failed"
    assert check.exit_code is None


def test_askpass_check_details_are_json_friendly() -> None:
    payload = ssh_diag.AskpassCheck("empty", "no bytes", 0).as_details()
    assert payload == {"status": "empty", "detail": "no bytes", "exit_code": 0}


# --------------------------------------------------------------------- argv


def test_argv_without_debug_keeps_error_level() -> None:
    argv = build_argv(_params(), ssh="ssh")
    assert "LogLevel=ERROR" in argv
    assert "LogLevel=DEBUG3" not in argv


def test_argv_with_debug_switches_to_debug3() -> None:
    argv = build_argv(_params(), ssh="ssh", debug=True)
    assert "LogLevel=DEBUG3" in argv
    assert "LogLevel=ERROR" not in argv


def test_argv_never_uses_dash_e() -> None:
    """`ssh -E` 会把致命错误也重定向进文件，stderr 变空——实测过，不能用。"""
    argv = build_argv(_params(), ssh="ssh", debug=True)
    assert "-E" not in argv


def test_argv_keeps_password_out_of_arguments() -> None:
    argv = build_argv(_params(password="s3cret"), ssh="ssh", debug=True)
    assert "s3cret" not in " ".join(argv)


# --------------------------------------------------------------------- stderr 拆分


def test_split_debug_removes_debug_lines_from_visible() -> None:
    raw = (
        b"debug1: Connecting to 10.0.0.1\n"
        b"debug3: Started with: ssh root@10.0.0.1 \"cat /etc/shadow\"\n"
        b"root@10.0.0.1: Permission denied (publickey,password).\n"
    )
    visible, debug_text = ssh_diag.split_debug(raw)
    assert visible == b"root@10.0.0.1: Permission denied (publickey,password).\n"
    assert "Started with" in debug_text


def test_split_debug_passes_through_when_nothing_to_split() -> None:
    visible, debug_text = ssh_diag.split_debug(b"Host key verification failed.\n")
    assert visible == b"Host key verification failed.\n"
    assert debug_text == ""


def test_split_debug_handles_empty_input() -> None:
    assert ssh_diag.split_debug(b"") == (b"", "")


def test_split_debug_keeps_auth_error_after_verbose_flood() -> None:
    raw = (b"Authenticated to host (10.0.0.1).\n" * 20_000) + b"Permission denied (password).\n"
    visible, _ = ssh_diag.split_debug(raw)
    assert b"Permission denied" in visible


# --------------------------------------------------------------------- 日志会话


def test_session_appends_and_reads_tail(tmp_path: Path) -> None:
    session = ssh_diag.DiagSession(tmp_path / "ssh.log")
    session.append("debug1: Connecting")
    session.append("debug1: askpass")
    tail = session.tail()
    assert tail is not None and "askpass" in tail


def test_session_without_path_writes_nothing() -> None:
    session = ssh_diag.DiagSession(None)
    assert session.append("debug1: x") is None
    assert session.tail() is None


def test_session_scrubs_the_remote_command(tmp_path: Path) -> None:
    """`debug3: Started with:` 会抄一遍完整 argv，命令必须被替换掉。"""
    session = ssh_diag.DiagSession(tmp_path / "ssh.log", secret="cat /etc/shadow")
    session.append('debug3: Started with: ssh root@h "cat /etc/shadow"')
    text = session.tail() or ""
    assert "cat /etc/shadow" not in text
    assert "<command>" in text


def test_prune_keeps_only_the_newest(tmp_path: Path) -> None:
    import os

    # `prune` 与 `session_for` 语义一致：参数是 cache_root，日志在 `diag/` 下。
    diag = tmp_path / "diag"
    diag.mkdir()
    for index in range(5):
        path = diag / f"ssh-{index}.log"
        path.write_text("x", encoding="utf-8")
        os.utime(path, (index, index))
    removed = ssh_diag.prune(tmp_path, keep=2)
    assert removed == 3
    assert {item.name for item in diag.glob("ssh-*.log")} == {"ssh-3.log", "ssh-4.log"}


def test_prune_is_safe_when_directory_is_missing(tmp_path: Path) -> None:
    assert ssh_diag.prune(tmp_path / "nope") == 0


# --------------------------------------------------------------------- doctor 分支


@pytest.mark.skipif(IS_WINDOWS, reason="该断言只对 POSIX 的 not_applicable 分支成立")
def test_doctor_ssh_diag_is_not_applicable_on_posix(tmp_path: Path) -> None:
    result = _ssh_diag_check(tmp_path)
    assert result["ok"] is True
    assert result["reason"] == "not_applicable"
