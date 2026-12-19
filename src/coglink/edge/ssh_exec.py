"""Run the ssh_exec action through a resolved local OpenSSH client."""

from __future__ import annotations

import asyncio
import contextlib
import filecmp
import hashlib
import os
import re
import shutil
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, Protocol

from coglink.common.log import get_logger
from coglink.edge import ssh_diag, ssh_fetch, ssh_resolve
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

#: 传给 askpass 脚本的环境变量名。密码只在环境里，不在 argv 里。
PASSWORD_ENV: Final = "COGLINK_SSH_PASSWORD"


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
    legacy: bool = False,
    legacy_options: tuple[str, ...] = (),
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
    if legacy:
        for option in legacy_options:
            argv += ["-o", option]
    argv += ["-p", str(params.port), f"{params.username}@{params.host}", params.command]
    return argv


def _stage_askpass(askpass: Path) -> Path:
    """把 askpass helper 复制到一个纯 ASCII、名字不可预测的临时目录，返回实际使用的路径。

    只有一条候选：``%TEMP%`` 下由 ``mkdtemp`` 新建的子目录。**不往 ``%ProgramData%``
    退**，也**不用固定目录名**：这两者都允许普通用户预先占住同名目录并持有它，服务账号
    下的 edge 会去执行里面的文件，等于送出一条提权路径；``mkdtemp`` 生成的名字不可预测、
    目录归本进程所有，同样的攻击需要先猜中路径。``%TEMP%`` 本身含非 ASCII（中文用户名）
    时抛 `OSError`，由调用方回退原路径并报 ``staged=false``。

    残余风险：服务账号下 ``%TEMP%``（如 ``C:\\Windows\\Temp``）的 ACL 仍较宽松，具备
    本地写权限的攻击者理论上可删除并替换本目录。彻底消除需要安装期创建受限 ACL 目录，
    不在本轮范围。
    """
    base = Path(tempfile.gettempdir())
    if ssh_diag.has_non_ascii(base):
        raise OSError("temp directory contains non-ASCII characters")
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    return _copy_helper(askpass, _staging_directory(base))


#: 每个临时目录只建一次，避免每次调用都留一个新目录。
_STAGING_DIRS: dict[str, Path] = {}


def _staging_directory(base: Path) -> Path:
    cached = _STAGING_DIRS.get(str(base))
    if cached is not None and cached.is_dir():
        return cached
    created = Path(tempfile.mkdtemp(prefix="coglink-askpass-", dir=base))
    _STAGING_DIRS[str(base)] = created
    return created


def _copy_helper(askpass: Path, directory: Path) -> Path:
    """复制到 `directory` 下的固定文件名；写临时名再 `replace`，避免并发读到半个文件。"""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / "coglink-askpass.exe"
    # 目标可能正被上一次 ssh 拉起的 askpass 占着：Windows 不允许替换运行中的镜像，
    # `os.replace` 会失败，而失败后被上层静默回退到非 ASCII 路径——正好把本函数的
    # 目的作废。内容一致就直接复用。
    if target.is_file() and filecmp.cmp(target, askpass, shallow=False):
        return target
    fd, name = tempfile.mkstemp(dir=directory)
    try:
        os.close(fd)
        shutil.copyfile(askpass, name)
        os.replace(name, target)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)
    return target


def _askpass_check_enabled() -> bool:
    setting = os.environ.get("COGLINK_SSH_ASKPASS_CHECK", "")
    return setting.strip().lower() not in {"off", "0", "false"}


