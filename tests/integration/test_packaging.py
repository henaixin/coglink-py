"""P5-PKG-07/10：`install.sh` 的真跑验收（`12` §4.4 / §4.5）。

用组装好的包目录 + 假 onefile 二进制跑安装器，不依赖 PyInstaller，也不联网：

- `--check` 只读（不改一个字节），输出检查项；
- 非 root 默认落到 `~/.local/lib/coglink-<pkg>`；
- 重复安装文件数与配置条目不变；
- 篡改文件后 `--verify` 非零退出并点名该文件。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
import zipfile
from contextlib import suppress
from pathlib import Path
from types import ModuleType

import pytest
import yaml

from coglink.common.config import EdgeConfig

ROOT = Path(__file__).resolve().parents[2]


def _release_version() -> str:
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[2]
    return str(yaml.safe_load((root / "release-v1.yaml").read_text(encoding="utf-8"))["version"])


_RELEASE_VERSION = _release_version()

FAKE_BINARY = (
    f'#!/bin/sh\nif [ "$1" = "--version" ]; then echo {_RELEASE_VERSION}; exit 0; fi\nexit 0\n'
)


def _load_build_module() -> ModuleType:
    path = ROOT / "tools" / "build.py"
    spec = importlib.util.spec_from_file_location("coglink_tools_build_it", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def build_module() -> ModuleType:
    return _load_build_module()


@pytest.fixture()
def package_factory(build_module: ModuleType, tmp_path: Path):
    def make(target: str) -> Path:
        binary = tmp_path / f"fake-{target}"
        binary.write_text(FAKE_BINARY, encoding="utf-8")
        binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
        return build_module.assemble_package(target, binary, dist=tmp_path / "dist")

    return make


def run_installer(
    package: Path, *args: str, home: Path | None = None
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(home or (package.parent / "home")),
            "XDG_CONFIG_HOME": "",
            "XDG_STATE_HOME": "",
            # 停网语义：任何出站都指向黑洞端口（安装器本就不该发起请求）。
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
        timeout=120,
    )


def receipt_of(stdout: str) -> dict[str, object]:
    """回执是输出末尾唯一的 JSON 对象（`12` §4.7）。"""
    marker = stdout.rfind("\n{")
    text = stdout[marker + 1 :] if marker >= 0 else stdout[stdout.find("{") :]
    assert text.startswith("{"), stdout
    return json.loads(text)


def snapshot(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.md5(path.read_bytes()).hexdigest()
        for path in root.rglob("*")
        if path.is_file()
    }


def config_entries(path: Path) -> int:
    return sum(
        1
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )


def test_pkg_001_install_without_network(
    build_module: ModuleType, package_factory, tmp_path: Path
) -> None:
    package = package_factory("edge")
    install_sh = (package / "install.sh").read_text(encoding="utf-8")
    assert not re.search(r"\b(curl|wget)\b", install_sh)
    assert "pip install" not in install_sh
    assert "uv install" not in install_sh
    assert "Restart=on-failure" in install_sh
    assert "RestartPreventExitStatus=3" in install_sh
    assert "COGLINK__AGENT__STATE''_DIR=%s" in install_sh

    prefix = tmp_path / "edge install's directory"
    result = run_installer(package, "--no-service", "--prefix", str(prefix))
    assert result.returncode == 0, result.stderr
    receipt = receipt_of(result.stdout)
    assert receipt["result"] == "installed"
    assert receipt["prefix"] == str(prefix)
    assert receipt["mcp"] == "not_installed"
    assert receipt["service"]["installed"] is False
    assert "首次安装请先显式登记" in receipt["next_step"]
    status, enroll, start = receipt["next_steps"]
    state = prefix / "bin" / "state"
    binary = prefix / "bin" / "coglink-edge"
    binary.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
    steps = (
        (status, ["status", "--state-dir", str(state), "--json"]),
        (enroll, ["enroll", "--state-dir", str(state), "--token", "test-enrollment-value"]),
        (start, ["run", "--state-dir", str(state)]),
    )
    for step, expected_args in steps:
        command = step.split("：", 1)[1]
        completed = subprocess.run(
            ["sh", "-c", command],
            cwd=tmp_path,
            env={**os.environ, "ENROLL_TOKEN": "test-enrollment-value"},
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        assert completed.stdout.splitlines() == expected_args
    assert state.is_dir()
    assert not (tmp_path / "install_id").exists()
    command = enroll.split("：", 1)[1]
    missing_token = subprocess.run(
        ["sh", "-c", command],
        cwd=tmp_path,
        env={**os.environ, "ENROLL_TOKEN": ""},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert missing_token.returncode != 0 and not missing_token.stdout
    assert "请先设置管理员发放的登记令牌" in missing_token.stderr
    assert "sudo systemctl restart $UNIT_NAME" in install_sh
    for relative in (
        "bin/coglink-edge",
        "install.json",
        "manifest.json",
        "checksums.txt",
        "install.sh",
    ):
        assert (prefix / relative).is_file(), relative
    # R14：edge 配置内嵌在二进制里，包与安装结果都不再带 `config/edge.yaml`。
    assert not (prefix / "config" / "edge.yaml").exists()


@pytest.mark.parametrize("external_config", [False, True])
def test_system_edge_receipt_uses_sudo(tmp_path: Path, external_config: bool) -> None:
    source = (ROOT / "ops" / "packaging" / "install.sh").read_text(encoding="utf-8")
    # 在临时目录执行真实的回执分支，用 sudo 桩检查传给提权命令的参数。
    helpers = source[source.index("json_escape() {") : source.index("add_warning() {")]
    start = source.index('    if [ "$KIND" = "edge" ]; then\n        _edge_cmd=')
    steps_source = source[start : source.index("    printf '{\\n'", start)]
    prefix = tmp_path / "edge install"
    state = tmp_path / "system state"
    config = tmp_path / "edge config.yaml"
    env = {
        **os.environ,
        "KIND": "edge",
        "PREFIX": str(prefix),
        "BIN_REL": "bin/coglink-edge",
        "CONFIG": str(config),
        "_service_state": str(state),
        "_service_installed": "true",
        "_use_external_config": "1" if external_config else "0",
        "UNIT_NAME": "coglink-edge.service",
        "ENROLL_TOKEN": "test-enrollment-value",
    }
    result = subprocess.run(
        ["sh", "-c", helpers + steps_source + '\nprintf "[%s]\\n" "$_next_steps"'],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    status, enroll, restart = json.loads(result.stdout)
    args = ["--config", str(config)] if external_config else ["--state-dir", str(state)]
    binary = str(prefix / "bin" / "coglink-edge")
    for step, expected in (
        (status, ["--", binary, "status", *args, "--json"]),
        (enroll, ["--", binary, "enroll", *args, "--token", env["ENROLL_TOKEN"]]),
        (restart, ["systemctl", "restart", env["UNIT_NAME"]]),
    ):
        command = step.split("：", 1)[1]
        completed = subprocess.run(
            ["sh", "-c", 'sudo() { printf "%s\\n" "$@"; }\n' + command],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        assert completed.stdout.splitlines() == expected


def test_pkg_002_two_installs_are_idempotent(package_factory, tmp_path: Path) -> None:
    package = package_factory("edge")
    prefix = tmp_path / "install"
    home = tmp_path / "home"

    first = run_installer(package, "--no-service", "--prefix", str(prefix), home=home)
    assert first.returncode == 0, first.stderr
    config = home / ".config" / "coglink-edge" / "edge.yaml"
    # R14：edge 配置内嵌，安装器不再写 `~/.config/coglink-edge/edge.yaml`；
    # 幂等性只看安装目录的文件快照。
    assert not config.exists()
    before = snapshot(prefix)

    second = run_installer(package, "--no-service", "--prefix", str(prefix), home=home)
    assert second.returncode == 0, second.stderr
    assert snapshot(prefix) == before
    assert not config.exists()
    assert receipt_of(second.stdout)["result"] in {"unchanged", "repaired"}


def test_pkg_003_verify_names_the_corrupted_file(package_factory, tmp_path: Path) -> None:
    package = package_factory("edge")
    prefix = tmp_path / "install"
    assert run_installer(package, "--no-service", "--prefix", str(prefix)).returncode == 0

    target = prefix / "bin" / "coglink-edge"
    target.write_text(target.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")

    result = subprocess.run(
        ["sh", str(prefix / "install.sh"), "--verify", "--prefix", str(prefix)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode != 0
    output = result.stdout + result.stderr
    assert "bin/coglink-edge" in output
    assert "mismatch" in output.lower() or "不匹配" in output


def test_pkg_005_non_root_install_lands_in_local(package_factory, tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root 环境无法验证非 root 默认前缀")
    package = package_factory("edge")
    home = tmp_path / "home"
    root = tmp_path / "root"
    root.mkdir()
    # 包目录放到 HOME 之外，确保默认前缀只由 HOME 决定。
    result = run_installer(package, "--no-service", home=home)
    assert result.returncode == 0, result.stderr
    prefix = home / ".local" / "lib" / "coglink-edge"
    assert prefix.is_dir()
    assert receipt_of(result.stdout)["prefix"] == str(prefix)
    version = subprocess.run(
        [str(prefix / "bin" / "coglink-edge"), "--version"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert version.returncode == 0
    assert version.stdout.strip() == _RELEASE_VERSION
    link = home / ".local" / "bin" / "coglink-edge"
    assert link.is_symlink() and link.resolve() == prefix / "bin" / "coglink-edge"


def test_check_is_read_only_and_reports_items(package_factory, tmp_path: Path) -> None:
    package = package_factory("edge")
    prefix = tmp_path / "not-yet"
    before = snapshot(package.parent)
    result = run_installer(package, "--check", "--prefix", str(prefix))
    assert result.returncode == 0, result.stderr
    assert snapshot(package.parent) == before
    payload = json.loads(result.stdout[result.stdout.index("{") :])
    assert payload["pack"] == "coglink-edge"
    assert isinstance(payload["checks"], list) and payload["checks"]
    assert payload["existing_install"] is False


def test_pkg_006_edge_package_has_no_mcp(package_factory) -> None:
    package = package_factory("edge")
    assert not any(path.name == "mcp" for path in package.rglob("mcp"))
    for path in package.rglob("*"):
        if path.is_file() and path.suffix in {".json", ".yaml", ".sh", ".md"}:
            assert "mcpServers" not in path.read_text(encoding="utf-8", errors="replace")


def test_installer_uses_registered_permission_codes(package_factory, tmp_path: Path) -> None:
    """`12` §4.4：安装器只能输出 install.json 登记过的码，不能自造 `E_PERM`。"""
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    bad_prefix = blocker / "sub"

    # R15：client 包不再带 install.sh（改为 AGENT-INSTALL.md 由 Agent 自装），只测 edge。
    for target, code in (("edge", "E_EDGE_PERM"),):
        package = package_factory(target)
        result = run_installer(package, "--no-service", "--prefix", str(bad_prefix))
        assert result.returncode != 0
        assert code in result.stderr, result.stderr
        assert not re.search(r"(?<![A-Z_])E_PERM(?![A-Z_])", result.stderr), result.stderr


@pytest.mark.skip(reason="R15：client 包不再提供 install.sh（改为 AGENT-INSTALL.md）")
def test_client_install_runs_init_with_token_file(build_module: ModuleType, tmp_path: Path) -> None:
    """`12` §3.2：client 安装收尾必须调用 `init --token-file`，临时文件用完即删。"""
    log = tmp_path / "args.log"
    binary = tmp_path / "fake-client"
    binary.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> "{log}"\nexit 0\n', encoding="utf-8")
    binary.chmod(0o755)
    package = build_module.assemble_package("client", binary, dist=tmp_path / "dist")

    token_file = tmp_path / "client.token"
    token_file.write_text("client-token-for-install-test", encoding="utf-8")
    result = run_installer(
        package, "--no-service", "--token-file", str(token_file), home=tmp_path / "home"
    )
    assert result.returncode == 0, result.stderr

    args = log.read_text(encoding="utf-8").splitlines()
    assert "init" in args
    assert "--token-file" in args
    assert str(token_file) in args
    assert not token_file.exists()


@pytest.fixture()
def admin_package_factory(build_module: ModuleType, tmp_path: Path):
    def make() -> Path:
        return build_module.assemble_package("admin", None, dist=tmp_path / "dist")

    return make


def test_pkg_006_admin_package_has_no_mcp(admin_package_factory) -> None:
    """`12` §6.2：管理包只有 Skill + HTTP 连接配置，无代码、无 MCP。"""
    package = admin_package_factory()
    assert not any(path.name == "mcp" for path in package.rglob("mcp"))
    for path in package.rglob("*"):
        if path.is_file() and path.suffix in {".json", ".yaml", ".sh", ".md", ".py", ".toml"}:
            assert "mcpServers" not in path.read_text(encoding="utf-8", errors="replace")
    skill = package / "skills" / "coglink-admin" / "SKILL.md"
    assert skill.is_file()
    assert skill.read_text(encoding="utf-8").startswith("---\n")
    assert "name: coglink-admin" in skill.read_text(encoding="utf-8")
    connect = json.loads((package / "connect" / "coglink-admin.json").read_text(encoding="utf-8"))
    assert "coglink" in connect and "api_base" in connect["coglink"]


def test_admin_check_and_install_land_in_share(admin_package_factory, tmp_path: Path) -> None:
    package = admin_package_factory()
    check = run_installer(package, "--check")
    assert check.returncode == 0, check.stderr
    payload = json.loads(check.stdout[check.stdout.index("{") :])
    assert payload["pack"] == "coglink-admin"
    assert payload["ready"] is True

    home = tmp_path / "home"
    result = run_installer(package, home=home)
    assert result.returncode == 0, result.stderr
    prefix = home / ".local" / "share" / "coglink" / "admin"
    assert (prefix / "skills" / "coglink-admin" / "SKILL.md").is_file()
    assert (prefix / "connect" / "coglink-admin.json").is_file()
    assert not any(path.name == "mcp" for path in prefix.rglob("mcp"))
    receipt = receipt_of(result.stdout)
    assert receipt["prefix"] == str(prefix)
    assert receipt["mcp"] == "not_installed"


# ------------------------------------------------------------------ TOK-011/012

#: 测试自己的三枚凭据：只用于验证「文本面 0 命中、二进制内允许存在」。
TOK_EDGE_TOKEN = "tok-011-builtin-token-0a1b2c3d"
TOK_DEVICE_SECRET = "tok-011-device-secret-4e5f6071"
TOK_CLIENT_TOKEN = "tok-011-client-token-8293a4b5"
DEVICE_CODE = "7K2M-9QX4-RBDV"


def _text_blob(root: Path) -> str:
    """收集包内所有 UTF-8 文本文件；`bin/` 下的产物按二进制处理，不参与文本面断言。"""
    blobs: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if relative.startswith("bin/"):
            continue
        data = path.read_bytes()
        try:
            blobs.append(data.decode("utf-8"))
        except UnicodeDecodeError:
            continue
    return "\n".join(blobs)


def _zip_text_blob(archive: Path) -> str:
    blobs: list[str] = []
    with zipfile.ZipFile(archive) as bundle:
        for info in bundle.infolist():
            if info.filename.startswith("bin/"):
                continue
            data = bundle.read(info)
            try:
                blobs.append(data.decode("utf-8"))
            except UnicodeDecodeError:
                continue
    return "\n".join(blobs)


def test_tok_011(build_module: ModuleType, tmp_path: Path) -> None:
    """TOK-011：内置令牌只允许在二进制里，包内所有文本文件 0 命中。"""
    secrets = {
        "edge_token": TOK_EDGE_TOKEN,
        "device_secret": TOK_DEVICE_SECRET,
        "client_token": TOK_CLIENT_TOKEN,
    }
    binary = tmp_path / "edge-binary"
    binary.write_bytes(
        b"\x7fELF\x00" + b"\x00".join(value.encode("utf-8") for value in secrets.values())
    )
    package = build_module.assemble_package("edge", binary, dist=tmp_path / "dist")

    packed_binary = (package / "bin" / "coglink-edge").read_bytes()
    text = _text_blob(package)
    archive = package.parent / f"{package.name}.zip"
    zipped_text = _zip_text_blob(archive)

    for name, value in secrets.items():
        assert value.encode("utf-8") in packed_binary, f"夹具没有把 {name} 放进二进制"
        assert value not in text, f"{name} 出现在包内文本文件里"
        assert value not in zipped_text, f"{name} 出现在 zip 内文本成员里"


def _edge_env(home: Path, resource_root: Path) -> dict[str, str]:
    env = {
        "HOME": str(home),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TMPDIR": str(home.parent / "tmp"),
        "NO_PROXY": "*",
        "no_proxy": "*",
        "COGLINK_RESOURCE_ROOT": str(resource_root),
    }
    Path(env["TMPDIR"]).mkdir(parents=True, exist_ok=True)
    return env


def _write_edge_config(tmp_path: Path, home: Path) -> tuple[Path, EdgeConfig]:
    config = EdgeConfig.model_validate(
        {
            "version": 1,
            "agent": {
                "name": "edge-r5-tok-012",
                "state_dir": (home / ".local" / "state" / "coglink-edge").as_posix(),
            },
            "center": {
                "ws_url": "ws://127.0.0.1:1/ws/v1/edge",
                "enroll_url": "http://127.0.0.1:1/api/v1/edge/enroll",
                "tls_verify": False,
            },
            "logging": {"dir": (tmp_path / "edge-log").as_posix()},
        }
    )
    path = home / ".config" / "coglink-edge" / "edge.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(config.model_dump(mode="json"), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path, config


def _wait_for_log(path: Path, needle: str, *, timeout: float = 10.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
            if needle in text:
                return text
        time.sleep(0.05)
    raise AssertionError(f"日志里没有出现 {needle!r}：{path}")


def _stop(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)


@pytest.fixture(scope="module")
def edge_binary() -> Path:
    """真实 onefile 产物；CI 里没有 dist 时按同一入口补一次构建。"""
    binary = ROOT / "dist" / "coglink-edge"
    if binary.is_file():
        return binary
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tools" / "build.py"),
            "--only",
            "edge",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert binary.is_file()
    return binary


def test_tok_012(edge_binary: Path, build_module: ModuleType, tmp_path: Path) -> None:
    """TOK-012：帮助、status、doctor、日志、安装回执都不含内置令牌或 device_secret。"""
    home = tmp_path / "home"
    config_path, config = _write_edge_config(tmp_path, home)
    state_dir = Path(config.agent.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    device_file = state_dir / "device.json"
    device_file.write_text(
        json.dumps(
            {
                "device_id": "dev-0123456789abcdef0123456789abcdef",
                "device_code": DEVICE_CODE,
                "device_secret": TOK_DEVICE_SECRET,
                "center_url": "http://127.0.0.1:1",
                "enrolled_at": "2026-11-14T00:00:00.000Z",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    device_file.chmod(0o600)

    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "edge_token.txt").write_text(TOK_EDGE_TOKEN, encoding="utf-8")
    env = _edge_env(home, bundle)

    help_run = subprocess.run(
        [str(edge_binary), "--help"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert help_run.returncode == 0

    status_run = subprocess.run(
        [str(edge_binary), "status", "--config", str(config_path), "--json"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert status_run.returncode == 0, status_run.stderr
    status_payload = json.loads(status_run.stdout)
    assert status_payload["device_code"] == "7K2M-****-****"

    doctor_run = subprocess.run(
        [str(edge_binary), "doctor", "--config", str(config_path), "--json"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert doctor_run.returncode == 0, doctor_run.stderr
    assert json.loads(doctor_run.stdout)["status"] == "blocked"

    process = subprocess.Popen(
        [str(edge_binary), "run", "--config", str(config_path)],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        log_text = _wait_for_log(Path(config.logging.dir) / "edge.log", "准备重连")
    finally:
        _stop(process)

    package = build_module.assemble_package("edge", edge_binary, dist=tmp_path / "dist")
    prefix = home / ".local" / "lib" / "coglink-edge"
    installed = run_installer(package, "--no-service", "--prefix", str(prefix), home=home)
    assert installed.returncode == 0, installed.stderr
    receipt = receipt_of(installed.stdout)
    assert receipt["result"] in {"installed", "unchanged", "repaired"}

    surfaces = "\n".join(
        [
            help_run.stdout,
            help_run.stderr,
            status_run.stdout,
            status_run.stderr,
            doctor_run.stdout,
            doctor_run.stderr,
            log_text,
            installed.stdout,
            installed.stderr,
        ]
    )
    assert TOK_EDGE_TOKEN not in surfaces
    assert TOK_DEVICE_SECRET not in surfaces
    assert "device_secret" not in surfaces
    assert DEVICE_CODE not in surfaces
    assert "7K2M-****-****" in status_run.stdout


def test_package_contains_third_party_notices(package_factory) -> None:
    package = package_factory("edge")
    notices = package / "THIRD-PARTY-NOTICES.md"
    assert notices.is_file()
    text = notices.read_text(encoding="utf-8")
    assert "第三方" in text
    lowered = text.lower()
    for name in ("pydantic", "httpx", "mcp"):
        assert name in lowered
