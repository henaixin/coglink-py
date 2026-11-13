"""P1-05：配置分层 默认值 < 文件 < env（`07` P1-05、`11` §2 末段）。

`11` §2 末段只写了「环境变量优先于文件」，没说文件与默认值的关系；
`07` P1-05 的标题是「配置分层：默认值/文件/env」，因此这里把三层定死：

| 层级 | 来源 | 覆盖能力 |
|---|---|---|
| `default` | 模型字段默认值（`11` §2.1/§2.2/§2.3 的取值） | 最弱，被任何一层覆盖 |
| `file` | `client.yaml` / `center.yaml` / `agent.yaml` | 覆盖默认值 |
| `env` | `COGLINK__SECTION__KEY` | 最强 |

用例不只验「值对不对」，还验**值从哪来**：`LoadedConfig.origins` 记录每个字段由哪一层生效。
排障时最常见的争论是「这个 30 秒到底是你配的还是默认的」，没有来源就只能靠猜。
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from coglink.common.config import (
    LAYER_ORDER,
    CenterConfig,
    ClientConfig,
    ConfigError,
    ConfigSource,
    EdgeConfig,
    LoadedConfig,
    field_paths,
    load_center_layers,
    load_client_layers,
    load_edge_layers,
)

CENTER_MIN = """\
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

CLIENT_MIN = """\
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

EDGE_MIN = """\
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

_SAMPLES = {"client": CLIENT_MIN, "center": CENTER_MIN, "edge": EDGE_MIN}

REPO_ROOT = Path(__file__).resolve().parents[2]


def _write(tmp_path: Path, target: str) -> Path:
    body = textwrap.dedent(_SAMPLES[target]).format(root=tmp_path.as_posix())
    path = tmp_path / f"{target}.yaml"
    path.write_text(body, encoding="utf-8")
    return path


# ------------------------------------------------------------- 三层的顺序


def test_layer_order_is_default_then_file_then_env() -> None:
    """顺序是契约的一部分：改动它等于改动所有部署的行为，必须显式。"""
    assert LAYER_ORDER == (ConfigSource.DEFAULT, ConfigSource.FILE, ConfigSource.ENV)
    assert [source.value for source in LAYER_ORDER] == ["default", "file", "env"]


@pytest.mark.parametrize(
    ("target", "field", "default"),
    [
        ("client", "tasks.heartbeat_interval_ms", 30000),
        ("client", "center.tls_verify", True),
        ("center", "edge.max_devices", 0),
        ("center", "tasks.watchdog_interval_seconds", 5),
        ("edge", "runtime.fast_lane", 8),
        ("edge", "upgrade.enabled", True),
    ],
)
def test_defaults_fill_what_the_file_omits(
    tmp_path: Path, target: str, field: str, default: object
) -> None:
    """文件里没写的键回落到模型默认值——这是最低一层，也是唯一能保证「配一半也能启动」的一层。"""
    loaded = _load(target, _write(tmp_path, target), env={})

    section, _, key = field.partition(".")
    assert getattr(getattr(loaded.config, section), key) == default
    assert loaded.origins.origin(field) is ConfigSource.DEFAULT


def test_file_overrides_defaults(tmp_path: Path) -> None:
    path = _write(tmp_path, "center")
    path.write_text(
        path.read_text(encoding="utf-8") + "edge:\n  max_devices: 7\n", encoding="utf-8"
    )

    loaded = load_center_layers(path, env={})

    assert loaded.config.edge.max_devices == 7
    assert loaded.origins.origin("edge.max_devices") is ConfigSource.FILE
    # 同一段里没写的兄弟键仍然是默认值：段级覆盖不会把整段重置成默认。
    assert loaded.config.edge.eviction == "evict_oldest"
    assert loaded.origins.origin("edge.eviction") is ConfigSource.DEFAULT


def test_env_overrides_file(tmp_path: Path) -> None:
    path = _write(tmp_path, "center")
    path.write_text(
        path.read_text(encoding="utf-8") + "edge:\n  max_devices: 7\n", encoding="utf-8"
    )

    loaded = load_center_layers(path, env={"COGLINK__EDGE__MAX_DEVICES": "42"})

    assert loaded.config.edge.max_devices == 42
    assert loaded.origins.origin("edge.max_devices") is ConfigSource.ENV


