"""P5-PKG-04 / B：`coglink-client init --token-file` 的收尾入口。

`client_token` 只能经文件传入，不接受命令行明文；写入 `~/.config/coglink/client.yaml`
（0600），写完后把传入的临时文件删掉（`12` §3.2）。
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = ROOT / "ops" / "examples" / "client.yaml"
TOKEN = "tok-must-not-appear-on-argv"


def run_client(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["HOME"] = str(tmp_path / "home")
    env["PYTHONPATH"] = str(ROOT / "src")
    return subprocess.run(
        [sys.executable, "-m", "coglink.client", *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_init_writes_inline_token_to_client_yaml(tmp_path: Path) -> None:
    home = tmp_path / "home"
    config = home / ".config" / "coglink" / "client.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(SAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    config.chmod(0o644)

    token_file = tmp_path / "token.txt"
    token_file.write_text(TOKEN + "\n", encoding="utf-8")

    result = run_client(tmp_path, "init", "--token-file", str(token_file))
    assert result.returncode == 0, result.stderr

    payload = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert payload["credentials"]["token_store"] == "inline"
    assert payload["credentials"]["token"] == TOKEN
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert not token_file.exists()
    assert TOKEN not in result.stdout + result.stderr


def test_init_creates_config_from_bundled_sample(tmp_path: Path) -> None:
    config = tmp_path / "home" / ".config" / "coglink" / "client.yaml"
    token_file = tmp_path / "token.txt"
    token_file.write_text(TOKEN, encoding="utf-8")

    result = run_client(tmp_path, "init", "--token-file", str(token_file))
    assert result.returncode == 0, result.stderr
    assert config.is_file()
    payload = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert payload["credentials"]["token"] == TOKEN
    assert stat.S_IMODE(config.stat().st_mode) == 0o600


def test_init_rejects_plaintext_token_argument(tmp_path: Path) -> None:
    result = run_client(tmp_path, "init", "--token", TOKEN)
    assert result.returncode != 0
    assert TOKEN not in result.stdout + result.stderr


def test_init_rejects_empty_token_file(tmp_path: Path) -> None:
    token_file = tmp_path / "token.txt"
    token_file.write_text("  \n", encoding="utf-8")
    config = tmp_path / "home" / ".config" / "coglink" / "client.yaml"
    result = run_client(tmp_path, "init", "--token-file", str(token_file))
    assert result.returncode != 0
    assert not config.exists()


def test_init_reports_config_path_as_json(tmp_path: Path) -> None:
    token_file = tmp_path / "token.txt"
    token_file.write_text(TOKEN, encoding="utf-8")
    result = run_client(tmp_path, "init", "--token-file", str(token_file))
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["config"].endswith("client.yaml")
    assert TOKEN not in result.stdout
