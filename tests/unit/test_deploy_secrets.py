"""R20：部署期凭据生成脚本 `ops/docker/center/gen-secrets.sh`。

它只做一件事：生成 client id / client token / edge 登记令牌，写进三份 yaml。
本文件在 Linux/macOS 上直接跑真实 bash 脚本（不 mock），断言「生成 + 写回 + 保留注释」。
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from coglink.common.config import load_center_config, load_client_config, load_edge_config

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "ops" / "docker" / "center" / "gen-secrets.sh"
CENTER_EXAMPLE = ROOT / "ops" / "docker" / "center" / "center.yaml.example"
CLIENT_YAML = ROOT / "ops" / "packaging" / "client.yaml"
ADMIN_USER = "admin"
ADMIN_PASSWORD = "unit-test" + "-admin-password"

#: 构建期 `ops/packaging/edge.yaml` 被 gitignore，clean clone 里不存在；
#: 这里给出同形的自包含夹具，脚本的写回行为不依赖本机构建配置。
EDGE_TOKEN = "edge_enroll-" + "0" * 32
EDGE_YAML = f"""\
# CogLink edge 测试夹具
version: 1
agent:
  name: "edge-01"
  state_dir: "/tmp/coglink-edge"
center:
  ws_url: "wss://coglink.example.com/ws/v1/edge"
  enroll_url: "https://coglink.example.com/api/v1/edge/enroll"
tokens:
  # 保留注释：gen-secrets.sh 只替换值，不抹掉现场说明。
  edge_token: "{EDGE_TOKEN}"
logging:
  level: "info"
  dir: "/tmp/coglink-edge-log"