def test_env_can_supply_a_section_the_file_never_mentions(tmp_path: Path) -> None:
    """容器部署常见形态：镜像里只有必填项，可选段全交给环境变量。"""
    path = _write(tmp_path, "center")

    loaded = load_center_layers(
        path,
        env={
            "COGLINK__EDGE__MAX_DEVICES": "100",
            "COGLINK__EDGE__EVICTION": "reject",
        },
    )

    assert loaded.config.edge.max_devices == 100
    assert loaded.config.edge.eviction == "reject"
    assert loaded.origins.origin("edge.eviction") is ConfigSource.ENV


@pytest.mark.parametrize(
    ("name", "raw", "expected"),
    [
        ("COGLINK__EDGE__MAX_DEVICES", "12", 12),
        ("COGLINK__EDGE__EVICTION", "reject", "reject"),
        ("COGLINK__EDGE__MAX_DEVICES", "0", 0),
    ],
)
def test_env_values_are_coerced_to_the_field_type(
    tmp_path: Path, name: str, raw: str, expected: object
) -> None:
    """环境变量天生是字符串：`"12"` 必须变成 `int` 12，`"reject"` 必须命中 `Literal`。"""
    path = _write(tmp_path, "center")

    loaded = load_center_layers(path, env={name: raw})

    if name.endswith("MAX_DEVICES"):
        assert loaded.config.edge.max_devices == expected
    else:
        assert loaded.config.edge.eviction == expected


def test_boolean_env_is_coerced(tmp_path: Path) -> None:
    """`tls_verify` 是 `bool`：`"false"` 不能被当成真值字符串。"""
    loaded = load_client_layers(
        _write(tmp_path, "client"), env={"COGLINK__CENTER__TLS_VERIFY": "false"}
    )

    assert loaded.config.center.tls_verify is False
    assert loaded.origins.origin("center.tls_verify") is ConfigSource.ENV


def test_env_order_does_not_matter(tmp_path: Path) -> None:
    """环境变量的遍历顺序不能影响结果（`dict` 保序，但 `os.environ` 不保证）。"""
    path = _write(tmp_path, "center")
    first = {"COGLINK__EDGE__MAX_DEVICES": "42", "COGLINK__EDGE__EVICTION_GRACE_HOURS": "6"}
    second = dict(reversed(list(first.items())))

    left = load_center_layers(path, env=first)
    right = load_center_layers(path, env=second)

    assert left.config == right.config
    assert left.origins.as_dict() == right.origins.as_dict()


def test_unknown_env_key_is_still_rejected(tmp_path: Path) -> None:
    """分层不能顺手放宽校验：没定义的键一律启动失败（CFG-003 同理）。"""
    path = _write(tmp_path, "center")

    with pytest.raises(ConfigError) as exc:
        load_center_layers(path, env={"COGLINK__EDGE__NOSUCH": "1"})

    assert "nosuch" in str(exc.value)
    assert "未知字段" in str(exc.value)


def test_missing_required_field_fails_after_layering(tmp_path: Path) -> None:
    """分层不改变 CFG-001：必填项缺失仍然启动失败，且指出字段。"""
    path = _write(tmp_path, "center")
    kept = [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if not line.strip().startswith("blob_dir:")
    ]
    path.write_text("\n".join(kept) + "\n", encoding="utf-8")

    with pytest.raises(ConfigError) as exc:
        load_center_layers(path, env={})

    assert "storage.blob_dir" in str(exc.value)


# ------------------------------------------------------------- 来源（origins）


def test_origins_distinguish_all_three_layers(tmp_path: Path) -> None:
    """同一份配置里三层同时生效：每一层都要能被单独指认。"""
    path = _write(tmp_path, "center")
    path.write_text(
        path.read_text(encoding="utf-8") + "edge:\n  max_devices: 7\n", encoding="utf-8"
    )

    loaded = load_center_layers(
        path, env={"COGLINK__EDGE__EVICTION": "reject", "COGLINK__EDGE__PURGE_BATCH_LIMIT": "50"}
    )

    assert loaded.origins.origin("edge.max_devices") is ConfigSource.FILE
    assert loaded.origins.origin("edge.eviction") is ConfigSource.ENV
    assert loaded.origins.origin("edge.purge_batch_limit") is ConfigSource.ENV
    assert loaded.origins.origin("edge.eviction_grace_hours") is ConfigSource.DEFAULT
    assert loaded.origins.origin("server.public_url") is ConfigSource.FILE


