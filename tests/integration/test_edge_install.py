"""R5-P5 §2 的 AGT-002/008/009/010：被控端安装、申领、吊销、重装与重启。

四条判据都围绕同一条真实链路：**安装器装文件 → edge 用内置令牌申领 →
device.json 落盘 → 之后只读 device.json**。因此测试不 mock 任何一层：

- center 用真 uvicorn（随机端口、进程内线程）起，库是真迁移的 SQLite；
- 安装器跑真 `ops/packaging/install.sh`，包由 `tools/build.py` 的 assemble 路径组装；
- edge 跑真 `dist/coglink-edge` onefile 产物，显式登记从测试配置取令牌；
- 通过中心的 HTTP 请求计数核对是否调用登记端点，通过 `edge_enroll_event` 核对登记结果。

测试全部落在临时目录：临时 HOME、临时 state_dir、随机端口，不依赖 172.17.0.1。
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import secrets
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import ModuleType

import pytest
import uvicorn
import yaml

from coglink.center.app import create_app
from coglink.common.config import CenterConfig, EdgeConfig
from coglink.common.credentials import fingerprint_secret
from coglink.common.db import Database, default_migrations_dir
from coglink.common.ids import new_ulid
from coglink.common.time import utc_now_rfc3339
from coglink.protocol.routes import ENROLL_PATH

ROOT = Path(__file__).resolve().parents[2]
EDGE_BINARY = ROOT / "dist" / "coglink-edge"
#: 运行时配置、Center 测试库和输出检查共用同一枚测试令牌。
EDGE_TOKEN = f"edge_enroll-{secrets.token_hex(16)}"
CENTER_TIMEOUT_S = 15.0


# ------------------------------------------------------------------ 构建与包


def _load_build_module() -> ModuleType:
    path = ROOT / "tools" / "build.py"
    spec = importlib.util.spec_from_file_location("coglink_tools_build_edge_install", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def build_module() -> ModuleType:
    return _load_build_module()


@pytest.fixture(scope="module")
def edge_binary() -> Path:
    """真实 onefile 产物；CI 里没有 dist 时按同一入口补一次构建。"""
    if EDGE_BINARY.is_file():
        return EDGE_BINARY
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tools" / "build.py"),
            "--v2",
            "--only",
            "edge",
            "--edge-example",
        ],
        cwd=ROOT,
        env={**os.environ, "EDGE_ENROLL": EDGE_TOKEN},
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert EDGE_BINARY.is_file()
    return EDGE_BINARY


def assemble(build_module: ModuleType, binary: Path, tmp_path: Path) -> Path:
    return build_module.assemble_package("edge", binary, dist=tmp_path / "dist")


# ------------------------------------------------------------------ center


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def write_center_config(tmp_path: Path) -> CenterConfig:
    secret_key = tmp_path / "etc" / "secret_key"
    secret_key.parent.mkdir(parents=True, exist_ok=True)
    secret_key.write_text("test-secret-key-edge-install\n", encoding="utf-8")
    return CenterConfig.model_validate(
        {
            "version": 1,
            "server": {"public_url": "https://coglink.test"},
            "storage": {
                "admin_db": (tmp_path / "admin.db").as_posix(),
                "forward_db": (tmp_path / "forward.db").as_posix(),
                "knowledge_db": (tmp_path / "knowledge.db").as_posix(),
                "blob_dir": (tmp_path / "blobs").as_posix(),
            },
            "security": {"secret_key_file": secret_key.as_posix()},
            "logging": {"dir": (tmp_path / "center-log").as_posix()},
        }
    )


def seed_enroll_token(config: CenterConfig, *, enabled: int = 1, max_uses: int = 5) -> str:
    """按生产同一份指纹算法落一批内置令牌；测试只固定明文值，不穿透查询路径。"""
    database = Database(
        path=Path(config.storage.forward_db),
        migrations_dir=default_migrations_dir("center_forward"),
    )
    database.migrate()
    enroll_id = new_ulid()
    conn = database.connect()
    try:
        conn.execute(
            "INSERT INTO edge_enroll_token (enroll_id, token_hash, batch_label, enabled,"
            " max_uses, used_count, expires_at, created_at)"
            " VALUES (?, ?, 'r5-agt', ?, ?, 0, NULL, ?)",
            (
                enroll_id,
                fingerprint_secret(EDGE_TOKEN),
                enabled,
                max_uses,
                utc_now_rfc3339(),
            ),
        )
    finally:
        conn.close()
    return enroll_id


class RunningCenter:
    """在后台线程跑真 uvicorn；只有 `started` 置位后才返回基址。"""

    def __init__(self, config: CenterConfig, port: int) -> None:
        self.enroll_requests = 0
        app = create_app(config)

        @app.middleware("http")
        async def count_enroll_requests(request, call_next):
            if request.method == "POST" and request.url.path == ENROLL_PATH:
                self.enroll_requests += 1
            return await call_next(request)

        self._server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=port,
                log_level="warning",
                lifespan="on",
            )
        )
        self._thread = threading.Thread(
            target=self._server.run, name="edge-install-center", daemon=True
        )

    def __enter__(self) -> str:
        self._thread.start()
        deadline = time.monotonic() + CENTER_TIMEOUT_S
        while not self._server.started:
            if not self._thread.is_alive():
                raise AssertionError("center 线程提前退出")
            if time.monotonic() > deadline:
                raise AssertionError(f"center 在 {CENTER_TIMEOUT_S}s 内没有 started")
            time.sleep(0.01)
        return f"http://127.0.0.1:{self._server.config.port}"

    def __exit__(self, *exc_info: object) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=CENTER_TIMEOUT_S)
        assert not self._thread.is_alive(), "center 线程未能退出"


def query(db_path: Path, sql: str, params: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        return [tuple(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def count(db_path: Path, sql: str, params: tuple[object, ...] = ()) -> int:
    return int(query(db_path, sql, params)[0][0])


# ------------------------------------------------------------------ edge


def write_edge_config(tmp_path: Path, home: Path, base: str) -> tuple[Path, EdgeConfig]:
    data = {
        "version": 1,
        "agent": {
            "name": "edge-r5-agt（显示名不是身份）",
            "state_dir": (home / ".local" / "state" / "coglink-edge").as_posix(),
        },
        "center": {
            "ws_url": f"{base.replace('http://', 'ws://')}/ws/v1/edge",
            "enroll_url": f"{base}/api/v1/edge/enroll",
            "tls_verify": False,
        },
        "logging": {"dir": (tmp_path / "edge-log").as_posix()},
        "tokens": {"edge_token": EDGE_TOKEN},
    }
    config = EdgeConfig.model_validate(data)
    path = home / ".config" / "coglink-edge" / "edge.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    # `tokens.edge_token` 是 SecretStr，不能用 model_dump 回写（会变成掩码），
    # 否则 edge 重新加载配置时按非法令牌处理，走不到本用例要测的分支。
    path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path, config


def base_env(home: Path, *, resource_root: Path | None = None) -> dict[str, str]:
    """最小环境：不继承任何 COGLINK_*，避免父进程环境把测试变成另一种输入。"""
    env = {
        "HOME": str(home),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TMPDIR": str(home.parent / "tmp"),
        "NO_PROXY": "*",
        "no_proxy": "*",
    }
    Path(env["TMPDIR"]).mkdir(parents=True, exist_ok=True)
    if resource_root is not None:
        env["COGLINK_RESOURCE_ROOT"] = str(resource_root)
    return env


def run_installer(
    package: Path,
    home: Path,
    *,
    prefix: Path,
    resource_root: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "sh",
            str(package / "install.sh"),
            "--no-service",
            "--prefix",
            str(prefix),
        ],
        cwd=package,
        env=base_env(home, resource_root=resource_root),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )


def run_edge(
    binary: Path,
    home: Path,
    *args: str,
    resource_root: Path,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    env = base_env(home, resource_root=resource_root)
    env["COGLINK__AGENT__STATE_DIR"] = str(home / ".local" / "state" / "coglink-edge")
    return subprocess.run(
        [str(binary), *args],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def write_bundle(tmp_path: Path) -> Path:
    bundle = tmp_path / "bundle"
    bundle.mkdir(exist_ok=True)
    return bundle


def receipt_of(stdout: str) -> dict[str, object]:
    marker = stdout.rfind("\n{")
    text = stdout[marker + 1 :] if marker >= 0 else stdout[stdout.find("{") :]
    assert text.startswith("{"), stdout
    return json.loads(text)


def assert_no_secret_value(label: str, *texts: str) -> None:
    combined = "\n".join(texts)
    assert EDGE_TOKEN not in combined, f"{label} 泄露了内置令牌"
    assert "device_secret" not in combined, f"{label} 泄露了 device_secret 字段"


def assert_does_not_ask_for_token(label: str, *texts: str) -> None:
    combined = "\n".join(texts)
    for phrase in ("--token", "请提供", "请输入", "输入令牌", "提供令牌"):
        assert phrase not in combined, f"{label} 向用户索取 token：{phrase!r}\n{combined}"


def device_file_of(config: EdgeConfig) -> Path:
    return Path(config.agent.state_dir) / "device.json"


# ------------------------------------------------------------------ AGT-002


def test_agt_002(
    edge_binary: Path,
    build_module: ModuleType,
    tmp_path: Path,
) -> None:
    """装完并完成申领：全程不需要用户提供 token，回执只给 `device_code`。"""
    center_config = write_center_config(tmp_path)
    seed_enroll_token(center_config)
    home = tmp_path / "home"

    with RunningCenter(center_config, free_port()) as base:
        config_path, config = write_edge_config(tmp_path, home, base)
        package = assemble(build_module, edge_binary, tmp_path)
        prefix = home / ".local" / "lib" / "coglink-edge"
        install = run_installer(package, home, prefix=prefix)
        assert install.returncode == 0, install.stderr
        receipt = receipt_of(install.stdout)
        assert receipt["result"] == "installed"
        assert_no_secret_value("安装回执", install.stdout, install.stderr)
        assert "首次安装请先显式登记" in receipt["next_step"]
        assert f"--state-dir '{prefix / 'bin' / 'state'}'" in receipt["next_steps"][1]

        bundle = write_bundle(tmp_path)
        enroll = run_edge(
            edge_binary,
            home,
            "enroll",
            "--config",
            str(config_path),
            "--json",
            resource_root=bundle,
        )
        assert enroll.returncode == 0, enroll.stdout + enroll.stderr
        payload = json.loads(enroll.stdout)
        assert payload["registered"] is True
        assert payload["already_registered"] is False
        assert isinstance(payload["device_code"], str) and payload["device_code"]
        assert "device_secret" not in enroll.stdout
        assert_no_secret_value("申领回执", enroll.stdout, enroll.stderr)
        assert_does_not_ask_for_token("申领回执", enroll.stdout, enroll.stderr)
        # 成功路径连 token 字样都不该出现：回执只给 device_code。
        assert "token" not in (enroll.stdout + enroll.stderr).lower()
        assert "token" not in (enroll.stdout + enroll.stderr).lower()

        device_file = device_file_of(config)
        assert device_file.is_file()
        assert stat.S_IMODE(device_file.stat().st_mode) == 0o600
        assert (
            count(
                Path(center_config.storage.forward_db),
                "SELECT COUNT(*) FROM principal WHERE role = 'edge'",
            )
            == 1
        )


# ------------------------------------------------------------------ AGT-008


def test_agt_008(
    edge_binary: Path,
    build_module: ModuleType,
    tmp_path: Path,
) -> None:
    """批次已吊销：文件照装，申领报 `E_EDGE_TOKEN` + `abort_contact_vendor`，status 为 blocked。"""
    center_config = write_center_config(tmp_path)
    seed_enroll_token(center_config, enabled=0)
    home = tmp_path / "home"

    with RunningCenter(center_config, free_port()) as base:
        config_path, config = write_edge_config(tmp_path, home, base)
        package = assemble(build_module, edge_binary, tmp_path)
        prefix = home / ".local" / "lib" / "coglink-edge"
        install = run_installer(package, home, prefix=prefix)
        assert install.returncode == 0, install.stderr
        assert (prefix / "bin" / "coglink-edge").is_file()
        assert_no_secret_value("吊销场景的安装回执", install.stdout, install.stderr)
        assert "首次安装请先显式登记" in receipt_of(install.stdout)["next_step"]

        bundle = write_bundle(tmp_path)
        enroll = run_edge(
            edge_binary,
            home,
            "enroll",
            "--config",
            str(config_path),
            "--json",
            resource_root=bundle,
        )
        assert enroll.returncode == 1
        payload = json.loads(enroll.stdout)
        assert payload["status"] == "blocked"
        assert payload["registered"] is False
        assert payload["error"]["code"] == "E_EDGE_TOKEN"
        assert payload["next_action"] == "abort_contact_vendor"
        assert_no_secret_value("吊销后的申领回执", enroll.stdout, enroll.stderr)
        assert_does_not_ask_for_token("吊销后的申领回执", enroll.stdout, enroll.stderr)

        status = run_edge(
            edge_binary,
            home,
            "status",
            "--config",
            str(config_path),
            "--json",
            resource_root=bundle,
        )
        assert status.returncode == 0, status.stderr
        status_payload = json.loads(status.stdout)
        assert status_payload["status"] == "blocked"
        assert status_payload["registered"] is False
        assert status_payload["device_code"] is None
        assert not device_file_of(config).exists()


# ------------------------------------------------------------------ AGT-009


def test_agt_009(
    edge_binary: Path,
    build_module: ModuleType,
    tmp_path: Path,
) -> None:
    """保留 state_dir 重装：不再发 enroll，device_code 与首次一致，center 仍只有一台。"""
    center_config = write_center_config(tmp_path)
    seed_enroll_token(center_config)
    forward_db = Path(center_config.storage.forward_db)
    home = tmp_path / "home"

    center = RunningCenter(center_config, free_port())
    with center as base:
        config_path, config = write_edge_config(tmp_path, home, base)
        package = assemble(build_module, edge_binary, tmp_path)
        prefix = home / ".local" / "lib" / "coglink-edge"

        first_install = run_installer(package, home, prefix=prefix)
        assert first_install.returncode == 0, first_install.stderr
        first_enroll = run_edge(
            edge_binary,
            home,
            "enroll",
            "--config",
            str(config_path),
            "--json",
            resource_root=write_bundle(tmp_path),
        )
        assert first_enroll.returncode == 0, first_enroll.stdout + first_enroll.stderr
        first = json.loads(first_enroll.stdout)
        device_before = device_file_of(config).read_bytes()
        events_after_first = count(forward_db, "SELECT COUNT(*) FROM edge_enroll_event")
        assert events_after_first == 1
        assert center.enroll_requests == 1

        second_install = run_installer(package, home, prefix=prefix)
        assert second_install.returncode == 0, second_install.stderr
        second_enroll = run_edge(
            edge_binary,
            home,
            "enroll",
            "--config",
            str(config_path),
            "--json",
            resource_root=write_bundle(tmp_path),
        )
        assert second_enroll.returncode == 0, second_enroll.stdout + second_enroll.stderr
        second = json.loads(second_enroll.stdout)

        assert second["already_registered"] is True
        assert second["device_code"] == first["device_code"]
        assert device_file_of(config).read_bytes() == device_before
        assert center.enroll_requests == 1, "重装后不得向登记端点发请求"
        assert count(forward_db, "SELECT COUNT(*) FROM edge_enroll_event") == events_after_first
        assert count(forward_db, "SELECT COUNT(*) FROM principal WHERE role = 'edge'") == 1


# ------------------------------------------------------------------ AGT-010


def _wait_for_new_last_seen(
    db_path: Path, device_id: str, previous: object, process: subprocess.Popen[bytes]
) -> object:
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if process.poll() is not None:
            _, stderr = process.communicate()
            raise AssertionError(f"edge 在注册前退出：{stderr.decode('utf-8', 'replace')}")
        rows = query(
            db_path,
            "SELECT last_seen_at FROM principal WHERE role = 'edge' AND entity_id = ?",
            (device_id,),
        )
        if rows and rows[0][0] is not None and rows[0][0] != previous:
            return rows[0][0]
        time.sleep(0.05)
    raise AssertionError("edge 未在预算内完成 WS 注册")


def _terminate(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)
    with contextlib.suppress(subprocess.TimeoutExpired, ValueError):
        process.communicate(timeout=2)


def test_agt_010(
    edge_binary: Path,
    build_module: ModuleType,
    tmp_path: Path,
) -> None:
    """沿用旧安装目录中的设备身份，连续启动三次且不重新登记。"""
    center_config = write_center_config(tmp_path)
    seed_enroll_token(center_config)
    forward_db = Path(center_config.storage.forward_db)
    home = tmp_path / "home"

    with RunningCenter(center_config, free_port()) as base:
        config_path, config = write_edge_config(tmp_path, home, base)
        package = assemble(build_module, edge_binary, tmp_path)
        prefix = home / ".local" / "lib" / "coglink-edge"
        assert run_installer(package, home, prefix=prefix).returncode == 0
        enroll = run_edge(
            edge_binary,
            home,
            "enroll",
            "--config",
            str(config_path),
            "--json",
            resource_root=write_bundle(tmp_path),
        )
        assert enroll.returncode == 0, enroll.stdout + enroll.stderr
        enrolled = json.loads(enroll.stdout)
        device_file = device_file_of(config)
        device_before = device_file.read_bytes()
        [(device_id,)] = query(forward_db, "SELECT entity_id FROM principal WHERE role = 'edge'")
        assert device_id.startswith("dev-")
        assert device_before.startswith(b"COGLINK-DEV1:")
        assert device_id.encode() not in device_before
        assert enrolled["device_code"]
        events = count(forward_db, "SELECT COUNT(*) FROM edge_enroll_event")
        assert events == 1
        used = query(forward_db, "SELECT used_count FROM edge_enroll_token")
        install_id = (device_file.parent / "install_id").read_bytes()

        deployed_binary = prefix / "bin" / "coglink-edge"
        assert not (deployed_binary.parent / "state" / "device.json").exists()
        last_seen: object = None
        for index in range(3):
            process = subprocess.Popen(
                [str(deployed_binary), "run", "--config", str(config_path)],
                env=base_env(home, resource_root=write_bundle(tmp_path)),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            try:
                last_seen = _wait_for_new_last_seen(forward_db, device_id, last_seen, process)
            finally:
                _terminate(process)
            assert device_file.read_bytes() == device_before, (
                f"第 {index + 1} 次重启改写了 device.json"
            )
            assert count(forward_db, "SELECT COUNT(*) FROM edge_enroll_event") == events
            assert query(forward_db, "SELECT used_count FROM edge_enroll_token") == used
            assert (device_file.parent / "install_id").read_bytes() == install_id
            assert count(forward_db, "SELECT COUNT(*) FROM principal WHERE role = 'edge'") == 1
