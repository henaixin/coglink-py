"""P0-03 配置样例与启动时校验（CFG-001 / CFG-002 / CFG-003 / CFG-005）。

校验口径来自 `11` §2：
- §2 末尾：`COGLINK__SECTION__KEY` 覆盖、secret 不进日志、`extra=forbid`；
- §2.1：控制端 token 链在三处（keyring / file / inline）；
- §2.3：edge 配置出现 `device_id` / `device_secret` / `secret_ref` 即启动失败。
"""

from __future__ import annotations

import logging
import textwrap
from pathlib import Path

import pytest

from coglink.common.config import (
    ClientConfig,
    ConfigError,
    EdgeConfig,
    load_center_config,
    load_client_config,
    load_edge_config,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = REPO_ROOT / "ops" / "examples"

CENTER_OK = """\
version: 1
server:
  public_url: "https://coglink.example.com"
storage:
  admin_db: "{root}/data/admin.db"
  forward_db: "{root}/data/forward.db"
  knowledge_db: "{root}/data/knowledge.db"
  blob_dir: "{root}/data/blobs"
logging:
  dir: "{root}/log"
"""

CLIENT_OK = """\
version: 1
client:
  id: "client-home"
  name: "corerain-laptop"
center:
  ws_url: "wss://coglink.example.com/ws/v1/client"
  api_url: "https://coglink.example.com/api/v1"
credentials:
  token_store: "keyring"
  client_token_ref: "keyring:coglink/client-token"
knowledge:
  node_id: "client-home"
logging:
  file: "{root}/log/client.log"
"""

INLINE_SECRET = "s3cr3t-inline-token-value"
CLIENT_INLINE = CLIENT_OK.replace(
    '  token_store: "keyring"\n  client_token_ref: "keyring:coglink/client-token"',
    f'  token_store: "inline"\n  token: "{INLINE_SECRET}"',
)

EDGE_OK = """\
version: 1
agent:
  name: "edge-01"
  state_dir: "/var/lib/coglink-agent"
center:
  ws_url: "wss://coglink.example.com/ws/v1/edge"
  enroll_url: "https://coglink.example.com/api/v1/edge/enroll"
logging:
  dir: "/var/log/coglink-agent"
"""


def _write(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


def _yaml(tmp_path: Path, body: str = CENTER_OK) -> str:
    return textwrap.dedent(body).format(root=tmp_path.as_posix())


# ---------------------------------------------------------------- CFG-001


def test_cfg_001(tmp_path: Path) -> None:
    """缺少 center 必填配置 → 启动失败，错误指出字段；不产生半初始化数据库。"""
    body = _yaml(
        tmp_path,
        """\
        version: 1
        server:
          public_url: "https://coglink.example.com"
        storage:
          admin_db: "{root}/data/admin.db"
          forward_db: "{root}/data/forward.db"
          blob_dir: "{root}/data/blobs"
        logging:
          dir: "{root}/log"
        """,
    )
    path = _write(tmp_path, "center.yaml", body)

    with pytest.raises(ConfigError) as exc:
        load_center_config(path)

    assert "storage.knowledge_db" in str(exc.value)
    # 校验先于任何 DB 访问：目录与文件都不该被创建。
    assert list(tmp_path.glob("data/**/*")) == []
    assert not (tmp_path / "data").exists()


def test_cfg_001_wrong_type_points_at_field(tmp_path: Path) -> None:
    """类型错误同样指出字段，而不是抛裸 ValidationError。"""
    body = _yaml(tmp_path, CENTER_OK).replace("version: 1", "version: 2")
    path = _write(tmp_path, "center.yaml", body)

    with pytest.raises(ConfigError) as exc:
        load_center_config(path)

    assert "version" in str(exc.value)


# ---------------------------------------------------------------- CFG-002


def test_cfg_002(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """环境变量覆盖生效，且日志不回显 secret。"""
    secret = INLINE_SECRET
    path = _write(tmp_path, "client.yaml", _yaml(tmp_path, CLIENT_INLINE))

    with caplog.at_level(logging.DEBUG):
        cfg = load_client_config(
            path,
            env={"COGLINK__CENTER__WS_URL": "wss://env.example.com/ws/v1/client"},
        )

    assert cfg.center.ws_url == "wss://env.example.com/ws/v1/client"
    assert secret not in caplog.text
    assert secret not in str(cfg.public_view())
    assert "******" in str(cfg.public_view())


def test_cfg_002_unknown_env_section_is_rejected(tmp_path: Path) -> None:
    """未知的覆盖段不得静默忽略（CFG-003 同理）。"""
    path = _write(tmp_path, "client.yaml", _yaml(tmp_path, CLIENT_OK))

    with pytest.raises(ConfigError) as exc:
        load_client_config(path, env={"COGLINK__NOSUCH__KEY": "x"})

    assert "nosuch" in str(exc.value)


def test_cfg_002_malformed_env_name_is_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, "client.yaml", _yaml(tmp_path, CLIENT_OK))

    with pytest.raises(ConfigError) as exc:
        load_client_config(path, env={"COGLINK__LOG_LEVEL": "debug"})

    assert "COGLINK__SECTION__KEY" in str(exc.value)


# ---------------------------------------------------------------- CFG-003


def test_cfg_003_client_unknown_field(tmp_path: Path) -> None:
    body = _yaml(tmp_path, CLIENT_OK) + "tasks:\n  heartbeat_interval_ms: 30000\n  bogus_knob: 1\n"
    path = _write(tmp_path, "client.yaml", body)

    with pytest.raises(ConfigError) as exc:
        load_client_config(path)

    assert "tasks.bogus_knob" in str(exc.value)


def test_cfg_003_edge_unknown_field(tmp_path: Path) -> None:
    body = _yaml(tmp_path, EDGE_OK) + "runtime:\n  fast_lane: 8\n  ghost: true\n"
    path = _write(tmp_path, "edge.yaml", body)

    with pytest.raises(ConfigError) as exc:
        load_edge_config(path)

    assert "runtime.ghost" in str(exc.value)


def test_cfg_003_unknown_top_level_section(tmp_path: Path) -> None:
    body = _yaml(tmp_path, CLIENT_OK) + "sync:\n  auto: true\n"
    path = _write(tmp_path, "client.yaml", body)

    with pytest.raises(ConfigError) as exc:
        load_client_config(path)

    assert "sync" in str(exc.value)


# ---------------------------------------------------------------- CFG-005


@pytest.mark.parametrize("key", ["device_id", "device_secret", "secret_ref"])
def test_cfg_005(tmp_path: Path, key: str) -> None:
    """edge 配置手写身份字段 → 启动失败，提示身份只在 <state_dir>/device.json。"""
    body = _yaml(tmp_path, EDGE_OK) + f'{key}: "whatever"\n'
    path = _write(tmp_path, "edge.yaml", body)

    with pytest.raises(ConfigError) as exc:
        load_edge_config(path)

    message = str(exc.value)
    assert key in message
    assert "device.json" in message


def test_cfg_005_nested_identity_field(tmp_path: Path) -> None:
    """嵌在任何段里也要拦住，不能只查顶层。"""
    body = _yaml(tmp_path, EDGE_OK).replace(
        'enroll_url: "https://coglink.example.com/api/v1/edge/enroll"',
        'enroll_url: "https://coglink.example.com/api/v1/edge/enroll"\n  device_secret: "x"',
    )
    path = _write(tmp_path, "edge.yaml", body)

    with pytest.raises(ConfigError) as exc:
        load_edge_config(path)

    assert "center.device_secret" in str(exc.value)


# ------------------------------------------------- 旧字段门禁（11 §2.1）

#: `11` §2.1「旧字段门禁」点名的四个字段，是旧版残留，必须定向报错。
LEGACY_CREDENTIAL_KEYS = [
    "client_secret_ref",
    "node_token_ref",
    "manage_token_ref",
    "management_token",
]


@pytest.mark.parametrize("key", LEGACY_CREDENTIAL_KEYS)
def test_cfg_legacy_credential_fields_fail_with_targeted_hint(tmp_path: Path, key: str) -> None:
    """`11` §2.1：出现旧凭据字段 → 启动失败，且提示必须是「已合并为 client_token」。

    只靠 `extra=forbid` 也能拦住，但用户看到的会是「未知字段、可能拼错了」——
    真正的原因是凭据模型换了，必须让他知道去重跑 `coglink-client init`。
    """
    body = _yaml(tmp_path, CLIENT_OK) + f'{key}: "legacy-value"\n'
    path = _write(tmp_path, "client.yaml", body)

    with pytest.raises(ConfigError) as exc:
        load_client_config(path)

    message = str(exc.value)
    assert key in message, message
    assert "client_token" in message, "必须指向新字段，而不是只说「未知字段」"
    assert "coglink-client init --token-file" in message


@pytest.mark.parametrize("key", LEGACY_CREDENTIAL_KEYS)
def test_cfg_legacy_credential_fields_detected_inside_sections(tmp_path: Path, key: str) -> None:
    """嵌在 `credentials:` 段里同样要拦住（旧配置的真实形状）。"""
    body = _yaml(tmp_path, CLIENT_OK).replace(
        '  client_token_ref: "keyring:coglink/client-token"',
        f'  client_token_ref: "keyring:coglink/client-token"\n  {key}: "legacy-value"',
    )
    path = _write(tmp_path, "client.yaml", body)

    with pytest.raises(ConfigError) as exc:
        load_client_config(path)

    assert f"credentials.{key}" in str(exc.value)


# ------------------------------------------------- 样例文件与基本健壮性


@pytest.mark.parametrize("filename", ["client.yaml", "center.yaml", "agent.yaml"])
def test_examples_load(filename: str) -> None:
    """`ops/examples/` 里的三份样例必须与模型一致（样例即文档）。"""
    path = EXAMPLES / filename
    assert path.is_file(), f"缺少配置样例 {path}"

    if filename == "center.yaml":
        cfg = load_center_config(path)
        assert cfg.server.port == 8080
        assert cfg.edge.eviction == "evict_oldest"
    elif filename == "client.yaml":
        cfg = load_client_config(path)
        assert cfg.credentials.token_store == "keyring"
        assert cfg.knowledge.ignore_file == ".coglinkignore"
    else:
        cfg = load_edge_config(path, env={})
        assert cfg.runtime.fast_lane == 8
        assert cfg.agent.state_dir.endswith("coglink-agent")


def test_missing_file_raises_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as exc:
        load_client_config(tmp_path / "nope.yaml")
    assert "nope.yaml" in str(exc.value)


def test_non_mapping_document_raises_config_error(tmp_path: Path) -> None:
    path = _write(tmp_path, "client.yaml", "- a\n- b\n")
    with pytest.raises(ConfigError) as exc:
        load_client_config(path)
    assert "对象" in str(exc.value)


def test_models_are_forbid_and_typed() -> None:
    """模型本身 extra=forbid；三端模型互不复用。"""
    assert ClientConfig.model_config["extra"] == "forbid"
    assert EdgeConfig.model_config["extra"] == "forbid"


# ------------------------------------------------------ 失败路径（09 §七.8）


def test_ws_url_scheme_must_be_ws(tmp_path: Path) -> None:
    body = _yaml(tmp_path, CLIENT_OK).replace(
        'ws_url: "wss://coglink.example.com/ws/v1/client"',
        'ws_url: "https://coglink.example.com/ws/v1/client"',
    )
    path = _write(tmp_path, "client.yaml", body)

    with pytest.raises(ConfigError) as exc:
        load_client_config(path)

    assert "center.ws_url" in str(exc.value)
    assert "ws | wss" in str(exc.value)


def test_url_requires_host(tmp_path: Path) -> None:
    body = _yaml(tmp_path, CLIENT_OK).replace(
        'api_url: "https://coglink.example.com/api/v1"', 'api_url: "https:///api/v1"'
    )
    path = _write(tmp_path, "client.yaml", body)

    with pytest.raises(ConfigError) as exc:
        load_client_config(path)

    assert "缺少主机名" in str(exc.value)


@pytest.mark.parametrize(
    ("filename", "base", "anchor", "loader"),
    [
        (
            "client.yaml",
            CLIENT_OK,
            '  api_url: "https://coglink.example.com/api/v1"',
            load_client_config,
        ),
        (
            "agent.yaml",
            EDGE_OK,
            '  enroll_url: "https://coglink.example.com/api/v1/edge/enroll"',
            load_edge_config,
        ),
    ],
)
def test_reconnect_window_must_be_ordered(
    tmp_path: Path, filename: str, base: str, anchor: str, loader: object
) -> None:
    body = _yaml(tmp_path, base).replace(
        anchor, f"{anchor}\n  reconnect_min_ms: 90000\n  reconnect_max_ms: 1000"
    )
    path = _write(tmp_path, filename, body)

    assert callable(loader)
    with pytest.raises(ConfigError) as exc:
        loader(path)

    assert "reconnect_min_ms" in str(exc.value)


def test_keyring_store_requires_ref(tmp_path: Path) -> None:
    body = _yaml(tmp_path, CLIENT_OK).replace(
        '  client_token_ref: "keyring:coglink/client-token"\n', ""
    )
    path = _write(tmp_path, "client.yaml", body)

    with pytest.raises(ConfigError) as exc:
        load_client_config(path)

    assert "client_token_ref" in str(exc.value)


def test_inline_store_requires_token(tmp_path: Path) -> None:
    body = _yaml(tmp_path, CLIENT_OK).replace('token_store: "keyring"', 'token_store: "inline"')
    path = _write(tmp_path, "client.yaml", body)

    with pytest.raises(ConfigError) as exc:
        load_client_config(path)

    assert "credentials.token_store=inline" in str(exc.value)


def test_client_id_and_knowledge_node_id_must_match(tmp_path: Path) -> None:
    """`knowledge.node_id` 与 `client.id` 不是同一条身份时，启动前就失败。

    两者写的是同一个 `principal(role=client).entity_id`：WS 注册用 `client.id`，
    node-scoped 同步端点用 `knowledge.node_id` 反查。放过去会让 token 看起来有效，
    但 `/kb/nodes/{id}/status|applied`、`POST /kb/submissions` 全部 401。
    """
    body = _yaml(tmp_path, CLIENT_OK).replace('node_id: "client-home"', 'node_id: "node-home"')
    path = _write(tmp_path, "client.yaml", body)

    with pytest.raises(ConfigError) as exc:
        load_client_config(path)

    message = str(exc.value)
    assert "knowledge.node_id" in message
    assert "client.id" in message
    assert "client-home" in message
    assert "node-home" in message


def test_client_startup_exits_when_identity_is_mismatched(tmp_path: Path) -> None:
    """走 `coglink-client mcp` 的入口：配置不一致时进程启动失败（退出码 2）。"""
    from coglink.client.__main__ import main

    body = _yaml(tmp_path, CLIENT_OK).replace('node_id: "client-home"', 'node_id: "node-home"')
    path = _write(tmp_path, "client.yaml", body)

    assert main(["mcp", "--config", str(path)]) == 2


def test_env_override_breaking_identity_alignment_fails(tmp_path: Path) -> None:
    """env 层只改 `client.id`、文件层的 `node_id` 没跟着变，同样启动失败。"""
    path = _write(tmp_path, "client.yaml", _yaml(tmp_path, CLIENT_OK))

    with pytest.raises(ConfigError) as exc:
        load_client_config(path, env={"COGLINK__CLIENT__ID": "client-renamed"})

    message = str(exc.value)
    assert "knowledge.node_id" in message
    assert "client-renamed" in message
    assert "client-home" in message


def test_center_three_databases_must_differ(tmp_path: Path) -> None:
    body = _yaml(tmp_path, CENTER_OK).replace(
        f'knowledge_db: "{tmp_path.as_posix()}/data/knowledge.db"',
        f'knowledge_db: "{tmp_path.as_posix()}/data/admin.db"',
    )
    path = _write(tmp_path, "center.yaml", body)

    with pytest.raises(ConfigError) as exc:
        load_center_config(path)

    assert "storage" in str(exc.value)


def test_invalid_yaml_is_reported(tmp_path: Path) -> None:
    path = _write(tmp_path, "client.yaml", "version: 1\n  bad indent: [\n")
    with pytest.raises(ConfigError) as exc:
        load_client_config(path)
    assert "YAML" in str(exc.value)


def test_empty_file_is_reported(tmp_path: Path) -> None:
    path = _write(tmp_path, "client.yaml", "")
    with pytest.raises(ConfigError) as exc:
        load_client_config(path)
    assert "空配置" in str(exc.value)


def test_env_override_refuses_non_mapping_section(tmp_path: Path) -> None:
    body = _yaml(tmp_path, CLIENT_OK).replace(
        'client:\n  id: "client-home"\n  name: "corerain-laptop"', 'client: "oops"'
    )
    path = _write(tmp_path, "client.yaml", body)

    with pytest.raises(ConfigError) as exc:
        load_client_config(path, env={"COGLINK__CLIENT__ID": "x"})

    assert "client" in str(exc.value)


def test_forbidden_key_inside_list_is_caught(tmp_path: Path) -> None:
    body = _yaml(tmp_path, EDGE_OK) + 'extra_hosts:\n  - device_secret: "x"\n'
    path = _write(tmp_path, "edge.yaml", body)

    with pytest.raises(ConfigError) as exc:
        load_edge_config(path)

    assert "device_secret" in str(exc.value)
    assert "device.json" in str(exc.value)


def test_config_error_requires_at_least_one_item() -> None:
    with pytest.raises(ValueError, match="至少需要一条错误"):
        ConfigError([])
