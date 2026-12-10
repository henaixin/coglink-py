"""注册链路端到端：`create-enroll-token` → `coglink-agent enroll` → `run` 注册成功。

这条用例钉住 R4 遗留的「凭据无效」根因（`05` L163）：

- 注册用的 `entity_id` 必须来自 `<state_dir>/device.json` 的 `device_id`，
  **不是** `config.agent.name`（那是显示名）；
- `enroll` 落盘的 `device.json` 权限必须是 0600；
- `device_secret` 不出现在任何命令输出里。

测试用真 uvicorn 服务（独立线程）、真 SQLite、真 CLI 入口，不 mock transport。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import socket
import sqlite3
import threading
import time
from pathlib import Path

import pytest
import uvicorn
import yaml

from coglink.center.__main__ import main as center_main
from coglink.center.app import create_app
from coglink.common.config import CenterConfig, EdgeConfig
from coglink.edge import __main__ as edge_entry
from coglink.edge.__main__ import main as edge_main
from coglink.edge.__main__ import serve_once
from coglink.edge.state import read_device

CENTER_TIMEOUT_S = 15.0
DISPLAY_NAME = "现场显示名-不是身份"


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def write_center_config(tmp_path: Path) -> tuple[Path, CenterConfig]:
    secret_key = tmp_path / "etc" / "secret_key"
    secret_key.parent.mkdir(parents=True, exist_ok=True)
    secret_key.write_text("test-secret-key-enroll-run\n", encoding="utf-8")
    config = CenterConfig.model_validate(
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
            "logging": {"dir": (tmp_path / "log").as_posix()},
        }
    )
    path = tmp_path / "center.yaml"
    path.write_text(
        yaml.safe_dump(config.model_dump(mode="json"), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path, config


def write_edge_config(tmp_path: Path, base: str) -> tuple[Path, EdgeConfig]:
    config = EdgeConfig.model_validate(
        {
            "version": 1,
            "agent": {
                "name": DISPLAY_NAME,
                "state_dir": (tmp_path / "edge-state").as_posix(),
            },
            "center": {
                "ws_url": f"{base.replace('http://', 'ws://')}/ws/v1/edge",
                "enroll_url": f"{base}/api/v1/edge/enroll",
            },
            "logging": {"dir": (tmp_path / "edge-log").as_posix()},
        }
    )
    path = tmp_path / "edge.yaml"
    path.write_text(
        yaml.safe_dump(config.model_dump(mode="json"), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path, config


class RunningCenter:
    """在后台线程里跑真 uvicorn；`started` 置位后才返回。"""

    def __init__(self, config: CenterConfig, port: int) -> None:
        self._server = uvicorn.Server(
            uvicorn.Config(
                create_app(config),
                host="127.0.0.1",
                port=port,
                log_level="warning",
                lifespan="on",
            )
        )
        self._thread = threading.Thread(target=self._server.run, name="center-thread", daemon=True)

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


def parse_token(stdout: str) -> str:
    for line in stdout.splitlines():
        if line.startswith("token: "):
            return line[len("token: ") :].strip()
    raise AssertionError(f"输出里没有 token 行：{stdout!r}")


async def serve_until_registered(
    config: EdgeConfig, db_path: Path, device_id: str, *, timeout: float = 10.0
) -> None:
    """跑 `serve_once`，等库里出现这台设备的 `last_seen_at` 后停掉。

    注册失败时 `serve_once` 自己抛 `EdgeConnectionError`，这里原样冒出来——不吞异常。
    """
    stop = asyncio.Event()
    task = asyncio.create_task(serve_once(config, stop=stop), name="edge-run")
    deadline = asyncio.get_running_loop().time() + timeout
    try:
        while True:
            if task.done():
                task.result()
                raise AssertionError("serve_once 在注册完成前就返回了")
            rows = query(
                db_path,
                "SELECT last_seen_at FROM principal WHERE role = 'edge' AND entity_id = ?",
                (device_id,),
            )
            if rows and rows[0][0] is not None:
                break
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("edge 未在预算内完成 WS 注册")
            await asyncio.sleep(0.05)
    finally:
        stop.set()
        with contextlib.suppress(Exception):
            await task


def test_enroll_uses_token_from_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-04：无 `--token` 时读构建期内置令牌，成功后立即删除该文件。"""
    center_path, center_config = write_center_config(tmp_path)
    assert (
        center_main(
            [
                "create-enroll-token",
                "--config",
                str(center_path),
                "--batch",
                "bundled",
                "--max-uses",
                "1",
                "--expires-days",
                "1",
            ]
        )
        == 0
    )
    token = parse_token(capsys.readouterr().out)

    with RunningCenter(center_config, free_port()) as base:
        edge_path, _ = write_edge_config(tmp_path, base)
        raw = yaml.safe_load(edge_path.read_text(encoding="utf-8"))
        raw["tokens"] = {"edge_token": token}
        edge_path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
        monkeypatch.delenv("COGLINK_EDGE_TOKEN", raising=False)

        assert edge_main(["enroll", "--config", str(edge_path), "--center", base, "--json"]) == 0
        captured = capsys.readouterr()
        assert json.loads(captured.out)["registered"] is True
        assert token not in captured.out + captured.err


