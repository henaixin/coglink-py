"""P7-04：配置里的相对路径按**配置文件所在目录**解析，而不是进程 CWD。

现场缺陷是 `client.yaml` 写 `workspace: "workspace"`，Agent 的工作目录不固定，
于是安装时建好的 `~/.coglink-client/workspace` 用不上。这里用「切到别的目录再加载」
复现：相对路径必须落在配置文件旁边；绝对路径保持不变。
"""

from __future__ import annotations

import textwrap
from pathlib import Path

from coglink.common.config import load_client_config, load_edge_config


def _write(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


CLIENT = """\
version: 1
client:
  id: "client-home"
  name: "lab"
center:
  ws_url: "wss://center.example/ws/v1/client"
  api_url: "https://center.example/api/v1"
credentials:
  token_store: "inline"
  token: "token"
knowledge:
  node_id: "client-home"
  workspace: "{workspace}"
  state_dir: "{state_dir}"
logging:
  file: "{log_file}"
"""

EDGE = """\
version: 1
agent:
  name: "edge-01"
  state_dir: "{state_dir}"
center:
  ws_url: "wss://center.example/ws/v1/edge"
  enroll_url: "https://center.example/api/v1/edge/enroll"
logging:
  dir: "{log_dir}"
"""


def test_client_relative_paths_follow_config_file_not_cwd(tmp_path: Path, monkeypatch) -> None:
    config_dir = tmp_path / "etc" / "coglink"
    elsewhere = tmp_path / "somewhere-else"
    elsewhere.mkdir()
    path = _write(
        config_dir / "client.yaml",
        CLIENT.format(
            workspace="workspace",
            state_dir="state",
            log_file="logs/client.log",
        ),
    )
    monkeypatch.chdir(elsewhere)

    config = load_client_config(path)

    assert Path(config.knowledge.workspace) == config_dir / "workspace"
    assert Path(config.knowledge.state_dir) == config_dir / "state"
    assert Path(config.logging.file) == config_dir / "logs" / "client.log"


def test_client_absolute_paths_are_unchanged(tmp_path: Path, monkeypatch) -> None:
    config_dir = tmp_path / "cfg"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    absolute_ws = tmp_path / "absolute" / "ws"
    absolute_state = tmp_path / "absolute" / "state"
    absolute_log = tmp_path / "absolute" / "client.log"
    path = _write(
        config_dir / "client.yaml",
        CLIENT.format(
            workspace=absolute_ws.as_posix(),
            state_dir=absolute_state.as_posix(),
            log_file=absolute_log.as_posix(),
        ),
    )
    monkeypatch.chdir(elsewhere)

    config = load_client_config(path)

    assert Path(config.knowledge.workspace) == absolute_ws
    assert Path(config.knowledge.state_dir) == absolute_state
    assert Path(config.logging.file) == absolute_log


def test_edge_relative_paths_follow_config_file_not_cwd(tmp_path: Path, monkeypatch) -> None:
    config_dir = tmp_path / "edge-config"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    path = _write(
        config_dir / "edge.yaml",
        EDGE.format(state_dir="state", log_dir="log"),
    )
    monkeypatch.chdir(elsewhere)

    config = load_edge_config(path, env={})

    assert Path(config.agent.state_dir) == config_dir / "state"
    assert Path(config.logging.dir) == config_dir / "log"
