"""P7-04：设备本地密码的生成、落盘、展示与连接校验。

现场缺陷是「Agent 向用户要被控端窗口里的本地密码，而窗口只显示设备码」。这里按
产品闭环的四段判定：

1. `enroll` 生成 6 位数字并写入 `device.json`，与 `device_secret` 同样只落 0600；
2. `enroll` 的人类可读输出同时给出设备码与本地密码（已有 device.json 也读出来打印）；
3. `connect_request` 的 `password` 与 `local_password` 不匹配时回 `ok=false` +
   `E_AUTH_UNAUTHORIZED`；
4. 旧 `device.json` 没有 `local_password` 时保持兼容，接受任意密码。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from coglink.common.config import EdgeConfig
from coglink.common.credentials import Secret
from coglink.edge import commands as edge_commands
from coglink.edge.__main__ import make_connect_handler
from coglink.edge.state import generate_local_password, read_device
from coglink.protocol.errors import ErrorCode, ErrorObject


class _FakeWs:
    """只记录 `respond_connect` 的调用；handler 不需要真实连接。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def respond_connect(self, **kwargs: object) -> None:
        self.calls.append(kwargs)


def _config(tmp_path: Path) -> EdgeConfig:
    return EdgeConfig.model_validate(
        {
            "version": 1,
            "agent": {"name": "edge-01", "state_dir": (tmp_path / "state").as_posix()},
            "center": {
                "ws_url": "ws://127.0.0.1:1/ws/v1/edge",
                "enroll_url": "http://127.0.0.1:1/api/v1/edge/enroll",
            },
            "logging": {"dir": (tmp_path / "log").as_posix()},
        }
    )


def _write_device(
    state_dir: Path, *, local_password: str | None = "123456", secret: str = "dev-secret"
) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "device_id": "dev-1",
        "device_code": "7K2M-9QX4-RBDV",
        "device_secret": secret,
        "center_url": "http://127.0.0.1:1",
        "enrolled_at": "2026-11-16T00:00:00.000Z",
    }
    if local_password is not None:
        payload["local_password"] = local_password
    path = state_dir / "device.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    path.chmod(0o600)


def _frame(password: str) -> dict[str, object]:
    return {
        "type": "connect_request",
        "request_id": "req-1",
        "conn_id": "conn-1",
        "device_id": "dev-1",
        "password": password,
        "purpose": "排查",
    }


async def test_correct_local_password_is_accepted(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    _write_device(state_dir, local_password="123456")
    ws = _FakeWs()

    await make_connect_handler(ws, state_dir=state_dir)(_frame("123456"))

    assert ws.calls == [{"conn_id": "conn-1", "request_id": "req-1", "ok": True}]


async def test_wrong_local_password_is_rejected_with_existing_code(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    _write_device(state_dir, local_password="123456")
    ws = _FakeWs()

    await make_connect_handler(ws, state_dir=state_dir)(_frame("654321"))

    assert ws.calls[0]["ok"] is False
    error = ws.calls[0]["error"]
    assert isinstance(error, ErrorObject)
    assert error.code is ErrorCode.E_AUTH_UNAUTHORIZED


async def test_old_device_file_without_local_password_accepts_any_password(
    tmp_path: Path,
) -> None:
    """旧 device.json 没有字段：不得把所有老设备锁在门外。"""
    state_dir = tmp_path / "state"
    _write_device(state_dir, local_password=None)
    ws = _FakeWs()

    await make_connect_handler(ws, state_dir=state_dir)(_frame("anything-goes"))

    assert ws.calls[0]["ok"] is True


def test_generated_local_password_is_six_digits() -> None:
    values = {generate_local_password().reveal() for _ in range(50)}

    assert all(re.fullmatch(r"\d{6}", value) for value in values)
    assert len(values) > 1


def test_local_password_is_masked_in_device_repr(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    _write_device(state_dir, local_password="123456")

    device = read_device(state_dir)

    assert isinstance(device.local_password, Secret)
    assert device.local_password.reveal() == "123456"
    assert "123456" not in repr(device)


def test_enroll_writes_and_prints_local_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path)

    class _Response:
        status_code = 201
        text = json.dumps(
            {
                "device_id": "dev-1",
                "device_code": "7K2M-9QX4-RBDV",
                "device_secret": "dev-secret",
                "center_time": "2026-11-16T00:00:00.000Z",
            }
        )

    class _Client:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def post(self, url: str, json: object) -> _Response:
            return _Response()

    monkeypatch.setattr(edge_commands.httpx, "Client", _Client)

    assert edge_commands.enroll(config, token="token", center=None, as_json=False) == 0

    written = json.loads((tmp_path / "state" / "device.json").read_text(encoding="utf-8"))
    assert re.fullmatch(r"\d{6}", written["local_password"])
    out = capsys.readouterr().out
    assert "设备码：7K2M-9QX4-RBDV" in out
    assert f"本地密码：{written['local_password']}" in out


def test_enroll_existing_device_prints_saved_local_password(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path)
    _write_device(Path(config.agent.state_dir), local_password="778899")

    assert edge_commands.enroll(config, token=None, center=None, as_json=False) == 0

    out = capsys.readouterr().out
    assert "设备码：7K2M-9QX4-RBDV" in out
    assert "本地密码：778899" in out
