"""edge `status` / `doctor` 的 `--json` 契约（P5-PKG-06，`12` §4.2 / §4.6 / §4.7）。

三条硬要求：

1. `status` 只给掩码后的 `device_code`，**任何输出都不出现 `device_secret`**；
2. `doctor` 逐项检查：`device.json` 存在且 0600、能连 center、能注册；
   注册失败只报（`status=blocked` + `next_action`），命令本身不抛、不非零退出；
3. 输出是稳定 JSON，测试直接 `json.loads` 断言字段，不匹配散文。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coglink.common.config import EdgeConfig
from coglink.edge.__main__ import build_registry, capabilities
from coglink.edge.__main__ import main as edge_main

DEVICE_SECRET = "device-secret-must-never-leak"
DEVICE_CODE = "7K2M-9QX4-RBDV"
DEVICE_ID = "dev-0123456789abcdef0123456789abcdef"


def write_edge_config(tmp_path: Path, *, ws_url: str, enroll_url: str) -> tuple[Path, EdgeConfig]:
    config = EdgeConfig.model_validate(
        {
            "version": 1,
            "agent": {
                # 显示名故意与 device_id 不同：任何地方把 name 当身份都会在集成用例里红。
                "name": "显示名-不是身份",
                "state_dir": (tmp_path / "state").as_posix(),
            },
            "center": {"ws_url": ws_url, "enroll_url": enroll_url},
            "logging": {"dir": (tmp_path / "log").as_posix()},
        }
    )
    path = tmp_path / "edge.yaml"
    path.write_text(
        yaml.safe_dump(config.model_dump(mode="json"), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path, config


def write_device(state_dir: Path, *, mode: int = 0o600) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "device.json"
    path.write_text(
        json.dumps(
            {
                "device_id": DEVICE_ID,
                "device_code": DEVICE_CODE,
                "device_secret": DEVICE_SECRET,
                "center_url": "http://127.0.0.1:1",
                "enrolled_at": "2026-11-14T00:00:00.000Z",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    path.chmod(mode)
    return path


def load_json(stdout: str) -> dict[str, object]:
    payload = json.loads(stdout)
    assert isinstance(payload, dict)
    return payload


def test_status_masks_device_code_and_never_prints_secret(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, config = write_edge_config(
        tmp_path,
        ws_url="ws://127.0.0.1:1/ws/v1/edge",
        enroll_url="http://127.0.0.1:1/api/v1/edge/enroll",
    )
    write_device(Path(config.agent.state_dir))

    assert edge_main(["status", "--config", str(config_path), "--json"]) == 0
    captured = capsys.readouterr()
    payload = load_json(captured.out)

    assert payload["registered"] is True
    assert payload["device_code"] == "7K2M-****-****"
    assert payload["connection"] == "unknown"
    assert payload["last_error"] is None
    assert payload["version"]
    assert DEVICE_SECRET not in captured.out + captured.err
    assert DEVICE_ID not in captured.out
    assert "device_secret" not in captured.out


def test_status_reports_runtime_connection_and_last_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, config = write_edge_config(
        tmp_path,
        ws_url="ws://127.0.0.1:1/ws/v1/edge",
        enroll_url="http://127.0.0.1:1/api/v1/edge/enroll",
    )
    state_dir = Path(config.agent.state_dir)
    write_device(state_dir)
    (state_dir / "runtime.json").write_text(
        json.dumps(
            {
                "connection": "disconnected",
                "last_error": "connection refused",
                "updated_at": "2026-11-14T00:00:01.000Z",
            }
        ),
        encoding="utf-8",
    )

    assert edge_main(["status", "--config", str(config_path), "--json"]) == 0
    payload = load_json(capsys.readouterr().out)
    assert payload["connection"] == "disconnected"
    assert payload["last_error"] == "connection refused"
    assert payload["status"] == "degraded"
    assert DEVICE_SECRET not in json.dumps(payload, ensure_ascii=False)


def test_status_without_device_file_is_blocked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, _ = write_edge_config(
        tmp_path,
        ws_url="ws://127.0.0.1:1/ws/v1/edge",
        enroll_url="http://127.0.0.1:1/api/v1/edge/enroll",
    )

    assert edge_main(["status", "--config", str(config_path), "--json"]) == 0
    payload = load_json(capsys.readouterr().out)
    assert payload["status"] == "blocked"
    assert payload["registered"] is False
    assert payload["device_code"] is None
    assert payload["next_action"] == "run_enroll"


def test_doctor_reports_unreachable_center_without_failing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, config = write_edge_config(
        tmp_path,
        ws_url="ws://127.0.0.1:1/ws/v1/edge",
        enroll_url="http://127.0.0.1:1/api/v1/edge/enroll",
    )
    write_device(Path(config.agent.state_dir))

    # 注册失败只报不退出：退出码必须是 0，结论放在 status/checks 里。
    assert edge_main(["doctor", "--config", str(config_path), "--json"]) == 0
    captured = capsys.readouterr()
    payload = load_json(captured.out)

    assert payload["status"] == "blocked"
    assert payload["next_action"] == "open_outbound"
    checks = {str(item["id"]): item for item in payload["checks"]}  # type: ignore[union-attr]
    assert set(checks) == {"device_file", "outbound_center", "registered"}
    assert checks["device_file"]["ok"] is True
    assert checks["outbound_center"]["ok"] is False
    assert checks["registered"]["ok"] is False
    assert DEVICE_SECRET not in captured.out + captured.err


def test_doctor_flags_device_file_permissions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, config = write_edge_config(
        tmp_path,
        ws_url="ws://127.0.0.1:1/ws/v1/edge",
        enroll_url="http://127.0.0.1:1/api/v1/edge/enroll",
    )
    write_device(Path(config.agent.state_dir), mode=0o644)

    assert edge_main(["doctor", "--config", str(config_path), "--json"]) == 0
    payload = load_json(capsys.readouterr().out)
    checks = {str(item["id"]): item for item in payload["checks"]}  # type: ignore[union-attr]
    assert checks["device_file"]["ok"] is False
    assert checks["device_file"]["mode"] == "0644"
    assert payload["status"] == "blocked"
    assert payload["next_action"] == "run_enroll"


def test_capabilities_match_registry() -> None:
    """P10-017：注册表里的每个 action 都必须出现在 capabilities 里，不能少报。"""
    registry_actions = set(build_registry().actions())
    reported = capabilities()

    assert set(reported) & registry_actions == registry_actions
    assert {"crip_call", "crip_scan"} <= registry_actions
    assert any(item.startswith("os=") for item in reported)
    assert any(item.startswith("arch=") for item in reported)
    assert any(item.startswith("agent_version=") for item in reported)


def test_slow_lane_does_not_block_probe() -> None:
    """P10-020：SLOW 车道被占满时，FAST 车道的 tcp_probe 仍在 1 秒内完成。"""
    import asyncio
    import time

    from coglink.common.ids import new_conn_id, new_request_id, new_task_id
    from coglink.edge.runner import ActionRegistry, Lane, Runner
    from coglink.protocol.ws import ResultMessage, TaskMessage, TaskOutcome

    def _task(action: str) -> TaskMessage:
        return TaskMessage(
            request_id=new_request_id(),
            task_id=new_task_id(),
            conn_id=new_conn_id(),
            action=action,
            params={},
            heartbeat_interval_ms=60_000,
            deadline_ms=60_000,
            stale_ttl_ms=60_000,
        )

    async def scenario() -> None:
        release = asyncio.Event()
        probe_calls: list[str] = []

        def succeeded(task: TaskMessage) -> ResultMessage:
            return ResultMessage(
                request_id=task.request_id,
                task_id=task.task_id,
                outcome=TaskOutcome.SUCCEEDED,
            )

        async def blocking_scan(task: TaskMessage, sink: object) -> ResultMessage:
            await release.wait()
            return succeeded(task)

        async def fast_probe(task: TaskMessage, sink: object) -> ResultMessage:
            probe_calls.append(task.task_id)
            return succeeded(task)

        registry = ActionRegistry(
            {"crip_scan": blocking_scan, "tcp_probe": fast_probe, "crip_call": fast_probe}
        )
        assert registry.lane_of("crip_scan") is Lane.SLOW
        assert registry.lane_of("crip_call") is Lane.FAST
        assert registry.lane_of("tcp_probe") is Lane.FAST

        runner = Runner(registry, slow_lane=2, fast_lane=1, queue_size=8)
        await runner.start()
        try:
            blockers = [asyncio.create_task(runner.handle(_task("crip_scan"))) for _ in range(2)]
            for _ in range(200):
                if runner.lane_stats(Lane.SLOW).running == 2:
                    break
                await asyncio.sleep(0.005)
            assert runner.lane_stats(Lane.SLOW).running == 2, "SLOW 车道应已被两个扫描占满"

            started = time.monotonic()
            result = await asyncio.wait_for(runner.handle(_task("tcp_probe")), timeout=1.0)
            elapsed = time.monotonic() - started

            assert result.outcome is TaskOutcome.SUCCEEDED
            assert probe_calls, "FAST 车道的 handler 必须被调用"
            assert elapsed < 1.0, f"慢池占满拖住了快池：{elapsed:.3f}s"
        finally:
            release.set()
            await asyncio.gather(*blockers, return_exceptions=True)
            await runner.stop()

    asyncio.run(scenario())
