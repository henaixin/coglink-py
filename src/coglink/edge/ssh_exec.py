"""Run the ssh_exec action through plink (Windows) or a resolved local OpenSSH client.

Windows edge 包内置 PuTTY，默认引擎是 `plink`；plink 缺失或跑不起来时回退到系统级
OpenSSH（`specs/R28-windows-plink.md`）。Linux 恒为 OpenSSH + sshpass，不打包 PuTTY。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final, Literal, Protocol

from coglink.common.log import get_logger
from coglink.edge import putty_resolve, ssh_diag, ssh_resolve
from coglink.edge.process import (
    IS_WINDOWS,
    StreamCapture,
    capture,
    decode,
    kill_process_group,
    spawn,
)
from coglink.edge.runner import ProgressSink
from coglink.protocol.errors import ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.ws import ResultMessage, TaskMessage, TaskOutcome

logger = get_logger(__name__)

#: 动作名，与 `LANE_BY_ACTION` / center 的 `SUPPORTED_ACTIONS` 一致。
SSH_EXEC: Final = "ssh_exec"

#: `timeout_ms` 缺省值与上限。
DEFAULT_TIMEOUT_MS: Final = 30_000
MAX_TIMEOUT_MS: Final = 600_000

#: 每个输出流最多回传的字节数（stdout 与 stderr 各自计算）。
OUTPUT_LIMIT_BYTES: Final = 64 * 1024

#: 默认 SSH 端口。
DEFAULT_PORT: Final = 22

#: 端口合法区间。
MIN_PORT: Final = 1
MAX_PORT: Final = 65_535

# --------------------------------------------------------------------- 参数


class ParamError(ValueError):
    """参数不合法。携带一句人读说明，直接进 `E_INVALID_PARAMS` 的 message。"""


@dataclass(frozen=True, slots=True)
class SshParams:
    """校验后的 ssh 执行参数。`password` 与 `private_key_path` 至多一个。"""

    host: str
    port: int
    username: str
    command: str
    timeout_ms: int
    password: str | None
    private_key_path: str | None
    known_hosts: str | None


def _require_text(params: dict[str, object], key: str, label: str) -> str:
    raw = params.get(key)
    if not isinstance(raw, str) or not raw.strip():
        raise ParamError(f"{label} 必须是非空字符串")
    if "\x00" in raw:
        raise ParamError(f"{label} 不能包含 NUL 字符")
    return raw.strip() if key != "command" else raw


def _parse_host(params: dict[str, object]) -> str:
    host = _require_text(params, "host", "host")
    if any(char.isspace() for char in host):
        raise ParamError("host 不能包含空白字符")
    if host.startswith("-"):
        raise ParamError("host 不能以 - 开头")
    if "://" in host or "/" in host or "@" in host:
        raise ParamError("host 只能是主机名或 IP，不带协议、路径与用户名")
    return host


def _parse_username(params: dict[str, object]) -> str:
    username = _require_text(params, "username", "username")
    if any(char.isspace() for char in username):
        raise ParamError("username 不能包含空白字符")
    if username.startswith("-") or "@" in username:
        raise ParamError("username 不能以 - 开头，也不能包含 @")
    return username


def _parse_command(params: dict[str, object]) -> str:
    return _require_text(params, "command", "command")


def _parse_port(params: dict[str, object]) -> int:
    raw = params.get("port", DEFAULT_PORT)
    # bool 是 int 的子类，`True` 会被当成端口 1——显式排掉。
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ParamError("port 必须是整数")
    if not MIN_PORT <= raw <= MAX_PORT:
        raise ParamError(f"port 必须在 {MIN_PORT}~{MAX_PORT} 之间，实际 {raw}")
    return raw


def _parse_timeout_ms(params: dict[str, object]) -> int:
    raw = params.get("timeout_ms", DEFAULT_TIMEOUT_MS)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ParamError("timeout_ms 必须是整数毫秒")
    if raw <= 0:
        raise ParamError(f"timeout_ms 必须为正，实际 {raw}")
    # 契约：越界按上限截断，不报错。
    return min(raw, MAX_TIMEOUT_MS)


def _optional_path(params: dict[str, object], key: str, label: str) -> str | None:
    raw = params.get(key)
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise ParamError(f"{label} 必须是非空字符串")
    if "\x00" in raw:
        raise ParamError(f"{label} 不能包含 NUL 字符")
    return raw


def _validate_password(value: object, label: str) -> str:
    if not isinstance(value, str) or value == "":
        raise ParamError(f"{label} 必须是非空字符串")
    if "\x00" in value:
        raise ParamError(f"{label} 不能包含 NUL 字符")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise ParamError(f"{label} 必须是有效的 UTF-8 文本") from exc
    if size > 1024:
        raise ParamError(f"{label} 长度不能超过 1024 B")
    return value


def _parse_auth(params: dict[str, object]) -> tuple[str | None, str | None]:
    """解析鉴权：`auth.password` / `auth.private_key_path`，或顶层 `password`。

    顶层 `password` 与 `auth.password` **等价**（题面写法就是顶层）。两者同时出现
    视为参数冲突——静默选一个会让调用方以为另一份生效，R7 的 `Permission denied`
    正是这么来的。
    """
    raw = params.get("auth")
    top_level_password = params.get("password")
    if top_level_password is not None:
        if raw is not None:
            raise ParamError("password 与 auth 不能同时提供")
        return _validate_password(top_level_password, "password"), None
    if raw is None:
        return None, None
    if not isinstance(raw, dict):
        raise ParamError("auth 必须是对象")
    password = raw.get("password")
    private_key_path = raw.get("private_key_path")
    if password is not None:
        password = _validate_password(password, "auth.password")
    if private_key_path is not None:
        if not isinstance(private_key_path, str) or not private_key_path.strip():
            raise ParamError("auth.private_key_path 必须是非空字符串")
        if "\x00" in private_key_path:
            raise ParamError("auth.private_key_path 不能包含 NUL 字符")
    if (password is None) == (private_key_path is None):
        raise ParamError("auth 必须且只能提供 password 或 private_key_path 之一")
    return password, private_key_path


def parse_params(params: dict[str, object]) -> SshParams:
    """解析并校验参数。任何不合规都抛 `ParamError`。"""
    password, private_key_path = _parse_auth(params)
    return SshParams(
        host=_parse_host(params),
        port=_parse_port(params),
        username=_parse_username(params),
        command=_parse_command(params),
        timeout_ms=_parse_timeout_ms(params),
        password=password,
        private_key_path=private_key_path,
        known_hosts=_optional_path(params, "known_hosts", "known_hosts"),
    )


# --------------------------------------------------------------------- 错误对象


def invalid_params_error(request_id: str, detail: str) -> ErrorObject:
    return ErrorObject(
        code=ErrorCode.E_INVALID_PARAMS,
        message=f"ssh_exec 参数非法：{detail}",
        retryable=False,
        source=ErrorSource.EDGE_AGENT,
        request_id=request_id,
        hint=(
            '形如 {"host": "10.0.0.20", "username": "admin", '
            '"command": "uname -a", "auth": {"password": "***"}}'
        ),
    )


def task_failed_error(
    request_id: str, message: str, *, details: dict[str, object], hint: str | None = None
) -> ErrorObject:
    """明确执行失败（含超时被终止）。`E_TASK_FAILED` 不可自动重试。"""
    return ErrorObject(
        code=ErrorCode.E_TASK_FAILED,
        message=message,
        retryable=False,
        source=ErrorSource.EDGE_AGENT,
        request_id=request_id,
        details=details,
        hint=hint,
    )


# --------------------------------------------------------------------- 平台分支


def _connect_timeout_s(timeout_ms: int) -> int:
    """ssh 的 `ConnectTimeout` 以秒为单位，向上取整且至少 1 秒。"""
    return max(1, (timeout_ms + 999) // 1000)


def build_argv(
    params: SshParams,
    *,
    ssh: str = "ssh",
    compat: bool = False,
    compat_options: tuple[str, ...] = (),
    debug: bool = False,
) -> list[str]:
    """把参数转成 `ssh` 的 argv。**密码永远不进这里。**

    ``debug`` 只在诊断开关打开时给真。它把 ``LogLevel`` 提到 ``DEBUG3``，但
    `debugN:` 行由 `ssh_diag.split_debug` 从 stderr 里拆走，`data.stderr` 的
    可见内容与不带诊断时逐字一致。

    刻意**不用** ``ssh -E <file>``：实测（OpenSSH 10.2p1）它会把致命错误也重定向
    进文件，`stderr` 变空，等于让诊断模式下的 `data.stderr` 比平时更少。而且
    ``-E`` 的路径一旦含中文，ssh 自己的文件接口可能打不开——那正是要诊断的场景。
    """
    argv = [
        ssh,
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ConnectTimeout=" + str(_connect_timeout_s(params.timeout_ms)),
        "-o",
        "ConnectionAttempts=1",
        "-o",
        "NumberOfPasswordPrompts=1",
        "-o",
        "RequestTTY=no",
        "-o",
        "LogLevel=" + ("DEBUG3" if debug else "ERROR"),
    ]
    if params.known_hosts is not None:
        argv += ["-o", f"UserKnownHostsFile={params.known_hosts}"]
    if params.password is not None:
        # 密码认证：关掉键盘交互式以外的自动尝试，避免用错本机密钥后静默失败。
        argv += [
            "-o",
            "BatchMode=no",
            "-o",
            "PreferredAuthentications=password,keyboard-interactive",
            "-o",
            "PubkeyAuthentication=no",
        ]
    else:
        argv += ["-o", "BatchMode=yes"]
    if params.private_key_path is not None:
        argv += ["-i", params.private_key_path, "-o", "IdentitiesOnly=yes"]
    if compat:
        for option in compat_options:
            argv += ["-o", option]
    argv += ["-p", str(params.port), f"{params.username}@{params.host}", params.command]
    return argv


@contextlib.contextmanager
def _password_environment(password: str | None, *, use_sshpass: bool) -> Iterator[dict[str, str]]:
    """口令只走 sshpass 的环境变量；askpass 机制已整体删除。

    `SSH_ASKPASS` / `SSH_ASKPASS_REQUIRE` 仍要清掉：本机 shell 里若留着它们，
    sshpass 给 ssh 的伪终端与 askpass 会抢同一个提示（历史故障）。
    """
    env = dict(os.environ)
    env.pop("SSH_ASKPASS", None)
    env.pop("SSH_ASKPASS_REQUIRE", None)
    if password is not None and use_sshpass:
        # sshpass 用 `-e` 读这个变量，口令因此不进 argv。
        env["SSHPASS"] = password
    yield env


FailureKind = Literal["handshake_failed", "auth_failed", "remote_failed", "timeout"]
_HANDSHAKE_FAILURE = re.compile(
    rb"\b(?:no matching (?:host key|key exchange|key type|cipher|mac)\b|"
    rb"no common algorithms?\b)",
    re.IGNORECASE,
)
_AUTH_FAILURE = re.compile(rb"(?:permission denied \(.*\)|too many authentication failures)", re.I)
#: 主机密钥**校验**失败（不是"算不出共同算法"——那是 `_HANDSHAKE_FAILURE` 的事）。
#: 只看这几句原文，避免把 "no matching host key type" 这类协商问题误当成已知主机被改。
_HOST_KEY_FAILURE = re.compile(
    rb"Host key verification failed|REMOTE HOST IDENTIFICATION HAS CHANGED"
    rb"|host key for .* has changed|POSSIBLE DNS SPOOFING",
    re.I,
)
# sshpass 自身的失败文案没有统一前缀：1.10 实测报的是裸行
# `Failed to get a pseudo terminal: No such file or directory`（退出码 3），
# 另一些版本会加 `sshpass: ` 前缀。这里按已知形态收，不动 ssh 的判据。
_SSHPASS_LOCAL_ERROR = re.compile(
    rb"^(?:sshpass: |Failed to get a pseudo terminal|Failed to run command|"
    rb"Failed to write to pseudo-terminal|Cannot allocate)",
    re.MULTILINE,
)


class Engine(Protocol):
    name: str

    def build_argv(
        self,
        params: SshParams,
        *,
        ssh: str,
        compat: bool,
        compat_options: tuple[str, ...],
        debug: bool = False,
    ) -> list[str]: ...

    def classify(self, outcome: SshOutcome) -> FailureKind | None: ...


class OpenSSHEngine:
    name = "openssh"
    build_argv = staticmethod(build_argv)

    def classify(self, outcome: SshOutcome) -> FailureKind | None:
        if outcome.timed_out:
            return "timeout"
        if outcome.exit_code == 0:
            return None
        if outcome.exit_code == 255 and not outcome.stdout.data:
            # 主机密钥被拒也是 255，但 `_HANDSHAKE_FAILURE` 只覆盖算不出共同算法那一类；
            # 少了这一支，"Host key verification failed" 会落成 remote_failed，
            # 而 remote_failed 会被当作任务成功返回。
            if _HOST_KEY_FAILURE.search(outcome.stderr.data):
                return "handshake_failed"
            if _HANDSHAKE_FAILURE.search(outcome.stderr.data):
                return "handshake_failed"
            if _AUTH_FAILURE.search(outcome.stderr.data):
                return "auth_failed"
        return "remote_failed"


# plink 的本地错误几乎没有可用退出码（多为 1），只能按原文判。下列文本来自
# PuTTY 0.85 实测（`specs/R28-windows-plink.md`）。
_PLINK_AUTH_FAILURE = re.compile(
    rb"Access denied|Authentication failed|No supported authentication method", re.I
)
_PLINK_HOST_KEY = re.compile(
    rb"host key is not cached|Cannot confirm a host key in batch mode|"
    rb"REMOTE HOST IDENTIFICATION HAS CHANGED|host key for .* has changed",
    re.I,
)
#: 首连时 plink 把指纹打在 stderr（`ssh-ed25519 255 SHA256:...`）。
_PLINK_FINGERPRINT = re.compile(rb"SHA256:[A-Za-z0-9+/]{43}=?")


def _plink_text(outcome: SshOutcome) -> bytes:
    return outcome.stderr.data + b"\n" + outcome.stdout.data


def plink_fingerprint(outcome: SshOutcome) -> str | None:
    """从首连失败输出里取出主机指纹，供第二次尝试的 `-hostkey` 用。"""
    match = _PLINK_FINGERPRINT.search(_plink_text(outcome))
    return match.group(0).decode("ascii") if match else None


class PlinkEngine:
    """Windows 默认引擎：包内 PuTTY 的 `plink`。

    argv 固定带 `-batch`：没有它，plink 会在未知主机密钥或口令错时弹交互提示，
    edge 是后台进程，提示既看不到也无人应答。口令走 `-pwfile`（文件在调用结束后
    删除），私钥走 `puttygen` 转出的 PPK（`-i` 只吃 PPK）。
    """

    name = "plink"

    @staticmethod
    def build_argv(
        params: SshParams,
        *,
        plink: str,
        ppk: Path | None = None,
        password_file: Path | None = None,
        hostkey: str | None = None,
        compat: bool = False,
        compat_options: tuple[str, ...] = (),
        debug: bool = False,
    ) -> list[str]:
        if compat or compat_options:
            # plink 没有 `HostKeyAlgorithms=+ssh-rsa` 这类逐算法开关（它自己协商），
            # 传了就是无声丢参，所以直接拒绝而不是假装支持。
            raise ValueError("plink 不支持 OpenSSH 风格的握手降级选项")
        argv = [plink, "-batch", "-ssh", "-P", str(params.port), "-l", params.username]
        if params.private_key_path is not None:
            if ppk is None:
                raise ValueError("私钥认证需要先转换成 PPK")
            argv += ["-i", str(ppk)]
        if password_file is not None:
            argv += ["-pwfile", str(password_file)]
        if hostkey is not None:
            argv += ["-hostkey", hostkey]
        argv += [params.host, params.command]
        return argv

    def classify(self, outcome: SshOutcome) -> FailureKind | None:
        if outcome.timed_out:
            return "timeout"
        if outcome.exit_code == 0:
            return None
        text = _plink_text(outcome)
        if _PLINK_HOST_KEY.search(text):
            # 首连未确认主机密钥：调用方会带着指纹重试一次，重试后仍失败才算真失败。
            return "handshake_failed"
        if _PLINK_AUTH_FAILURE.search(text):
            return "auth_failed"
        # 连不上（拒连/超时/域名不存在）与远端命令非零退出都归 remote_failed，
        # 与 OpenSSH 通道的 255 归类保持一致。
        return "remote_failed"


# --------------------------------------------------------------------- 执行


@dataclass(frozen=True, slots=True)
class SshOutcome:
    """执行结果的纯数据视图，便于单测直接断言。"""

    exit_code: int
    stdout: StreamCapture
    stderr: StreamCapture
    duration_ms: int
    timed_out: bool


def _sshpass_failed(outcome: SshOutcome) -> bool:
    """sshpass 自己没跑起来（拿不到 pty、包装命令不存在…），ssh 根本没被执行。"""
    return outcome.exit_code != 0 and bool(_SSHPASS_LOCAL_ERROR.search(outcome.stderr.data))


def _sshpass_text(outcome: SshOutcome) -> bytes:
    """sshpass 通道下 ssh 的输出位置。

    sshpass 在没有 ``-T`` 时会给 ssh 一个伪终端，并且把 pty 主端读到的一切原样转到
    **自己的 stdout**——ssh 打的 `Permission denied` / `Host key verification failed`
    因此落在 stdout 而不是 stderr。判定必须两个流一起看，否则口令失败会被当成
    “远端命令正常结束”。
    """
    return outcome.stdout.data + b"\n" + outcome.stderr.data


def _host_key_rejected(outcome: SshOutcome) -> bool:
    return bool(_HOST_KEY_FAILURE.search(_sshpass_text(outcome)))


def _classify_sshpass(outcome: SshOutcome) -> FailureKind | None:
    """只用于 sshpass 通道：先按“包装层”语义收，再退回 ssh 自己的判定。"""
    if outcome.timed_out:
        return "timeout"
    if outcome.exit_code == 0:
        return None
    combined = _sshpass_text(outcome)
    # sshpass 通常透传 ssh 的退出码，只有自己出错时才用 1~6 的私有语义。5/6 必须配上
    # 文本才认，否则远端命令自己退出 5 会被误判成认证失败。
    if outcome.exit_code == 255:
        if _HOST_KEY_FAILURE.search(combined):
            return "handshake_failed"
        # 注意不能照搬 OpenSSHEngine：它要求 stdout 为空，而这条通道的 stdout 里是
        # pty 的整段输出，永远非空。
        if _HANDSHAKE_FAILURE.search(combined):
            return "handshake_failed"
        if _AUTH_FAILURE.search(combined):
            return "auth_failed"
        return "remote_failed"
    if outcome.exit_code == 5 and _AUTH_FAILURE.search(combined):
        return "auth_failed"
    if outcome.exit_code == 6 and _HOST_KEY_FAILURE.search(combined):
        return "handshake_failed"
    return OpenSSHEngine().classify(outcome)


async def _execute(
    argv: list[str],
    *,
    password: str | None,
    use_sshpass: bool,
    timeout: float,
    diag: ssh_diag.DiagSession | None = None,
) -> SshOutcome:
    """起子进程 → 读两个流 → 到点杀进程组 → 返回结果。

    argv 由调用方的引擎拼好（含 sshpass 包装或 plink 的 `-pwfile`）；这里只管
    起进程与收尾，口令只在 `use_sshpass` 时进环境变量。
    """
    started = time.monotonic()

    with _password_environment(password, use_sshpass=use_sshpass) as env:
        process = await spawn(argv, env=env)
        stdout_task = asyncio.create_task(
            capture(process.stdout, OUTPUT_LIMIT_BYTES), name="coglink-ssh-stdout"
        )
        stderr_limit = 1024 * 1024 if diag is not None else OUTPUT_LIMIT_BYTES
        stderr_task = asyncio.create_task(
            capture(process.stderr, stderr_limit), name="coglink-ssh-stderr"
        )

        timed_out = False
        try:
            await asyncio.wait_for(process.wait(), timeout=timeout)
        except TimeoutError:
            timed_out = True
            await kill_process_group(process)
            await process.wait()
        except asyncio.CancelledError:
            await kill_process_group(process)
            with contextlib.suppress(ProcessLookupError):
                await process.wait()
            stdout_task.cancel()
            stderr_task.cancel()
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
            raise

        stdout = await stdout_task
        stderr = await stderr_task
        if diag is not None:
            # `debugN:` 行拆出去另存。DEBUG3 也可能输出无前缀 verbose 行，
            # 因此诊断开启时可见 stderr 不保证与常规捕获逐字一致。
            # 落在 debug 侧、写盘前还会按命令原文再替换一次。
            visible, debug_text = ssh_diag.split_debug(stderr.data)
            if debug_text:
                diag.append(debug_text)
            # 诊断期放宽了捕获上限，但 `data.stderr` 仍然必须守 64 KiB 的契约：
            # 否则整条 result 超 `MAX_MESSAGE_BYTES`，center 回 E_PAYLOAD_TOO_LARGE，
            # 正在诊断的这一次调用反而丢掉。
            truncated = stderr.truncated or len(visible) > OUTPUT_LIMIT_BYTES
            stderr = StreamCapture(data=visible[:OUTPUT_LIMIT_BYTES], truncated=truncated)

    return SshOutcome(
        exit_code=process.returncode if process.returncode is not None else -1,
        stdout=stdout,
        stderr=stderr,
        duration_ms=max(int((time.monotonic() - started) * 1000), 0),
        timed_out=timed_out,
    )


# --------------------------------------------------------------------- handler


def _result_data(outcome: SshOutcome) -> dict[str, object]:
    return {
        "exit_code": outcome.exit_code,
        "stdout": decode(outcome.stdout.data),
        "stderr": decode(outcome.stderr.data),
        "stdout_truncated": outcome.stdout.truncated,
        "stderr_truncated": outcome.stderr.truncated,
        "duration_ms": outcome.duration_ms,
        "timed_out": outcome.timed_out,
    }


def _auth_kind(params: SshParams) -> str:
    if params.password is not None:
        return "password"
    if params.private_key_path is not None:
        return "key"
    return "agent"


def _log_params(params: SshParams) -> None:
    """只记长度与哈希；命令明文绝不进日志（`05` §二 末条）。"""
    logger.info(
        "ssh_exec 开始",
        host=params.host,
        port=params.port,
        username=params.username,
        command_length=len(params.command),
        command_sha256=hashlib.sha256(params.command.encode("utf-8")).hexdigest(),
        timeout_ms=params.timeout_ms,
        auth=_auth_kind(params),
        known_hosts=params.known_hosts is not None,
    )


async def ssh_exec_action(task: TaskMessage, sink: ProgressSink) -> ResultMessage:
    """`ssh_exec` 的 handler。参数错、起不来、超时都折成结果帧，不向 runner 抛异常。"""
    try:
        params = parse_params(task.params)
    except ParamError as exc:
        logger.info("ssh_exec 参数非法", task_id=task.task_id, detail=str(exc))
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.FAILED,
            error=invalid_params_error(task.request_id, str(exc)),
        )

    _log_params(params)
    await sink.report("connecting", f"{params.username}@{params.host}:{params.port}")

    raw_cache_root = task.params.get("_ssh_cache_root")
    cache_root = Path(raw_cache_root) if isinstance(raw_cache_root, str) else None
    tracing = ssh_diag.enabled()
    details: dict[str, object] = {
        "engine": "openssh",
        "source": None,
        "version": None,
        "path": None,
        "candidates": [],
        "cache_dir": str(cache_root) if cache_root is not None else None,
        "fix_command": ssh_resolve.fix_command(),
        "handshake_relaxed": False,
        "attempts": [],
        "debug": tracing,
    }
    diag = (
        ssh_diag.session_for(cache_root, task.task_id, secret=params.command) if tracing else None
    )
    if tracing:
        details["diag"] = {
            "runtime": ssh_diag.runtime_snapshot(),
            "environment": ssh_diag.environment_snapshot(),
            "log": str(diag.log_path) if diag is not None and diag.log_path is not None else None,
        }

    try:
        if putty_resolve.engine_choice() == "plink":
            tool, plink_failure = await asyncio.to_thread(putty_resolve.plink_state)
            if tool is None:
                # 包内 plink 缺失/跑不起来：按用户口径回退系统级 OpenSSH，并在结果里
                # 留下 engine_fallback，避免"看起来一切正常"的静默降级。
                details["engine_fallback"] = plink_failure
                logger.warning("ssh_exec 回退系统 OpenSSH", reason=plink_failure)
            else:
                details.update(
                    engine="plink",
                    path=str(tool.path),
                    source=tool.source,
                    version=tool.version,
                )
                return await _plink_flow(task, params, details, cache_root=cache_root, diag=diag)
        return await _openssh_flow(task, params, details, cache_root=cache_root, diag=diag)
    finally:
        if diag is not None:
            _finish_diag(details, cache_root, diag)


async def _openssh_flow(
    task: TaskMessage,
    params: SshParams,
    details: dict[str, object],
    *,
    cache_root: Path | None,
    diag: ssh_diag.DiagSession | None,
) -> ResultMessage:
    """系统 OpenSSH（Linux 恒走这里；Windows 上作为 plink 不可用时的回退）。"""
    if cache_root is not None and params.known_hosts is None:
        cache_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        params = replace(params, known_hosts=f'"{cache_root / "known_hosts"}"')
    options = ssh_resolve.candidates()
    details["candidates"] = [str(candidate.path) for candidate in options]
    # Probe off the WS loop: a missing or unresponsive client must not stall heartbeats.
    usable = ssh_resolve.usable(options)
    selected = await asyncio.to_thread(next, usable, None)
    plink_failure = details.get("engine_fallback")
    if selected is None:
        if isinstance(plink_failure, str):
            return _resolution_failure(
                task, details, plink_failure, "未找到可用的 plink 或 OpenSSH"
            )
        reason = "unusable" if options else "missing"
        return _resolution_failure(task, details, reason, "未找到可用的 OpenSSH 客户端")

    sshpass = None
    if params.password is not None and not IS_WINDOWS:
        # POSIX 侧只有 sshpass 一条口令通道（askpass 已整体下线）。
        sshpass = ssh_resolve.sshpass_binary()
        if sshpass is None:
            _record_candidate(details, selected[0])
            has_binary = ssh_resolve.sshpass_found() is not None
            message = (
                "已找到 sshpass，但容器缺少 /dev/ptmx；请挂载 devpts 或使用无密码认证"
                if has_binary
                else "未找到 sshpass；请安装 sshpass 或设置 COGLINK_SSHPASS_BIN"
            )
            return _resolution_failure(task, details, "sshpass_missing", message)
        details["password_channel"] = {"kind": "sshpass", "path": str(sshpass)}
    elif params.password is not None:
        # Windows 回退通道没有 askpass 也没有 pwfile：明确报出来，而不是让调用方
        # 以为口令已经送进去了。
        _record_candidate(details, selected[0])
        return _resolution_failure(
            task,
            details,
            plink_failure if isinstance(plink_failure, str) else "plink_missing",
            "Windows 上口令认证依赖包内 plink；当前没有可用的 plink",
        )

    attempts: list[dict[str, object]] = details["attempts"]  # type: ignore[assignment]
    deadline = time.monotonic() + params.timeout_ms / 1000
    compat_enabled = os.environ.get("COGLINK_SSH_KEX_COMPAT") != "off"
    compat_options: tuple[str, ...] = ()
    switched = False
    outcome: SshOutcome | None = None
    failure: FailureKind | None = None
    while True:
        candidate, version = selected
        _record_candidate(details, candidate)
        logger.info(
            "ssh_exec 使用 OpenSSH",
            path=str(candidate.path),
            source=candidate.source,
            version=candidate.version,
        )
        attempt: dict[str, object] = {
            "engine": "openssh",
            "path": str(candidate.path),
            "source": candidate.source,
            "version": candidate.version,
            "compat": bool(compat_options),
        }
        attempts.append(attempt)
        argv = build_argv(
            params,
            ssh=str(candidate.path),
            compat=bool(compat_options),
            compat_options=compat_options,
            debug=diag is not None,
        )
        if sshpass is not None:
            # sshpass 只是 ssh 外面的一层包装：它给 ssh 一个伪终端，把口令敲进去。
            # 口令因此不进 argv（`-e` 读环境）。
            argv = [str(sshpass), "-e", *argv]
        try:
            outcome = await _execute(
                argv,
                password=params.password,
                use_sshpass=sshpass is not None,
                timeout=max(0, deadline - time.monotonic()),
                diag=diag,
            )
        except OSError as exc:
            reason = "missing" if isinstance(exc, FileNotFoundError) else "not_executable"
            attempt["reason"] = reason
            logger.warning(
                "ssh_exec 无法启动", path=str(candidate.path), error_type=type(exc).__name__
            )
            return _resolution_failure(task, details, reason, "ssh 无法启动")

        failure = _classify_sshpass(outcome) if sshpass is not None else OpenSSHEngine().classify(
            outcome
        )
        attempt["exit_code"] = outcome.exit_code
        if sshpass is not None and _sshpass_failed(outcome):
            # ssh 一次都没跑起来：这是本地故障，不能算成"远端命令失败"，更不能
            # 为兼容旧设备而放宽握手算法（那会把本地问题误判为算法问题）。
            attempt["reason"] = "sshpass_failed"
            return _resolution_failure(
                task, details, "sshpass_failed", "sshpass 未能把口令送进 ssh"
            )
        if failure is not None:
            attempt["failure_kind"] = failure
        if _host_key_rejected(outcome):
            # 主机密钥被拒不是算法协商问题：放宽算法和换候选都只会白烧两次连接，
            # 最后还可能以 timeout 掩盖真实原因。
            details["host_key_rejected"] = True
        if (
            failure != "handshake_failed"
            or details.get("host_key_rejected")
            or not compat_enabled
            or switched
        ):
            break
        if (
            len(attempts) == 1
            and time.monotonic() < deadline
            and (compat_options := ssh_resolve.compat_profile(version))
        ):
            details["handshake_relaxed"] = True
            logger.info("ssh_exec 放宽握手算法", path=str(candidate.path), options=compat_options)
            continue
        if time.monotonic() >= deadline:
            break
        fallback = await asyncio.to_thread(next, usable, None)
        if fallback is None or time.monotonic() >= deadline:
            break
        selected = fallback
        switched = True
        compat_options = ()

    assert outcome is not None  # 循环至少跑一次；断言只是为了 mypy 收窄类型
    return _execution_result(task, params, outcome, failure, details)


async def _plink_flow(
    task: TaskMessage,
    params: SshParams,
    details: dict[str, object],
    *,
    cache_root: Path | None,
    diag: ssh_diag.DiagSession | None,
) -> ResultMessage:
    """Windows 默认通道：包内 plink。

    顺序是刻意的：先把依赖（PPK / 口令文件 / 指纹）都准备好，再做一次 TCP 预探测，
    最后才落子进程。plink 没有 `ConnectTimeout`，黑holed 主机上它会一直挂着直到任务
    超时；预探测把"连不上"在几秒内判掉，错误文案与 plink 自己的 `Unable to open
    connection` 对齐。
    """
    engine = PlinkEngine()
    plink_path = str(details["path"])
    deadline = time.monotonic() + params.timeout_ms / 1000
    attempts: list[dict[str, object]] = details["attempts"]  # type: ignore[assignment]

    ppk: Path | None = None
    if params.private_key_path is not None and params.password is None:
        key = Path(params.private_key_path).expanduser()
        tool = await asyncio.to_thread(putty_resolve.puttygen)
        if tool is None:
            return _resolution_failure(
                task, details, "puttygen_missing", "未找到 puttygen.exe，无法把私钥转换成 PPK"
            )
        try:
            ppk, converted = await asyncio.to_thread(
                putty_resolve.convert_to_ppk,
                key,
                tool=tool,
                cache_dir=_ppk_dir(cache_root),
            )
        except putty_resolve.PuttyError as exc:
            return _resolution_failure(task, details, exc.reason, str(exc))
        details["ppk"] = {"path": str(ppk), "converted": converted}

    password_file: Path | None = None
    if params.password is not None:
        password_file = _write_password_file(_run_dir(cache_root), params.password)
        details["password_channel"] = {"kind": "pwfile", "path": str(password_file)}

    hostkey: str | None = None
    if params.known_hosts is not None:
        known_hosts = Path(params.known_hosts).expanduser()
        hostkey = putty_resolve.host_key_fingerprint(known_hosts, params.host, params.port)
        details["known_hosts"] = "pinned" if hostkey is not None else "host_not_found"

    try:
        if putty_resolve.connect_probe_enabled():
            reached, reason_text = await _probe_tcp(
                params.host, params.port, timeout=min(8.0, max(1.0, deadline - time.monotonic()))
            )
            if not reached:
                details["reason"] = "connect_probe_failed"
                details["probe"] = reason_text
                probe_outcome = SshOutcome(
                    exit_code=255,
                    stdout=StreamCapture(data=b"", truncated=False),
                    stderr=StreamCapture(
                        data=f"Unable to open connection: {reason_text}".encode(), truncated=False
                    ),
                    duration_ms=0,
                    timed_out=False,
                )
                return _execution_result(task, params, probe_outcome, "remote_failed", details)

        outcome: SshOutcome | None = None
        failure: FailureKind | None = None
        for attempt_no in (1, 2):
            argv = engine.build_argv(
                params,
                plink=plink_path,
                ppk=ppk,
                password_file=password_file,
                hostkey=hostkey,
                debug=diag is not None,
            )
            attempts.append(
                {
                    "engine": "plink",
                    "path": plink_path,
                    "version": details.get("version"),
                    "hostkey": hostkey is not None,
                }
            )
            try:
                outcome = await _execute(
                    argv,
                    password=None,
                    use_sshpass=False,
                    timeout=max(0, deadline - time.monotonic()),
                    diag=diag,
                )
            except OSError as exc:
                reason = "plink_unusable"
                try:
                    Path(plink_path).stat()
                except (FileNotFoundError, NotADirectoryError):
                    reason = "plink_missing"
                except OSError:
                    pass
                attempts[-1]["reason"] = reason
                logger.warning(
                    "ssh_exec 无法启动 plink",
                    path=plink_path,
                    error_type=type(exc).__name__,
                )
                return _resolution_failure(task, details, reason, "plink 无法启动")
            attempts[-1]["exit_code"] = outcome.exit_code
            failure = engine.classify(outcome)
            if failure is not None:
                attempts[-1]["failure_kind"] = failure
            learned = plink_fingerprint(outcome)
            if (
                attempt_no == 1
                and failure == "handshake_failed"
                and hostkey is None
                and learned is not None
                and time.monotonic() < deadline
            ):
                # 首连两段式：第一次只用来取指纹，第二次带着 `-hostkey` 真正执行。
                # 第一次不会执行命令（主机密钥校验在认证之前），所以重试是安全的。
                hostkey = learned
                details["hostkey_retry"] = True
                logger.info("ssh_exec 学习主机指纹后重试", fingerprint=learned)
                continue
            break

        assert outcome is not None
        return _execution_result(task, params, outcome, failure, details)
    finally:
        if password_file is not None:
            with contextlib.suppress(OSError):
                password_file.unlink()


def _finish_diag(
    details: dict[str, object], cache_root: Path | None, diag: ssh_diag.DiagSession
) -> None:
    """尾部几 KB 进 details，完整日志已在 `diag/` 下。内容是自己写的、已脱敏。"""
    tail = diag.tail()
    if tail:
        details["ssh_log"] = tail
    ssh_diag.prune(cache_root)


def _run_dir(cache_root: Path | None) -> Path:
    base = cache_root if cache_root is not None else Path(tempfile.gettempdir())
    directory = base / "run"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _ppk_dir(cache_root: Path | None) -> Path:
    base = cache_root if cache_root is not None else Path(tempfile.gettempdir())
    directory = base / "putty" / "ppk"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _write_password_file(directory: Path, password: str) -> Path:
    """把口令写进只有本用户可读的临时文件，供 `plink -pwfile` 读取。

    Windows 上 chmod 只影响只读位，ACL 由用户目录继承；文件写在 state 目录下而不是
    `%TEMP%`，就是为了少暴露给同机其它账户。调用方必须在 `finally` 里删除。
    """
    fd, name = tempfile.mkstemp(prefix="coglink-pw-", suffix=".txt", dir=directory)
    target = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(password)
        with contextlib.suppress(OSError):
            os.chmod(target, 0o600)
    except OSError:
        with contextlib.suppress(OSError):
            target.unlink()
        raise
    return target


async def _probe_tcp(host: str, port: int, *, timeout: float) -> tuple[bool, str]:
    """plink 没有 ConnectTimeout，先用一次 TCP 连接把"连不上"判掉。"""
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
    except TimeoutError:
        return False, f"connect timed out after {timeout:.0f}s"
    except OSError as exc:
        return False, exc.strerror or type(exc).__name__
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()
    return True, ""


def _record_candidate(details: dict[str, object], candidate: ssh_resolve.Candidate) -> None:
    details.update(source=candidate.source, path=str(candidate.path), version=candidate.version)


def _resolution_failure(
    task: TaskMessage, details: dict[str, object], reason: str, message: str
) -> ResultMessage:
    paths = details["candidates"]
    hint = f"候选路径：{paths}。请运行 {details['fix_command']}。"
    if reason == "plink_unusable":
        hint = (
            "请检查 putty\\plink.exe 的执行权限（ACL/EDR），"
            "或用 COGLINK_PLINK_BIN 指向可执行的 plink.exe。"
            "也可设 COGLINK_SSH_ENGINE=openssh 改用 PATH 里的系统 OpenSSH。"
        )
    elif reason == "plink_missing":
        hint = (
            "Windows 默认走包内 putty\\plink.exe：请确认 edge 包内 putty 目录完整，"
            "或用 COGLINK_PLINK_BIN 指向 plink.exe；也可设 COGLINK_SSH_ENGINE=openssh "
            "强制回退系统 OpenSSH（不随包，需 PATH 里有 ssh.exe）。"
        )
    elif reason == "puttygen_missing":
        hint = (
            "plink 只认 PPK，转换需要 puttygen：请确认包内有 putty\\puttygen.exe，"
            "或用 COGLINK_PUTTYGEN_BIN 指定。"
        )
    elif reason == "ppk_failed":
        hint = (
            "请确认私钥是未加密的 OpenSSH 私钥；带口令的私钥需要先用 puttygen 转成 PPK，"
            "或改用密码认证。"
        )
    elif reason == "sshpass_missing":
        if "缺少 /dev/ptmx" in message:
            hint = "容器请使用 --device /dev/ptmx 或挂载 devpts，也可改用无密码认证。"
        else:
            hint = "请安装 sshpass，或设置 COGLINK_SSHPASS_BIN 指向可执行文件。"
    elif reason == "sshpass_failed":
        # 这条是本地包装层的故障，换 ssh 路径没有任何用。
        hint = (
            "检查 /dev/ptmx 是否可用、sshpass 版本是否支持 -e，"
            "或改用密钥认证；该故障与 ssh 候选路径无关。"
        )
    plink_reasons = {"plink_missing", "plink_unusable", "puttygen_missing", "ppk_failed"}
    if IS_WINDOWS and reason not in plink_reasons:
        hint += " 也可设 COGLINK_SSH_ENGINE=openssh 改用系统 OpenSSH。"
    return ResultMessage(
        request_id=task.request_id,
        task_id=task.task_id,
        outcome=TaskOutcome.FAILED,
        error=task_failed_error(
            task.request_id, message, details={**details, "reason": reason}, hint=hint
        ),
    )


def _execution_result(
    task: TaskMessage,
    params: SshParams,
    outcome: SshOutcome,
    failure: FailureKind | None,
    details: dict[str, object],
) -> ResultMessage:
    data = _result_data(outcome)
    if failure is not None:
        details["failure_kind"] = failure
    data["details"] = details
    logger.info(
        "ssh_exec 结束",
        task_id=task.task_id,
        exit_code=outcome.exit_code,
        duration_ms=outcome.duration_ms,
        stdout_bytes=len(outcome.stdout.data),
        stderr_bytes=len(outcome.stderr.data),
        timed_out=outcome.timed_out,
    )
    error = None
    if failure == "timeout":
        details.update(timed_out=True, timeout_ms=params.timeout_ms)
        error = task_failed_error(task.request_id, "ssh 执行超时，已终止进程组", details=details)
    elif failure == "handshake_failed":
        hint = (
            "plink 通道会把首连指纹写进 details.hostkey_retry；仍失败时请检查主机密钥是否变更，"
            "或用 known_hosts 预钉指纹。OpenSSH 通道可用 COGLINK_SSH_KEX_COMPAT 放宽握手算法。"
            if details.get("engine") == "plink"
            else "可用 COGLINK_SSH_BIN 指向兼容的系统 OpenSSH，并检查 COGLINK_SSH_KEX_COMPAT。"
        )
        error = task_failed_error(
            task.request_id, "ssh 握手协商失败", details=details, hint=hint
        )
    elif failure == "auth_failed":
        error = task_failed_error(task.request_id, "ssh 认证失败", details=details)
    return ResultMessage(
        request_id=task.request_id,
        task_id=task.task_id,
        outcome=TaskOutcome.FAILED if error is not None else TaskOutcome.SUCCEEDED,
        data=data,
        error=error,
    )


__all__ = [
    "DEFAULT_PORT",
    "DEFAULT_TIMEOUT_MS",
    "MAX_TIMEOUT_MS",
    "OUTPUT_LIMIT_BYTES",
    "SSH_EXEC",
    "ParamError",
    "PlinkEngine",
    "SshParams",
    "build_argv",
    "parse_params",
    "ssh_exec_action",
]
