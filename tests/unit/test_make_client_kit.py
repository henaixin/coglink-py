"""Sender-side CogLink client kit generator."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
VERSION = "1.4.1"
CENTER_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
OTHER_CENTER_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
PUBLIC_URL = "https://center.example:10083"
TOKEN_SENTINEL = "client-" + "a" * 32
CODE_SENTINEL = "enroll-code-" + "b" * 32


def _load_tool() -> ModuleType:
    path = ROOT / "tools" / "make_client_kit.py"
    spec = importlib.util.spec_from_file_location("coglink_tools_make_client_kit", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    return _load_tool()


def _mcp_manifest(**overrides: object) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema": "coglink.package/v2",
        "component": "client-mcp",
        "version": VERSION,
        "center_id": CENTER_ID,
        "platform": "linux-x86_64",
        "secrets": {"embedded": False, "rotation": "enrollment"},
        "files": [],
        "debug_token": TOKEN_SENTINEL,
    }
    payload.update(overrides)
    return payload


def _skill_manifest(**overrides: object) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema": "coglink.package/v2",
        "component": "client-skill",
        "version": VERSION,
        "center_id": CENTER_ID,
        "platform": "any",
        "secrets": {"embedded": False, "rotation": "none"},
        "files": [],
    }
    payload.update(overrides)
    return payload


def _write_zip(
    path: Path,
    manifest: dict[str, Any] | None,
    *,
    extras: dict[str, bytes] | None = None,
    raw_manifest: bytes | None = None,
    duplicate_manifest: bool = False,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    prefix = path.stem
    payload = (
        raw_manifest
        if raw_manifest is not None
        else None
        if manifest is None
        else json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as bundle:
        for relative, data in (extras or {}).items():
            bundle.writestr(f"{prefix}/{relative}", data)
        if payload is not None:
            bundle.writestr(f"{prefix}/manifest.json", payload)
            if duplicate_manifest:
                bundle.writestr(f"{prefix}/manifest.json", payload)
    return path


def _valid_inputs(
    tmp_path: Path,
    *,
    mcp_manifest: dict[str, Any] | None = None,
    skill_manifest: dict[str, Any] | None = None,
) -> dict[str, Path]:
    mcp_manifest = _mcp_manifest() if mcp_manifest is None else mcp_manifest
    platform = mcp_manifest.get("platform", "linux-x86_64")
    mcp = _write_zip(
        tmp_path / f"CogLink-Client-MCP-{VERSION}-{platform}.zip",
        mcp_manifest,
        extras={
            "bin/coglink-client": b"\x7fELF" + TOKEN_SENTINEL.encode("ascii"),
            "config/client.yaml": TOKEN_SENTINEL.encode("ascii"),
        },
    )
    skill = _write_zip(
        tmp_path / f"CogLink-Client-Skill-{VERSION}.zip",
        _skill_manifest() if skill_manifest is None else skill_manifest,
        extras={"skills/coglink/SKILL.md": b"# CogLink\n"},
    )
    install_doc = tmp_path / "agent-client-install.md"
    install_doc.write_text(
        f"# Install\n\nnever print {CODE_SENTINEL}\n", encoding="utf-8"
    )
    return {"mcp": mcp, "skill": skill, "install_doc": install_doc}


def _run(
    tool: ModuleType,
    inputs: dict[str, Path],
    out: Path,
    **overrides: object,
) -> int:
    values: dict[str, object] = {
        "mcp": inputs["mcp"],
        "skill": inputs["skill"],
        "site": "site-a",
        "center_id": CENTER_ID,
        "public_url": PUBLIC_URL,
        "version": VERSION,
        "out": out,
        "install_doc": inputs["install_doc"],
    }
    values.update(overrides)
    force = bool(values.pop("force", False))
    argv: list[str] = []
    for name in (
        "mcp",
        "skill",
        "site",
        "center_id",
        "public_url",
        "version",
        "out",
        "install_doc",
    ):
        argv.extend([f"--{name.replace('_', '-')}", str(values[name])])
    if force:
        argv.append("--force")
    return tool.main(argv)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _expected_names(inputs: dict[str, Path]) -> set[str]:
    return {
        inputs["mcp"].name,
        inputs["skill"].name,
        inputs["install_doc"].name,
        "KIT-INFO.txt",
        "KIT-SHA256SUMS",
    }


@pytest.mark.parametrize("platform", ["linux-x86_64", "macos-arm64"])
def test_happy_path_exact_files_metadata_and_hashes(
    tool: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str], platform: str,
) -> None:
    inputs = _valid_inputs(tmp_path, mcp_manifest=_mcp_manifest(platform=platform))
    out = tmp_path / "kit"

    assert _run(tool, inputs, out) == 0

    assert {path.name for path in out.iterdir()} == _expected_names(inputs)
    assert all(path.is_file() for path in out.iterdir())
    assert (out / inputs["mcp"].name).read_bytes() == inputs["mcp"].read_bytes()
    assert (out / inputs["skill"].name).read_bytes() == inputs["skill"].read_bytes()
    assert (out / inputs["install_doc"].name).read_bytes() == inputs["install_doc"].read_bytes()
    assert not (out / inputs["mcp"].stem).exists()

    expected_info = (
        "site=site-a\n"
        f"center_id={CENTER_ID}\n"
        f"public_url={PUBLIC_URL}\n"
        f"version={VERSION}\n"
    )
    assert (out / "KIT-INFO.txt").read_text(encoding="utf-8") == expected_info

    entries = [
        (inputs["mcp"].name, _sha256(inputs["mcp"])),
        (inputs["skill"].name, _sha256(inputs["skill"])),
    ]
    entries.sort(key=lambda item: item[0])
    expected_sums = "".join(f"{digest}  {name}\n" for name, digest in entries)
    assert (out / "KIT-SHA256SUMS").read_text(encoding="utf-8") == expected_sums
    assert len(expected_sums.splitlines()) == 2
    assert "agent-client-install.md" not in expected_sums
    assert "manifest.json" not in expected_sums

    summary = capsys.readouterr()
    assert CENTER_ID in summary.out
    assert platform in summary.out
    assert str(out / inputs["mcp"].name) in summary.out
    assert TOKEN_SENTINEL not in summary.out + summary.err
    assert CODE_SENTINEL not in summary.out + summary.err


@pytest.mark.parametrize(
    ("target", "field", "value"),
    [
        ("mcp", "center_id", OTHER_CENTER_ID),
        ("mcp", "version", "9.9.9"),
        ("skill", "center_id", OTHER_CENTER_ID),
        ("skill", "version", "9.9.9"),
    ],
)
def test_manifest_center_or_version_mismatch_is_rejected(
    tool: ModuleType,
    tmp_path: Path,
    target: str,
    field: str,
    value: str,
) -> None:
    mcp_manifest = _mcp_manifest(**{field: value}) if target == "mcp" else None
    skill_manifest = _skill_manifest(**{field: value}) if target == "skill" else None
    inputs = _valid_inputs(
        tmp_path, mcp_manifest=mcp_manifest, skill_manifest=skill_manifest
    )
    out = tmp_path / "kit"

    assert _run(tool, inputs, out) != 0
    assert not out.exists()


def test_wrong_component_is_rejected(
    tool: ModuleType, tmp_path: Path
) -> None:
    inputs = _valid_inputs(tmp_path, mcp_manifest=_mcp_manifest(component="edge"))
    out = tmp_path / "kit"

    assert _run(tool, inputs, out) != 0
    assert not out.exists()


def test_missing_manifest_is_rejected(
    tool: ModuleType, tmp_path: Path
) -> None:
    inputs = _valid_inputs(tmp_path)
    _write_zip(
        inputs["skill"],
        None,
        extras={"skills/coglink/SKILL.md": b"# CogLink\n"},
    )
    out = tmp_path / "kit"

    assert _run(tool, inputs, out) != 0
    assert not out.exists()


def test_malformed_and_duplicate_manifest_are_rejected(
    tool: ModuleType, tmp_path: Path
) -> None:
    malformed = _valid_inputs(tmp_path / "malformed")
    _write_zip(malformed["mcp"], None, raw_manifest=b'{"schema": ')
    assert _run(tool, malformed, tmp_path / "malformed-kit") != 0
    assert not (tmp_path / "malformed-kit").exists()

    duplicate = _valid_inputs(tmp_path / "duplicate")
    with pytest.warns(UserWarning, match="Duplicate name"):
        _write_zip(duplicate["mcp"], _mcp_manifest(), duplicate_manifest=True)
    assert _run(tool, duplicate, tmp_path / "duplicate-kit") != 0
    assert not (tmp_path / "duplicate-kit").exists()


def test_existing_out_requires_force_and_force_replaces(
    tool: ModuleType, tmp_path: Path
) -> None:
    inputs = _valid_inputs(tmp_path)
    out = tmp_path / "kit"
    out.mkdir()
    stale = out / "stale.txt"
    stale.write_text("old", encoding="utf-8")

    assert _run(tool, inputs, out) != 0
    assert stale.read_text(encoding="utf-8") == "old"
    assert {path.name for path in out.iterdir()} == {"stale.txt"}

    assert _run(tool, inputs, out, force=True) == 0
    assert not stale.exists()
    assert {path.name for path in out.iterdir()} == _expected_names(inputs)


@pytest.mark.parametrize(
    ("override", "value"),
    [
        ("public_url", "http://center.example:10083"),
        ("public_url", "https://center.example:10083/path"),
        ("public_url", "https://center.example:10083?x=1"),
        ("public_url", "https://center.example:10083#fragment"),
        ("public_url", "https://user:pass@center.example:10083"),
        ("public_url", "https:///missing-host"),
        ("site", "site a"),
        ("site", "site/a"),
        ("site", "../site"),
        ("center_id", "not-a-ulid"),
        ("center_id", CENTER_ID[:-1]),
        ("version", "1.4..1"),
    ],
)
def test_invalid_scalar_inputs_are_rejected(
    tool: ModuleType, tmp_path: Path, override: str, value: str
) -> None:
    inputs = _valid_inputs(tmp_path)
    out = tmp_path / "kit"

    assert _run(tool, inputs, out, **{override: value}) != 0
    assert not out.exists()


def test_output_never_prints_token_or_code(
    tool: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    inputs = _valid_inputs(tmp_path)
    out = tmp_path / "kit"

    assert _run(tool, inputs, out) == 0
    captured = capsys.readouterr()
    assert TOKEN_SENTINEL not in captured.out
    assert TOKEN_SENTINEL not in captured.err
    assert CODE_SENTINEL not in captured.out
    assert CODE_SENTINEL not in captured.err


def test_force_is_idempotent_and_regenerates_metadata(
    tool: ModuleType, tmp_path: Path
) -> None:
    inputs = _valid_inputs(tmp_path)
    out = tmp_path / "kit"

    assert _run(tool, inputs, out, force=True) == 0
    first = {path.name: path.read_bytes() for path in out.iterdir()}

    assert _run(tool, inputs, out, force=True) == 0
    second = {path.name: path.read_bytes() for path in out.iterdir()}

    assert first == second
    assert first["KIT-INFO.txt"].decode("utf-8").startswith("site=site-a\n")
    assert len(first["KIT-SHA256SUMS"].decode("utf-8").splitlines()) == 2


def test_failure_leaves_existing_out_unchanged(
    tool: ModuleType, tmp_path: Path
) -> None:
    inputs = _valid_inputs(
        tmp_path, skill_manifest=_skill_manifest(component="client-mcp")
    )
    out = tmp_path / "kit"
    out.mkdir()
    stale = out / "stale.txt"
    stale.write_text("keep", encoding="utf-8")

    assert _run(tool, inputs, out, force=True) != 0
    assert stale.read_text(encoding="utf-8") == "keep"
    assert {path.name for path in out.iterdir()} == {"stale.txt"}


def test_unsafe_zip_entry_is_rejected(
    tool: ModuleType, tmp_path: Path
) -> None:
    inputs = _valid_inputs(tmp_path)
    _write_zip(
        inputs["mcp"],
        _mcp_manifest(),
        extras={"../escape.txt": b"bad"},
    )
    out = tmp_path / "kit"

    assert _run(tool, inputs, out) != 0
    assert not out.exists()