@contextlib.contextmanager
def _password_environment(
    password: str | None, *, askpass: Path | None = None, use_sshpass: bool = False
) -> Iterator[dict[str, str]]:
    """Pass the password in the child environment and remove any POSIX helper on exit.

    ``use_sshpass`` 时口令走 ``SSHPASS``（sshpass 用 ``-e`` 读），并清掉 askpass
    相关的两个变量：sshpass 会给 ssh 一个伪终端，若 askpass 还在，两套机制会抢
    同一个提示。
    """
    env = dict(os.environ)
    if password is None:
        yield env
        return

    if use_sshpass:
        env["SSHPASS"] = password
        env.pop("SSH_ASKPASS", None)
        env.pop("SSH_ASKPASS_REQUIRE", None)
        yield env
        return

    env.update(
        SSH_ASKPASS_REQUIRE="force",
        DISPLAY=env.get("DISPLAY") or ":0",
    )
    # 变量名必须与 tools/askpass/askpass.c 里读的那个完全一致，所以只认常量。
    env[PASSWORD_ENV] = password
    if askpass is None:
        raise RuntimeError("password channel is not configured")

    env["SSH_ASKPASS"] = str(askpass)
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
        legacy: bool,
        legacy_options: tuple[str, ...],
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
    params: SshParams,
    ssh: Path,
    engine: Engine,
    legacy_options: tuple[str, ...],
    *,
    askpass: Path | None,
    timeout: float,
    diag: ssh_diag.DiagSession | None = None,
    sshpass: Path | None = None,
) -> SshOutcome:
    """起 ssh → 读两个流 → 到点杀进程组 → 返回结果。"""
    argv = engine.build_argv(
        params,
        ssh=str(ssh),
        legacy=bool(legacy_options),
        legacy_options=legacy_options,
        debug=diag is not None,
    )
    if sshpass is not None:
        # sshpass 只是 ssh 外面的一层包装：它给 ssh 一个伪终端，把口令敲进去。
        # 口令因此不进 argv（`-e` 读环境）。
        argv = [str(sshpass), "-e", *argv]
    started = time.monotonic()

    with _password_environment(
        params.password, askpass=askpass, use_sshpass=sshpass is not None
    ) as env:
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
    options = ssh_resolve.candidates(cache_root=cache_root)
    engine: Engine = OpenSSHEngine()
    attempts: list[dict[str, object]] = []
    tracing = ssh_diag.enabled()
    diag = (
        ssh_diag.session_for(cache_root, task.task_id, secret=params.command) if tracing else None
    )
    details: dict[str, object] = {
        "engine": engine.name,
        "source": None,
        "version": None,
        "path": None,
        "candidates": [str(candidate.path) for candidate in options],
        "cache_dir": str(cache_root / ssh_fetch.CACHE_NAME) if cache_root is not None else None,
        "fix_command": ssh_resolve.fix_command(),
        "legacy_fallback": False,
        "attempts": attempts,
        "debug": tracing,
    }
    if tracing:
        details["diag"] = {
            "runtime": ssh_diag.runtime_snapshot(),
            "environment": ssh_diag.environment_snapshot(),
            "log": str(diag.log_path) if diag is not None and diag.log_path is not None else None,
        }
    # Probe off the WS loop: a missing or unresponsive client must not stall heartbeats.
    usable = ssh_resolve.usable(options)
    selected = await asyncio.to_thread(next, usable, None)
    if selected is None:
        reason = "unusable" if options else "missing"
        return _resolution_failure(task, details, reason, "未找到可用的 OpenSSH 客户端")

    askpass = None
    if params.password is not None and IS_WINDOWS:
        with contextlib.suppress(OSError):
            askpass = ssh_resolve.askpass_for(ssh_resolve.exe_dir(), cache_root)
        if askpass is None:
            _record_candidate(details, selected[0])
            return _resolution_failure(task, details, "missing", "未找到 coglink-askpass.exe")

    sshpass = None
    if params.password is not None and not IS_WINDOWS:
        # POSIX 侧只有 sshpass 一条口令通道（askpass 已随 plink 方案下线）。
        sshpass = ssh_resolve.sshpass_binary()
        if sshpass is None:
            _record_candidate(details, selected[0])
            has_binary = ssh_resolve.sshpass_found() is not None
            message = (
                "已找到 sshpass，但容器缺少 /dev/ptmx；请挂载 devpts 或使用无密码认证"
                if has_binary
                else "未找到 sshpass；请安装 sshpass 或设置 COGLINK_SSHPASS_BIN"
            )
            return _resolution_failure(
                task,
                details,
                "sshpass_missing",
                message,
            )
        details["password_channel"] = {"kind": "sshpass", "path": str(sshpass)}

    used = None
    if askpass is not None and params.password is not None:
        used = askpass
        non_ascii = ssh_diag.has_non_ascii(askpass)
        if non_ascii:
            with contextlib.suppress(OSError):
                used = _stage_askpass(askpass)
        staged = used != askpass
        details["askpass"] = {
            "path": str(askpass),
            "non_ascii": non_ascii,
            "used": str(used),
            "staged": staged,
        }
        check = await ssh_diag.check_askpass(used, params.password)
        details["askpass_selfcheck"] = check.as_details()
        logger.info(
            "ssh_exec askpass 自检",
            path=str(used),
            non_ascii=non_ascii,
            status=check.status,
            exit_code=check.exit_code,
        )
        if not check.ok and _askpass_check_enabled():
            _record_candidate(details, selected[0])
            return _resolution_failure(
                task,
                details,
                "askpass_unusable",
                "askpass 自检失败：口令无法送进 ssh，已跳过本次尝试",
            )
        details["password_channel"] = {
            "askpass": str(used),
            "staged": staged,
            "selfcheck": check.status,
        }

    # `usable` 已经被 next() 消费掉首个元素，这里接着迭代即"尚未试过的候选"。
    compatible = usable

    deadline = time.monotonic() + params.timeout_ms / 1000
    legacy_enabled = os.environ.get("COGLINK_SSH_LEGACY") != "off"
    legacy_options: tuple[str, ...] = ()
    switched = False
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
            "path": str(candidate.path),
            "source": candidate.source,
            "version": candidate.version,
            "legacy": bool(legacy_options),
        }
        attempts.append(attempt)
        try:
            outcome = await _execute(
                params,
                candidate.path,
                engine,
                legacy_options,
                askpass=used,
                timeout=max(0, deadline - time.monotonic()),
                diag=diag,
                sshpass=sshpass,
            )
        except OSError as exc:
            reason = "missing" if isinstance(exc, FileNotFoundError) else "not_executable"
            attempt["reason"] = reason
            logger.warning(
                "ssh_exec 无法启动", path=str(candidate.path), error_type=type(exc).__name__
            )
            return _resolution_failure(task, details, reason, "ssh 无法启动")

        failure = _classify_sshpass(outcome) if sshpass is not None else engine.classify(outcome)
        attempt["exit_code"] = outcome.exit_code
        if sshpass is not None and _sshpass_failed(outcome):
            # ssh 一次都没跑起来：这是本地故障，不能算成"远端命令失败"，更不能
            # 触发 legacy 放宽（那会把本地问题引导成算法误判）。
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
            or not legacy_enabled
            or switched
        ):
            break
        if (
            len(attempts) == 1
            and time.monotonic() < deadline
            and (legacy_options := ssh_resolve.legacy_profile(version))
        ):
            details["legacy_fallback"] = True
            logger.info("ssh_exec 放宽握手算法", path=str(candidate.path), options=legacy_options)
            continue
        if time.monotonic() >= deadline:
            break
        fallback = await asyncio.to_thread(next, compatible, None)
        if fallback is None or time.monotonic() >= deadline:
            break
        selected = fallback
        switched = True
        legacy_options = ()

    if diag is not None:
        # 尾部几 KB 进 details，完整日志已在 `diag/` 下。内容是自己写的、已脱敏。
        tail = diag.tail()
        if tail:
            details["ssh_log"] = tail
        ssh_diag.prune(cache_root)
    return _execution_result(task, params, outcome, failure, details)


def _record_candidate(details: dict[str, object], candidate: ssh_resolve.Candidate) -> None:
    details.update(source=candidate.source, path=str(candidate.path), version=candidate.version)


def _resolution_failure(
    task: TaskMessage, details: dict[str, object], reason: str, message: str
) -> ResultMessage:
    paths = details["candidates"]
    hint = f"候选路径：{paths}。请运行 {details['fix_command']}。"
    if reason == "sshpass_missing":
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
    if IS_WINDOWS:
        hint += "旧版没有该命令时，可按 R25 固定哈希流程预置 OpenSSH 缓存。"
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
        error = task_failed_error(
            task.request_id,
            "ssh 握手协商失败",
            details=details,
            hint="可用 COGLINK_SSH_BIN 指向兼容的系统 OpenSSH，并检查 COGLINK_SSH_LEGACY。",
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
    "SshParams",
    "build_argv",
    "parse_params",
    "ssh_exec_action",
]