"""

pytestmark = pytest.mark.skipif(
    sys.platform.startswith("win") or shutil.which("bash") is None,
    reason="gen-secrets.sh 是部署机（Linux）脚本",
)


def _stage(tmp_path: Path) -> tuple[Path, Path, Path]:
    center = tmp_path / "center.yaml"
    shutil.copy2(CENTER_EXAMPLE, center)
    client = tmp_path / "client.yaml"
    shutil.copy2(CLIENT_YAML, client)
    edge = tmp_path / "edge.yaml"
    edge.write_text(EDGE_YAML, encoding="utf-8")
    return center, client, edge


def _run(center: Path, client: Path | None, edge: Path | None) -> dict[str, str]:
    out = _execute(center, client, edge, "--json")
    return dict(json.loads(out.stdout))


def _execute(
    center: Path, client: Path | None, edge: Path | None, *extra: str
) -> subprocess.CompletedProcess[str]:
    argv = ["bash", str(SCRIPT), "--center-yaml", str(center)]
    if client is not None:
        argv += ["--client-yaml", str(client)]
    if edge is not None:
        argv += ["--edge-yaml", str(edge)]
    argv.extend(extra)
    return subprocess.run(argv, check=True, capture_output=True, text=True, env=os.environ)


def _credentials(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if separator:
            values[key] = value
    return values


def _contains_all(output: str, values: tuple[str, ...]) -> bool:
    return all(value in output for value in values)


def _contains_none(output: str, values: tuple[str, ...]) -> bool:
    return all(value not in output for value in values)


def test_generates_and_writes_all_three(tmp_path: Path) -> None:
    center, client, edge = _stage(tmp_path)

    payload = _run(center, client, edge)

    assert payload["client_id"].startswith("01")
    assert len(payload["client_id"]) == 26
    assert payload["client_token"].startswith("client-")
    assert payload["edge_token"].startswith("edge_enroll-")

    center_cfg = load_center_config(center)
    client_cfg = load_client_config(client)
    edge_cfg = load_edge_config(edge)
    assert center_cfg.tokens is not None
    assert center_cfg.tokens.client_id == payload["client_id"]
    assert center_cfg.tokens.client == payload["client_token"]
    assert center_cfg.tokens.edge_enroll == payload["edge_token"]
    assert client_cfg.client.id == payload["client_id"]
    assert client_cfg.knowledge.node_id == payload["client_id"]
    assert client_cfg.credentials.token is not None
    assert client_cfg.credentials.token.get_secret_value() == payload["client_token"]
    assert edge_cfg.tokens is not None
    assert edge_cfg.tokens.edge_token.get_secret_value() == payload["edge_token"]


def test_atomic_rewrite_preserves_file_modes(tmp_path: Path) -> None:
    center, client, edge = _stage(tmp_path)
    for path in (center, client, edge):
        path.chmod(0o640)

    _run(center, client, edge)

    for path in (center, client, edge):
        assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_rerun_rotates_and_keeps_comments(tmp_path: Path) -> None:
    center, client, edge = _stage(tmp_path)
    head_before = client.read_text(encoding="utf-8").splitlines()[0]
    center.write_text(
        center.read_text(encoding="utf-8").replace("tokens:\n", "tokens:\n  # client_id: custom\n"),
        encoding="utf-8",
    )

    first = _run(center, client, edge)
    second = _run(center, client, edge)

    assert first["client_id"] != second["client_id"]
    assert first["client_token"] != second["client_token"]
    assert first["edge_token"] != second["edge_token"]
    # 注释是现场操作说明，不能被生成抹掉；也不能重复插入同名键
    assert client.read_text(encoding="utf-8").splitlines()[0] == head_before
    text = center.read_text(encoding="utf-8")
    assert text.count("client_id:") == 2  # 一行注释示例 + 一行真值
    assert text.count('  edge_enroll: "') == 1


def test_missing_client_or_edge_yaml_is_not_fatal(tmp_path: Path) -> None:
    center, _, _ = _stage(tmp_path)

    payload = _run(center, None, None)

    cfg = load_center_config(center)
    assert cfg.tokens is not None
    assert cfg.tokens.client_id == payload["client_id"]


def test_default_output_hides_generated_secrets(tmp_path: Path) -> None:
    center, client, edge = _stage(tmp_path)
    data = tmp_path / "data"

    result = _execute(
        center,
        client,
        edge,
        "--data-dir",
        str(data),
        "--admin-user",
        ADMIN_USER,
        "--admin-password",
        ADMIN_PASSWORD,
    )

    values = _credentials(data / "credentials.txt")
    assert {"client_id", "client_token", "edge_enroll_token", "admin_password"} <= set(values)
    secrets = (
        values["client_token"],
        values["edge_enroll_token"],
        values["admin_password"],
    )
    hidden = _contains_none(result.stdout, secrets)
    assert hidden, "default stdout must not include generated secrets"
    assert _contains_all(result.stdout, (values["client_id"], str(data / "credentials.txt")))


def test_show_secrets_prints_values_explicitly(tmp_path: Path) -> None:
    center, client, edge = _stage(tmp_path)
    data = tmp_path / "data"

    result = _execute(
        center,
        client,
        edge,
        "--show-secrets",
        "--data-dir",
        str(data),
        "--admin-user",
        ADMIN_USER,
        "--admin-password",
        ADMIN_PASSWORD,
    )

    values = _credentials(data / "credentials.txt")
    secrets = (
        values["client_token"],
        values["edge_enroll_token"],
        values["admin_password"],
    )
    shown = _contains_all(result.stdout, secrets)
    assert shown, "--show-secrets must print generated secrets"


def test_credentials_file_is_private_and_complete(tmp_path: Path) -> None:
    center, client, edge = _stage(tmp_path)
    data = tmp_path / "data"

    argv = [
        "bash",
        str(SCRIPT),
        "--center-yaml",
        str(center),
        "--client-yaml",
        str(client),
        "--edge-yaml",
        str(edge),
        "--data-dir",
        str(data),
        "--admin-user",
        "admin",
        "--admin-password",
        "Corerain@coglink2026",
        "--json",
    ]
    subprocess.run(argv, check=True, capture_output=True, text=True)

    cred = data / "credentials.txt"
    text = cred.read_text(encoding="utf-8")
    assert oct(cred.stat().st_mode & 0o777) == "0o600"
    assert "admin_user=admin" in text
    assert "admin_password=Corerain@coglink2026" in text
    assert "client_token=client-" in text
    assert "edge_enroll_token=edge_enroll-" in text
