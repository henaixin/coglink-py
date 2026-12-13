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
    _set_embedded(monkeypatch, CONFIG.encode())
    monkeypatch.delenv("COGLINK_CONFIG", raising=False)
    monkeypatch.setattr(entry, "install_bundled_ca", lambda: None)
    return executable, embedded


def _set_embedded(monkeypatch, data: bytes) -> None:
    encoded = base64.b64encode(data).decode()
    monkeypatch.setattr(bundled, "EMBEDDED_CONFIG", ("", "", "", "", encoded))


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


def test_frozen_parser_rejects_explicit_config_path(frozen_edge, capsys):
    with pytest.raises(SystemExit, match="2"):
        entry.main(["run", "--config", "edge.yaml"])
    assert "unrecognized arguments: --config edge.yaml" in capsys.readouterr().err
