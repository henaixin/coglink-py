"""冻结产物内嵌配置、版本指纹与登记行为。"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
from pathlib import Path

import httpx
import pytest

import coglink
from coglink.common.config import EDGE_TOKEN_PLACEHOLDER
from coglink.edge import __main__ as entry
from coglink.edge import bundled, commands

TOKEN = "edge_enroll-" + "0123456789abcdef" * 2
EXTERNAL_TOKEN = "edge_enroll-" + "a" * 32
CONFIG = f"""version: 1
agent:
  name: "edge-01"
  state_dir: "/tmp/coglink-edge"
center:
  ws_url: "wss://edge.example.invalid/ws/v1/edge"
  enroll_url: "https://edge.example.invalid/api/v1/edge/enroll"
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
    _set_embedded(monkeypatch, CONFIG.encode())
    monkeypatch.delenv("COGLINK_CONFIG", raising=False)
    monkeypatch.delenv("COGLINK_EDGE_CONFIG", raising=False)
    monkeypatch.setattr(entry, "install_bundled_ca", lambda: None)
    return executable, embedded


def _set_embedded(monkeypatch, data: bytes) -> None:
    encoded = base64.b64encode(data).decode()
    monkeypatch.setattr(bundled, "EMBEDDED_CONFIG", ("", "", "", "", encoded))


def test_version_reports_only_embedded_hash(frozen_edge, monkeypatch, capsys) -> None:
    executable, embedded = frozen_edge
    digest = hashlib.sha256(embedded.read_bytes()).hexdigest()[:12]
    for external in (False, True):
        if external:
            override = _write(executable.with_name("edge.yaml"), "invalid config")
            monkeypatch.setenv("COGLINK_EDGE_CONFIG", str(override))
        with pytest.raises(SystemExit) as result:
            entry.main(["--version"])
        assert result.value.code == 0
        captured = capsys.readouterr()
        assert captured.out.strip() == coglink.__version__
        assert captured.err.strip() == f"config_sha256={digest}"