def test_enroll_then_run_registers_with_device_id(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    center_path, center_config = write_center_config(tmp_path)
    assert (
        center_main(
            [
                "create-enroll-token",
                "--config",
                str(center_path),
                "--batch",
                "e2e",
                "--max-uses",
                "5",
                "--expires-days",
                "1",
            ]
        )
        == 0
    )
    token = parse_token(capsys.readouterr().out)

    with RunningCenter(center_config, free_port()) as base:
        edge_path, edge_config = write_edge_config(tmp_path, base)

        assert (
            edge_main(
                [
                    "enroll",
                    "--config",
                    str(edge_path),
                    "--token",
                    token,
                    "--center",
                    base,
                ]
            )
            == 0
        )
        captured = capsys.readouterr()
        device_file = Path(edge_config.agent.state_dir) / "device.json"
        assert device_file.is_file()
        assert (device_file.stat().st_mode & 0o777) == 0o600
        device = json.loads(device_file.read_text(encoding="utf-8"))
        assert set(device) >= {
            "device_id",
            "device_code",
            "device_secret",
            "center_url",
            "enrolled_at",
        }
        assert device["device_id"].startswith("dev-")
        assert device["device_id"] != DISPLAY_NAME
        # 回执只给 device_code，明文与 device_secret 都不出现。
        assert device["device_code"] in captured.out
        assert device["device_secret"] not in captured.out + captured.err
        assert "device_secret" not in captured.out

        install_id_file = Path(edge_config.agent.state_dir) / "install_id"
        assert install_id_file.is_file()
        assert (install_id_file.stat().st_mode & 0o777) == 0o600

        asyncio.run(
            serve_until_registered(
                edge_config, Path(center_config.storage.forward_db), device["device_id"]
            )
        )

    rows = query(
        Path(center_config.storage.forward_db),
        "SELECT entity_id, last_seen_at FROM principal WHERE role = 'edge'",
    )
    assert len(rows) == 1
    entity_id, last_seen = rows[0]
    assert entity_id == device["device_id"], "entity_id 必须取 device.json 的 device_id"
    assert entity_id != DISPLAY_NAME, "显示名不得被当成身份"
    assert last_seen is not None


def test_portable_identity_and_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    center_path, center_config = write_center_config(tmp_path)
    tokens = []
    for label in ("first", "replacement"):
        assert (
            center_main(
                [
                    "create-enroll-token",
                    "--config",
                    str(center_path),
                    "--batch",
                    label,
                    "--max-uses",
                    "5",
                    "--expires-days",
                    "1",
                ]
            )
            == 0
        )
        tokens.append(parse_token(capsys.readouterr().out))

    original = tmp_path / "original"
    original.mkdir()
    executable = original / "coglink-edge"
    executable.touch()
    monkeypatch.setattr(edge_entry.sys, "frozen", True, raising=False)
    monkeypatch.setattr(edge_entry, "program_dir", lambda: executable.parent)
    monkeypatch.delenv("COGLINK__AGENT__STATE_DIR", raising=False)
    db_path = Path(center_config.storage.forward_db)

    def enrollment_counts() -> tuple[list[tuple[object, ...]], list[tuple[object, ...]]]:
        return (
            query(db_path, "SELECT count(*) FROM edge_enroll_event"),
            query(db_path, "SELECT used_count FROM edge_enroll_token ORDER BY batch_label"),
        )

    with RunningCenter(center_config, free_port()) as base:
        config_path, config = write_edge_config(tmp_path, base)
        config_args = ["--config", str(config_path)]
        assert edge_main(["enroll", *config_args, "--token", tokens[0]]) == 0
        original_identity = read_device(original / "state")
        counts = enrollment_counts()
        assert counts == ([(1,)], [(1,), (0,)])

        # Replace the executable in place, then copy it on its own and with the state directory.
        executable.write_bytes(b"new release")
        effective = edge_entry.apply_portable_defaults(config)
        asyncio.run(serve_until_registered(effective, db_path, original_identity.device_id))
        assert read_device(original / "state") == original_identity
        assert enrollment_counts() == counts
        relocated = tmp_path / "relocated"
        relocated.mkdir()
        executable = Path(shutil.copy2(executable, relocated))
        assert edge_main(["run", *config_args, "--no-gui"]) == 3
        error = capsys.readouterr().err
        assert "一并拷贝 state/ 目录" in error and "enroll --token" in error
        assert enrollment_counts() == counts

        state_dir = relocated / "state"
        shutil.copytree(original / "state", state_dir)
        assert read_device(state_dir) == original_identity
        query(
            db_path,
            "UPDATE principal SET last_seen_at=NULL WHERE entity_id=?",
            (original_identity.device_id,),
        )
        effective = edge_entry.apply_portable_defaults(config)
        asyncio.run(serve_until_registered(effective, db_path, original_identity.device_id))
        assert enrollment_counts() == counts

        # Exercise the real WS reset response from a principal in the admin reset state.
        query(
            db_path,
            "UPDATE principal SET enabled=0, reenroll_required_at=? WHERE entity_id=?",
            ("2026-12-11T00:00:00Z", original_identity.device_id),
        )
        assert asyncio.run(asyncio.wait_for(edge_entry.run_forever(effective), 3)) == 3
        assert "本设备已被注销，请向管理员索取新令牌" in capsys.readouterr().err
        assert edge_entry._gui_state(effective).stopped
        assert enrollment_counts() == counts
        assert edge_main(["enroll", *config_args, "--replace"]) == 1
        assert read_device(state_dir) == original_identity
        assert edge_main(["enroll", *config_args, "--replace", "--token", tokens[1]]) == 0
        replacement = read_device(state_dir)
        assert replacement.device_id != original_identity.device_id
        asyncio.run(serve_until_registered(effective, db_path, replacement.device_id))