def test_origins_agree_with_the_effective_value(tmp_path: Path) -> None:
    """标成 `env` 的字段，值必须真的来自环境变量：来源与值不能各说各话。

    这条防的是「来源记录与合并逻辑各自实现一遍」——两边一旦分叉，`config show --origins`
    会自信地指向一层，而实际生效的是另一层，比没有来源更糟。
    """
    path = _write(tmp_path, "center")
    path.write_text(
        path.read_text(encoding="utf-8") + "edge:\n  max_devices: 7\n", encoding="utf-8"
    )
    overrides = {"edge.max_devices": "42", "edge.eviction": "reject"}

    loaded = load_center_layers(
        path,
        env={
            "COGLINK__EDGE__MAX_DEVICES": "42",
            "COGLINK__EDGE__EVICTION": "reject",
        },
    )

    for field, raw in overrides.items():
        assert loaded.origins.origin(field) is ConfigSource.ENV
        section, _, key = field.partition(".")
        assert str(getattr(getattr(loaded.config, section), key)) == raw


def test_origins_reject_unknown_field_path(tmp_path: Path) -> None:
    """拼错字段名不能静默返回 `default`——那会让人以为「这个键存在且是默认值」。"""
    loaded = load_center_layers(_write(tmp_path, "center"), env={})

    with pytest.raises(KeyError):
        loaded.origins.origin("edge.max_device")


def test_origins_cover_every_field_of_every_target() -> None:
    """`field_paths` 必须能枚举三个模型的全部叶子字段，否则 `origin()` 会误报未知路径。"""
    for model in (ClientConfig, CenterConfig, EdgeConfig):
        paths = field_paths(model)
        assert paths, f"{model.__name__} 没有枚举出任何字段"
        assert "version" in paths
        assert all("." in path for path in paths - {"version"}), "除 `version` 外都应是 section.key"


def test_as_dict_is_plain_data() -> None:
    """`as_dict()` 给 `config show --origins` 用，必须是可 JSON 序列化的纯数据。"""
    loaded = load_center_layers(REPO_ROOT / "ops" / "examples" / "center.yaml", env={})
    rendered = loaded.origins.as_dict()

    assert isinstance(rendered, dict)
    assert all(isinstance(key, str) for key in rendered)
    assert all(isinstance(value, ConfigSource) for value in rendered.values())


# ------------------------------------------------------- 与既有加载入口的关系


@pytest.mark.parametrize("target", ["client", "center", "edge"])
def test_old_entry_points_return_the_same_config(tmp_path: Path, target: str) -> None:
    """`load_*_config` 是 `load_*_layers().config` 的薄壳：两条路径不能给出不同结果。"""
    from coglink.common.config import (
        load_center_config,
        load_client_config,
        load_edge_config,
    )

    path = _write(tmp_path, target)
    env = {"COGLINK__TASKS__HEARTBEAT_INTERVAL_MS": "45000"} if target == "client" else {}

    layered = _load(target, path, env)
    direct = {
        "client": load_client_config,
        "center": load_center_config,
        "edge": load_edge_config,
    }[target](path, env=env)

    assert layered.config == direct


def test_secret_from_env_is_masked_in_public_view(tmp_path: Path) -> None:
    """env 也能传 secret（`inline` 模式的临时排障）：`public_view()` 仍然只有掩码。"""
    loaded = load_client_layers(
        _write(tmp_path, "client"),
        env={
            "COGLINK__CREDENTIALS__TOKEN_STORE": "inline",
            "COGLINK__CREDENTIALS__TOKEN": "s3cr3t-from-env",
        },
    )

    assert loaded.config.credentials.token is not None
    assert loaded.config.credentials.token.get_secret_value() == "s3cr3t-from-env"
    assert "s3cr3t-from-env" not in str(loaded.config.public_view())
    assert "******" in str(loaded.config.public_view())


def _load(
    target: str, path: Path, env: dict[str, str]
) -> LoadedConfig[ClientConfig] | LoadedConfig[CenterConfig] | LoadedConfig[EdgeConfig]:
    loader = {
        "client": load_client_layers,
        "center": load_center_layers,
        "edge": load_edge_layers,
    }[target]
    return loader(path, env=env)
