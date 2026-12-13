"""CORE-84：单元/契约测试必须并行跑，serial 用例必须单列串行。

这两条都是「配置即行为」：`ci.yml` 少了 `-n`，或者 `pyproject.toml` 没注册
`serial` marker（`--strict-markers` 会直接收集失败），本地全绿也说明不了 CI 能跑。
这里把两处都钉成断言，防止后续改 workflow 时静默退回串行。
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
CI = ROOT / ".github" / "workflows" / "ci.yml"


def _jobs() -> dict[str, Any]:
    data = yaml.safe_load(CI.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    jobs = data["jobs"]
    assert isinstance(jobs, dict)
    return jobs


def _run_texts(job: dict[str, Any]) -> list[str]:
    return [step["run"] for step in job["steps"] if "run" in step]


def test_unit_and_contract_job_runs_in_parallel_and_excludes_serial() -> None:
    """3.12 作业：`-n 4` 并行，并用 `-m "not serial"` 把 serial 用例排除出并行。"""
    runs = _run_texts(_jobs()["test"])
    assert any(
        "-n 4" in run and '-m "not serial"' in run and "tests/unit tests/contract" in run
        for run in runs
    ), runs


def test_unit_and_contract_job_has_a_serial_step() -> None:
    """serial 用例必须在单进程里跑，且带 `-p no:cacheprovider`。"""
    runs = _run_texts(_jobs()["test"])
    assert any("-m serial" in run and "-p no:cacheprovider" in run for run in runs), runs


def test_python_311_job_runs_in_parallel_too() -> None:
    """3.11 作业只跑 unit，但同样要并行，否则两端耗时口径不一致。"""
    runs = _run_texts(_jobs()["test-python-311"])
    assert any("-n 4" in run and "tests/unit" in run for run in runs), runs


def test_serial_marker_is_registered() -> None:
    """未注册的 marker 会被 `--strict-markers` 拒绝；注册了才能给用例打标。"""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    markers = config["tool"]["pytest"]["ini_options"]["markers"]
    assert any(marker.startswith("serial:") for marker in markers), markers