@pytest.mark.parametrize("use_external", [False, True])
def test_enroll_ignores_external_yaml_next_to_copied_executable(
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
        assert json.loads(request.content)["edge_token"] == TOKEN
        return httpx.Response(
            201,
            json={
                "device_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
                "device_code": "123456",
                "device_secret": "test-device-secret",
            },
        )

    monkeypatch.setenv("COGLINK_CONFIG", str(executable.with_name("edge.yaml")))
    monkeypatch.setenv("COGLINK__TOKENS__EDGE_TOKEN", EXTERNAL_TOKEN)
    monkeypatch.setattr(entry, "load_edge_config", lambda *a: pytest.fail("external file read"))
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
def test_invalid_embedded_config_is_redacted(frozen_edge, monkeypatch, capsys, payload, field):
    _set_embedded(monkeypatch, payload)
    assert entry.main(["enroll"]) == 2
    error = capsys.readouterr().err
    assert "内嵌 Edge 配置" in error
    assert f"{field}:" in error
    assert "invalid-token" not in error


def test_embedded_placeholder_is_rejected(frozen_edge, monkeypatch, capsys) -> None:
    _set_embedded(monkeypatch, CONFIG.replace(TOKEN, EDGE_TOKEN_PLACEHOLDER).encode())
    assert entry.main(["run"]) == 2
    assert "配置需要有效的注册令牌" in capsys.readouterr().err


def test_missing_constant_does_not_fall_back_to_disk(frozen_edge, monkeypatch, capsys) -> None:
    executable, _ = frozen_edge
    _write(executable.with_name("edge.yaml"))
    monkeypatch.setattr(bundled, "EMBEDDED_CONFIG", None)
    assert entry.main(["run"]) == 2
    assert "缺少内嵌配置" in capsys.readouterr().err


@pytest.fixture
def started_configs(monkeypatch):
    received = []

    def run_headless(config):
        received.append(config)
        return 0

    monkeypatch.setattr(entry.os.path, "lexists", lambda path: True)
    monkeypatch.setattr(entry, "configure_logging", lambda **kwargs: None)
    monkeypatch.setattr(entry, "_run_headless", run_headless)
    return received


def test_run_starts_with_embedded_config_next_to_invalid_yaml(frozen_edge, started_configs):
    executable, _ = frozen_edge
    _write(executable.with_name("edge.yaml"), "tokens: [")
    assert entry.main(["run"]) == 0
    assert [config.agent.name for config in started_configs] == ["edge-01"]


def test_run_does_not_report_implicit_yaml_path(frozen_edge, started_configs, capsys):
    executable, _ = frozen_edge
    external = _write(executable.with_name("edge.yaml"), "tokens: [")
    assert entry.main(["run"]) == 0
    assert str(external) not in capsys.readouterr().err


def test_explicit_config_replaces_embedded_config(frozen_edge, started_configs):
    executable, _ = frozen_edge
    override = _write(executable.with_name("override.yaml"), CONFIG.split("tokens:")[0])
    assert entry.main(["run", "--config", str(override)]) == 0
    (config,) = started_configs
    assert config.tokens is None


def test_edge_config_env_works_without_embedded_config_and_yields_to_cli(
    frozen_edge, started_configs, monkeypatch,
):
    executable, _ = frozen_edge
    monkeypatch.setattr(bundled, "EMBEDDED_CONFIG", None)
    override = _write(executable.with_name("env.yaml"), CONFIG.replace("edge-01", "from-env"))
    explicit = _write(executable.with_name("cli.yaml"), CONFIG.replace("edge-01", "from-cli"))
    monkeypatch.setenv("COGLINK_EDGE_CONFIG", str(override))
    assert entry.main(["run"]) == 0
    assert entry.main(["run", "--config", str(explicit)]) == 0
    assert [config.agent.name for config in started_configs] == ["from-env", "from-cli"]


def test_invalid_explicit_config_fails_without_using_embedded(frozen_edge, started_configs, capsys):
    executable, _ = frozen_edge
    override = _write(executable.with_name("override.yaml"), "tokens: [")
    assert entry.main(["run", "--config", str(override)]) == 2
    assert str(override) in capsys.readouterr().err
    assert not started_configs


@pytest.mark.parametrize("override", [False, True])
def test_first_run_enrolls_with_embedded_token_and_reuses_device(
    frozen_edge, monkeypatch, capsys, override,
):
    executable, _ = frozen_edge
    _write(executable.with_name("edge.yaml"), "invalid implicit configuration")
    state_dir = executable.parent / "custom-state"
    log_dir = state_dir / "logs"
    args = ["run", "--no-gui", "--state-dir", str(state_dir)]
    if override:
        settings = CONFIG.replace(TOKEN, EXTERNAL_TOKEN).replace("/tmp/log", str(log_dir))
        external = _write(executable.with_name("override.yaml"), settings)
        args.extend(["--config", str(external)])

    events = []

    def post(self, url, *, json):
        events.append("enroll")
        assert url == "https://edge.example.invalid/api/v1/edge/enroll"
        assert json["edge_token"] == TOKEN
        return httpx.Response(201, json={
            "device_id": "dev-fixture", "device_code": "TEST-CODE", "device_secret": "fixture",
        })

    async def serve(config, **kwargs):
        events.append("connect")
        assert config.center.ws_url == "wss://edge.example.invalid/ws/v1/edge"
        assert entry.agent_credentials(config) == ("dev-fixture", "fixture")
        raise ConnectionRefusedError("unreachable")

    monkeypatch.setattr(httpx.Client, "post", post)
    monkeypatch.setattr(entry, "serve_once", serve)
    assert not state_dir.exists()
    assert entry.main(args) == 1
    device_file = state_dir / "device.json"
    assert device_file.stat().st_mode & 0o777 == 0o600
    identity = device_file.read_bytes()
    assert entry.main(args) == 1
    assert device_file.read_bytes() == identity
    assert events == ["enroll", "connect", "connect"]
    log = (log_dir if override else executable.parent / "logs") / "edge.log"
    output = log.read_text(encoding="utf-8") + capsys.readouterr().err
    assert output.count("首次启动自动登记成功") == 1
    assert output.count("edge 首次连接失败") == 2
    assert TOKEN not in output and EXTERNAL_TOKEN not in output


@pytest.mark.parametrize("source", ["cli", "env"])
@pytest.mark.parametrize("change", ["ws_url", "enroll_url", "tls_verify"])
def test_first_run_blocks_mismatched_center(frozen_edge, monkeypatch, capsys, source, change):
    executable, _ = frozen_edge
    state_dir = executable.parent / "state"
    settings = CONFIG.replace("/tmp/log", str(state_dir / "logs"))
    if change == "ws_url":
        settings = settings.replace("wss://edge.example.invalid", "wss://other.example.invalid")
    elif change == "enroll_url":
        settings = settings.replace("https://edge.example.invalid", "https://other.example.invalid")
    else:
        settings = settings.replace("center:\n", "center:\n  tls_verify: false\n")
    override = _write(executable.with_name("override.yaml"), settings)
    args = ["run", "--no-gui", "--state-dir", str(state_dir)]
    if source == "cli":
        args.extend(["--config", str(override)])
    else:
        monkeypatch.setenv("COGLINK_EDGE_CONFIG", str(override))

    def unexpected(*args, **kwargs):
        pytest.fail("配置的中心不一致时不得登记或连接")

    monkeypatch.setattr(httpx.Client, "post", unexpected)
    monkeypatch.setattr(entry.websockets, "connect", unexpected)
    assert entry.main(args) == 3
    assert not state_dir.exists()
    output = capsys.readouterr().err
    assert "与内嵌配置不一致" in output and "coglink-edge enroll" in output


@pytest.mark.parametrize("contents", [None, b"", b"\xff\x00tampered"], ids=[
    "missing", "empty", "tampered",
])
def test_run_reports_bad_state_without_enrolling(frozen_edge, monkeypatch, capsys, contents):
    executable, _ = frozen_edge
    state_dir = executable.parent / "state"
    state_dir.mkdir()
    if contents is not None:
        (state_dir / "device.json").write_bytes(contents)

    def unexpected(*args, **kwargs):
        pytest.fail("已有状态目录时不得登记或尝试连接")

    monkeypatch.setattr(httpx.Client, "post", unexpected)
    monkeypatch.setattr(entry.websockets, "connect", unexpected)
    assert entry.main(["run"]) == 3
    output = capsys.readouterr().err
    assert "device.json" in output and "coglink-edge enroll" in output
    assert "Traceback" not in output


def test_failed_auto_enrollment_is_attempted_once_and_keeps_state(
    frozen_edge, monkeypatch, capsys,
):
    executable, _ = frozen_edge
    attempts = []

    def post(self, url, *, json):
        attempts.append(url)
        return httpx.Response(401, json={"error": {"message": TOKEN, "code": TOKEN}})

    monkeypatch.setattr(httpx.Client, "post", post)
    args = ["run", "--no-gui"]
    assert entry.main(args) == 3
    state_dir = executable.parent / "state"
    assert state_dir.is_dir() and not (state_dir / "device.json").exists()
    assert entry.main(args) == 3
    assert len(attempts) == 1
    output = capsys.readouterr().err + (executable.parent / "logs" / "edge.log").read_text()
    assert "自动登记失败" in output and "缺少 device.json" in output
    assert TOKEN not in output

    assert entry.main(["enroll", "--json"]) == 1
    assert TOKEN not in capsys.readouterr().out
    assert len(attempts) == 2
