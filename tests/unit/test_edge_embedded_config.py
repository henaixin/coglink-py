"""冻结产物的外部配置、内嵌配置与登记行为。"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import httpx
import pytest

import coglink
from coglink.common.config import EDGE_TOKEN_PLACEHOLDER
from coglink.edge import __main__ as entry
from coglink.edge import commands

TOKEN = "edge_enroll-" + "0123456789abcdef" * 2
EXTERNAL_TOKEN = "edge_enroll-" + "a" * 32
CONFIG = f"""version: 1
agent:
  name: "edge-01"
  state_dir: "/tmp/coglink-edge"
center:
  ws_url: "wss://example.test/ws/v1/edge"
  enroll_url: "https://example.test/api/v1/edge/enroll"
logging:
  level: "info"
  dir: "/tmp/log"
tokens:
  edge_token: "{TOKEN}"
"""


def _write(path: Path, text: str = CONFIG) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def frozen_edge(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    executable = tmp_path / "original" / "coglink-edge"
    executable.parent.mkdir()
    executable.touch()
    embedded = _write(tmp_path / "unpacked" / "edge.yaml")
    cwd = _write(tmp_path / "cwd" / "edge.yaml", "invalid config").parent
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(sys, "executable", str(executable))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(embedded.parent), raising=False)
    monkeypatch.delenv("COGLINK_CONFIG", raising=False)
    monkeypatch.setattr(entry, "install_bundled_ca", lambda **kwargs: None)
    return executable, embedded


def test_version_reports_only_embedded_hash(frozen_edge, capsys) -> None:
    executable, embedded = frozen_edge
    digest = hashlib.sha256(embedded.read_bytes()).hexdigest()[:12]
    for external in (False, True):
        if external:
            _write(executable.with_name("edge.yaml"), "invalid config")
        with pytest.raises(SystemExit) as result:
            entry.main(["--version"])
        assert result.value.code == 0
        captured = capsys.readouterr()
        assert captured.out.strip() == coglink.__version__
        assert captured.err.strip() == f"config_sha256={digest}"


@pytest.mark.parametrize("use_external", [False, True])
def test_enroll_selects_token_next_to_copied_executable(
    frozen_edge, tmp_path: Path, monkeypatch, use_external: bool
) -> None:
    executable, _ = frozen_edge
    if use_external:
        _write(executable.with_name("edge.yaml"), "stale config")
        copied = tmp_path / "copied" / executable.name
        _write(copied.with_name("edge.yaml"), CONFIG.replace(TOKEN, EXTERNAL_TOKEN))
        copied.write_bytes(executable.read_bytes())
        monkeypatch.setattr(sys, "executable", str(copied))
        executable = copied

    def register(request: httpx.Request) -> httpx.Response:
        expected_token = EXTERNAL_TOKEN if use_external else TOKEN
        assert json.loads(request.content)["edge_token"] == expected_token
        return httpx.Response(
            201,
            json={
                "device_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
                "device_code": "123456",
                "device_secret": "test-device-secret",
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(register))
    monkeypatch.setattr(commands.httpx, "Client", lambda **kwargs: client)
    assert entry.main(["enroll"]) == 0
    assert (executable.parent / "state" / "device.json").is_file()


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        (CONFIG.replace(TOKEN, "invalid-token").encode(), "tokens.edge_token"),
        (b"tokens: [", "path"),
        (b"\xff", "path"),
    ],
)
def test_invalid_external_config_does_not_fall_back(frozen_edge, capsys, payload, field) -> None:
    executable, _ = frozen_edge
    external = executable.with_name("edge.yaml")
    external.write_bytes(payload)
    assert entry.main(["enroll"]) == 2
    error = capsys.readouterr().err
    assert str(external) in error
    assert f"{field}:" in error
    assert "invalid-token" not in error


def test_embedded_placeholder_requires_deployment_config(frozen_edge, capsys) -> None:
    executable, embedded = frozen_edge
    _write(embedded, CONFIG.replace(TOKEN, EDGE_TOKEN_PLACEHOLDER))
    assert entry.main(["run"]) == 2
    assert f"请在 {executable.with_name('edge.yaml')} 填入真实注册令牌" in capsys.readouterr().err


def test_missing_both_configs_fails(frozen_edge, capsys) -> None:
    executable, embedded = frozen_edge
    embedded.unlink()
    assert entry.main(["run"]) == 2
    assert str(executable.with_name("edge.yaml")) in capsys.readouterr().err


def test_launcher_run_enrolls_only_without_identity(frozen_edge, monkeypatch) -> None:
    executable, _ = frozen_edge
    _write(executable.with_name("edge.yaml"))
    device = executable.parent / "state" / "device.json"
    attempts = []

    def enroll(config, **kwargs):
        attempts.append(config.tokens.edge_token.get_secret_value())
        _write(device, '{"device_id":"test-device","device_secret":"test-secret"}')
        return 0

    async def run(config):
        assert entry.agent_credentials(config) == ("test-device", "test-secret")

    monkeypatch.setattr(entry, "enroll_command", enroll)
    monkeypatch.setattr(entry, "run_forever", run)
    monkeypatch.setattr(entry, "configure_logging", lambda **kwargs: None)
    for _ in range(2):
        assert entry.main(["run", "--no-gui", "--enroll-if-needed"]) == 0
    assert attempts == [TOKEN]
