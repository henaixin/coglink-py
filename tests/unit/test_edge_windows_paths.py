"""Windows 配置路径映射与冻结 edge 的便携目录。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from coglink.common import config as cfg
from coglink.edge import __main__ as edge
from coglink.edge import gui

EDGE_YAML = """\
version: 1
agent:
  name: "edge-01"
  state_dir: "/var/lib/coglink-edge"
center:
  ws_url: "wss://example.test:10083/ws/v1/edge"
  enroll_url: "https://example.test:10083/api/v1/edge/enroll"
tokens:
  edge_token: "edge_enroll-0123456789abcdef0123456789abcdef"
logging:
  level: "info"
  dir: "/var/log/coglink-edge"
"""


def test_posix_system_path_detection() -> None:
    assert cfg._posix_system_path("/var/lib/coglink-edge")
    assert cfg._posix_system_path("/opt/coglink-edge")
    assert not cfg._posix_system_path("./state")
    assert not cfg._posix_system_path("//server/share")


def test_windows_maps_linux_paths_to_local_app_data(tmp_path: Path) -> None:
    state, logs = cfg._platform_edge_paths(
        "/var/lib/coglink-edge",
        "/var/log/coglink-edge",
        platform="win32",
        local_app_data=str(tmp_path),
    )

    assert state == str(tmp_path / "CogLink" / "edge" / "state")
    assert logs == str(tmp_path / "CogLink" / "edge" / "logs")


def test_windows_keeps_relative_paths(tmp_path: Path) -> None:
    state, logs = cfg._platform_edge_paths(
        "./state", "./logs", platform="win32", local_app_data=str(tmp_path)
    )

    assert (state, logs) == ("./state", "./logs")


def test_linux_paths_untouched() -> None:
    assert cfg._platform_edge_paths(
        "/var/lib/coglink-edge", "/var/log/coglink-edge", platform="linux", local_app_data=None
    ) == ("/var/lib/coglink-edge", "/var/log/coglink-edge")


@pytest.mark.parametrize("paths", [
    ("/var/lib/coglink-edge", "/var/log/coglink-edge"),
    ("./state", "./logs"),
    ("/Users/test/custom/state", "/Users/test/custom/logs"),
])
def test_macos_remaps_only_system_paths(paths: tuple[str, str]) -> None:
    root = Path.home() / "Library" / "Application Support" / "CogLink" / "edge"
    expected = (str(root / "state"), str(root / "logs")) if paths[0].startswith("/var/") else paths
    assert cfg._platform_edge_paths(*paths, platform="darwin", local_app_data=None) == expected


def test_load_on_windows_uses_writable_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    appdata = tmp_path / "appdata"
    monkeypatch.setenv("LOCALAPPDATA", str(appdata))
    monkeypatch.setattr(sys, "platform", "win32")
    path = tmp_path / "edge.yaml"
    path.write_text(EDGE_YAML, encoding="utf-8")

    loaded = cfg.load_edge_layers(path)

    assert loaded.config.agent.state_dir == str(appdata / "CogLink" / "edge" / "state")
    assert loaded.config.logging.dir == str(appdata / "CogLink" / "edge" / "logs")


def test_program_dir_prefers_executable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    executable = tmp_path / "program" / "coglink-edge"
    executable.parent.mkdir()
    executable.touch()
    fallback = tmp_path / "other-edge"
    fallback.touch()
    monkeypatch.setattr(sys, "executable", str(executable))
    monkeypatch.setattr(sys, "argv", [str(fallback)])
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "extract"), raising=False)

    assert edge.program_dir() == executable.resolve().parent


def test_program_dir_follows_executable_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = tmp_path / "program" / "coglink-edge"
    executable.parent.mkdir()
    executable.touch()
    link = tmp_path / "link"
    try:
        link.symlink_to(executable)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        pytest.skip("Windows 测试进程没有创建软链的权限")
    monkeypatch.setattr(sys, "executable", str(link))

    assert edge.program_dir() == executable.resolve().parent


@pytest.mark.parametrize("argv", [[""], [], ["coglink-edge"], ["./missing"], ["./directory"]])
def test_program_dir_rejects_unusable_argv(
    argv: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "coglink-edge").touch()
    (tmp_path / "directory").mkdir()
    monkeypatch.setattr(sys, "executable", "")
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)

    assert edge.program_dir() is None


def test_program_dir_falls_back_to_qualified_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "coglink-edge").touch()
    monkeypatch.setattr(sys, "executable", "")
    monkeypatch.setattr(sys, "argv", ["./coglink-edge"])

    assert edge.program_dir() == tmp_path.resolve()


@pytest.fixture
def portable_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    program = tmp_path.resolve() / "program"
    program.mkdir()
    executable = program / "coglink-edge"
    executable.touch()
    config_path = tmp_path / "edge.yaml"
    config_path.write_text(
        EDGE_YAML.replace("/var/lib/coglink-edge", "./configured-state").replace(
            "/var/log/coglink-edge", "./configured-logs"
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(executable))
    monkeypatch.delenv("COGLINK__AGENT__STATE_DIR", raising=False)
    monkeypatch.delenv("COGLINK__LOGGING__DIR", raising=False)
    return config_path, program


def test_portable_defaults_return_original_without_frozen_runtime_or_program_dir(
    portable_install: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = cfg.load_edge_config(portable_install[0])
    monkeypatch.delattr(sys, "frozen")
    assert edge.apply_portable_defaults(config) is config

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "")
    monkeypatch.setattr(sys, "argv", ["coglink-edge"])
    assert edge.apply_portable_defaults(config) is config


def test_frozen_macos_edge_preserves_loaded_config(
    portable_install: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, _ = portable_install
    config_path.write_text(EDGE_YAML, encoding="utf-8")
    monkeypatch.setattr(sys, "platform", "darwin")
    config = cfg.load_edge_config(config_path)
    assert edge.apply_portable_defaults(config) is config
    assert config.agent.state_dir.endswith("Library/Application Support/CogLink/edge/state")


@pytest.mark.parametrize("platform", ["linux", "win32"])
@pytest.mark.parametrize("existing_state", ["missing", "directory", "identity"])
def test_portable_defaults_use_program_paths_without_creating_directories(
    platform: str,
    existing_state: str,
    portable_install: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, program = portable_install
    monkeypatch.setattr(sys, "platform", platform)
    config = cfg.load_edge_config(config_path)
    old_state = Path(config.agent.state_dir)
    portable_state = program / "state"
    if existing_state != "missing":
        portable_state.mkdir()
    if existing_state == "identity":
        old_state.mkdir()
        (old_state / "device.json").touch()
        (portable_state / "device.json").touch()

    effective = edge.apply_portable_defaults(config)

    assert effective.agent.state_dir == str(portable_state)
    assert effective.logging.dir == str(program / "logs")
    assert config.agent.state_dir == str(config_path.resolve().parent / "configured-state")
    assert config.logging.dir == str(config_path.resolve().parent / "configured-logs")
    assert portable_state.exists() == (existing_state != "missing")
    assert not (program / "logs").exists()


def test_portable_defaults_handle_inaccessible_legacy_directory(
    portable_install: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, program = portable_install
    config = cfg.load_edge_config(config_path)

    def deny_access(path: Path) -> bool:
        assert path == Path(config.agent.state_dir) / "device.json"
        raise PermissionError(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "is_file", deny_access)
        effective = edge.apply_portable_defaults(config)

    assert effective.agent.state_dir == str(program / "state")
    assert effective.logging.dir == str(program / "logs")


def test_portable_defaults_keep_loaded_paths_and_leave_old_identity_untouched(
    portable_install: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config_path, program = portable_install
    config_path.write_text(EDGE_YAML, encoding="utf-8")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(program.parent / "appdata"))
    config = cfg.load_edge_config(config_path)
    old_state = Path(config.agent.state_dir)
    old_state.mkdir(parents=True)
    identity = old_state / "device.json"
    payload = b'{"device_secret": "test-device-value", "local_password": "test-local-value"}'
    identity.write_bytes(payload)
    mtime = identity.stat().st_mtime_ns

    caplog.clear()
    assert edge.apply_portable_defaults(config) is config

    assert old_state == program.parent / "appdata" / "CogLink" / "edge" / "state"
    assert identity.read_bytes() == payload
    assert identity.stat().st_mtime_ns == mtime
    assert not (program / "state").exists()
    assert not (program / "logs").exists()
    assert len(caplog.records) == 1
    assert caplog.records[0].levelname == "WARNING"
    for path in (old_state, config.logging.dir, program / "state"):
        assert str(path) in caplog.text
    assert config.tokens is not None
    for private_text in (
        "token",
        "device_secret",
        "local_password",
        "test-device-value",
        "test-local-value",
        config.tokens.edge_token.get_secret_value(),
    ):
        assert private_text not in caplog.text


@pytest.mark.parametrize(
    "state_override, logs_override", [(True, False), (False, True), (True, True)]
)
def test_portable_defaults_respect_each_environment_override(
    state_override: bool,
    logs_override: bool,
    portable_install: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, program = portable_install
    if state_override:
        monkeypatch.setenv("COGLINK__AGENT__STATE_DIR", "./env-state")
    if logs_override:
        monkeypatch.setenv("COGLINK__LOGGING__DIR", "./env-logs")
    config = cfg.load_edge_config(config_path)
    if state_override:
        state = Path(config.agent.state_dir)
        state.mkdir()
        (state / "device.json").touch()

    effective = edge.apply_portable_defaults(config)

    assert effective.agent.state_dir == str(
        program.parent / "env-state" if state_override else program / "state"
    )
    assert effective.logging.dir == str(
        program.parent / "env-logs" if logs_override else program / "logs"
    )


@pytest.mark.parametrize("entry", ["enroll", "doctor", "status", "cli", "gui"])
def test_edge_entry_points_share_portable_paths(
    entry: str, portable_install: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, program = portable_install
    received: list[cfg.EdgeConfig] = []
    log_dirs: list[str] = []

    def dispatch(config: cfg.EdgeConfig, **kwargs: object) -> int:
        received.append(config)
        return 0

    async def run_forever(config: cfg.EdgeConfig) -> None:
        received.append(config)

    def configure_logging(*, log_dir: str, **kwargs: object) -> None:
        log_dirs.append(log_dir)

    monkeypatch.setattr(edge, "install_bundled_ca", lambda: None)
    monkeypatch.setattr(edge, "configure_logging", configure_logging)
    monkeypatch.setattr(gui, "has_display", lambda: True)
    monkeypatch.setenv("COGLINK_CONFIG", str(config_path))

    if entry == "gui":
        # `main()` 会在进窗口前探测 Qt；本用例只验证路径一致性，直接放行探测。
        # `sys.stdout is None` 模拟窗口版（PyInstaller `--windowed`）；控制台版
        # 会直接走无界面分支，不会进 `_run_gui`。
        monkeypatch.setattr(edge, "_qt_available", lambda: True)
        monkeypatch.setattr(edge, "_run_gui", dispatch)
        monkeypatch.setattr(edge.sys, "stdout", None)
        monkeypatch.setattr(sys, "argv", [sys.executable])
        assert edge.main() == 0
    elif entry == "cli":
        monkeypatch.setattr(edge, "run_forever", run_forever)
        assert edge.main(["run", "--no-gui"]) == 0
    else:
        monkeypatch.setattr(edge, f"{entry}_command", dispatch)
        assert edge.main([entry]) == 0

    (effective,) = received
    assert effective.agent.state_dir == str(program / "state")
    assert effective.logging.dir == str(program / "logs")
    assert log_dirs == ([effective.logging.dir] if entry in {"cli", "gui"} else [])
