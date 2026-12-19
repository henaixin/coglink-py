"""R28：Windows 侧 PuTTY 客户端（plink / pscp / puttygen）的定位与转换。

`ssh_exec` 在 Windows 上默认走包内 `putty/plink.exe`：它既是唯一带口令能力的通道
（askpass 已删除），也把密码挡在命令行之外（`-pwfile`）。这里只测"找与转"，
真正的子进程收尾在 `test_action_ssh_exec.py`。
"""

from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path

import pytest

from coglink.edge import putty_resolve
from coglink.edge.putty_resolve import PuttyError, PuttyTool


def _tool(tmp_path: Path, name: str = "plink.exe") -> Path:
    path = tmp_path / "putty" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"MZ\x00")
    return path


def test_bundled_plink_wins_over_path(tmp_path: Path) -> None:
    bundled = _tool(tmp_path)
    on_path = tmp_path / "System32" / "plink.exe"
    on_path.parent.mkdir(parents=True)
    on_path.write_bytes(b"MZ\x00")

    found = putty_resolve._find(
        "plink.exe",
        env_var="COGLINK_PLINK_BIN",
        program_dir=tmp_path,
        which=lambda _name: str(on_path),
    )

    assert found is not None
    assert found.path == bundled.resolve() or found.path == bundled
    assert found.source == "bundled"


def test_explicit_env_override_beats_the_bundle(tmp_path: Path, monkeypatch) -> None:
    override = _tool(tmp_path / "custom", "plink.exe")
    monkeypatch.setenv("COGLINK_PLINK_BIN", str(override))

    found = putty_resolve._find(
        "plink.exe",
        env_var="COGLINK_PLINK_BIN",
        program_dir=tmp_path,
        which=lambda _name: None,
    )

    assert found is not None and found.path == override and found.source == "env"


def test_missing_plink_returns_none_instead_of_raising(tmp_path: Path) -> None:
    monkeypatch_free = putty_resolve._find(
        "plink.exe",
        env_var="COGLINK_PLINK_BIN_UNSET",
        program_dir=tmp_path / "empty",
        which=lambda _name: None,
    )
    assert monkeypatch_free is None


def test_plink_state_distinguishes_missing_from_failed_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tool(tmp_path)
    failed_probe = putty_resolve.ToolProbe(False, None, "")
    monkeypatch.setattr(putty_resolve, "probe", lambda _path: failed_probe)

    tool, state = putty_resolve.plink_state(
        program_dir=tmp_path, which=lambda _name: None
    )

    assert tool is None
    assert state == "plink_unusable"


def test_plink_state_reports_missing_binary(tmp_path: Path) -> None:
    tool, state = putty_resolve.plink_state(
        program_dir=tmp_path / "empty", which=lambda _name: None
    )

    assert tool is None
    assert state == "plink_missing"


def test_plink_is_not_used_off_windows(monkeypatch) -> None:
    monkeypatch.setattr(putty_resolve, "IS_WINDOWS", False)
    monkeypatch.setenv("COGLINK_SSH_ENGINE", "plink")
    assert putty_resolve.engine_choice() == "openssh"


def test_windows_defaults_to_plink_and_allows_an_explicit_opt_out(monkeypatch) -> None:
    monkeypatch.setattr(putty_resolve, "IS_WINDOWS", True)
    monkeypatch.delenv("COGLINK_SSH_ENGINE", raising=False)
    assert putty_resolve.engine_choice() == "plink"

    monkeypatch.setenv("COGLINK_SSH_ENGINE", "  OpenSSH  ")
    assert putty_resolve.engine_choice() == "openssh"


def test_connect_probe_can_be_switched_off(monkeypatch) -> None:
    monkeypatch.delenv("COGLINK_SSH_CONNECT_PROBE", raising=False)
    assert putty_resolve.connect_probe_enabled() is True
    monkeypatch.setenv("COGLINK_SSH_CONNECT_PROBE", " off ")
    assert putty_resolve.connect_probe_enabled() is False


def _known_hosts_line(host: str, blob: bytes, *, key_type: str = "ssh-ed25519") -> str:
    encoded = base64.b64encode(blob).decode("ascii")
    return f"{host} {key_type} {encoded}"


def test_known_hosts_fingerprint_matches_the_openssh_format(tmp_path: Path) -> None:
    blob = b"\x00\x00\x00\x0bssh-ed25519" + os.urandom(32)
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text(
        "# comment\n"
        + _known_hosts_line("10.0.0.20", blob)
        + "\n"
        + _known_hosts_line("[10.0.0.21]:2222", blob)
        + "\n",
        encoding="utf-8",
    )

    expected = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    assert putty_resolve.host_key_fingerprint(known_hosts, "10.0.0.20") == expected
    assert putty_resolve.host_key_fingerprint(known_hosts, "10.0.0.21", 2222) == expected


def test_known_hosts_lookup_ignores_hashed_and_marker_lines(tmp_path: Path) -> None:
    blob = b"\x00\x00\x00\x0bssh-ed25519" + os.urandom(32)
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text(
        f"|1|abc=|def= ssh-ed25519 {base64.b64encode(blob).decode()}\n"
        f"@cert-authority *.example.test ssh-ed25519 {base64.b64encode(blob).decode()}\n",
        encoding="utf-8",
    )

    # 哈希条目无法按主机名反查、@ 行是 CA 声明，都不是"这台主机的密钥"。
    assert putty_resolve.host_key_fingerprint(known_hosts, "10.0.0.20") is None
    assert putty_resolve.host_key_fingerprint(tmp_path / "absent", "10.0.0.20") is None


def test_puttygen_conversion_is_cached_by_key_content(tmp_path: Path) -> None:
    key = tmp_path / "id_ed25519"
    key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n", encoding="utf-8")
    tool = PuttyTool(_script(tmp_path, "puttygen", _CONVERT_OK), "bundled", "Release 0.85")
    cache = tmp_path / "state" / "putty" / "ppk"

    target, converted = putty_resolve.convert_to_ppk(key, tool=tool, cache_dir=cache)
    again, converted_again = putty_resolve.convert_to_ppk(key, tool=tool, cache_dir=cache)

    assert converted is True and converted_again is False
    assert target == again and target.is_file()
    assert target.read_text(encoding="utf-8").startswith("PuTTY-User-Key-File-3")
    assert oct(target.stat().st_mode & 0o777) == "0o600"
    # 私钥原文不进缓存名，只有哈希前缀。
    assert key.name not in target.name


def test_puttygen_failure_is_reported_not_swallowed(tmp_path: Path) -> None:
    key = tmp_path / "id_ed25519"
    key.write_text("not a key\n", encoding="utf-8")
    tool = PuttyTool(_script(tmp_path, "puttygen", _CONVERT_FAIL), "bundled", "Release 0.85")

    with pytest.raises(PuttyError) as excinfo:
        putty_resolve.convert_to_ppk(key, tool=tool, cache_dir=tmp_path / "ppk")

    assert excinfo.value.reason == "ppk_failed"
    assert "puttygen" in str(excinfo.value)
    # 失败不能留下半成品，否则下次会把它当成功缓存。
    assert not list((tmp_path / "ppk").glob("*.ppk"))


def test_missing_private_key_is_a_putty_error(tmp_path: Path) -> None:
    tool = PuttyTool(_script(tmp_path, "puttygen", _CONVERT_OK), "bundled", "Release 0.85")
    with pytest.raises(PuttyError) as excinfo:
        putty_resolve.convert_to_ppk(
            tmp_path / "absent", tool=tool, cache_dir=tmp_path / "ppk"
        )
    assert excinfo.value.reason == "ppk_failed"


_CONVERT_OK = """import pathlib
import sys

staging = pathlib.Path(sys.argv[sys.argv.index("-o") + 1])
staging.write_text("PuTTY-User-Key-File-3: ssh-ed25519\\n", encoding="utf-8")
"""

_CONVERT_FAIL = """import sys

print("puttygen: failed to load key", file=sys.stderr)
raise SystemExit(1)
"""


def _script(tmp_path: Path, name: str, body: str) -> Path:
    script = tmp_path / name
    script.write_text(f"#!{__import__('sys').executable}\n{body}", encoding="utf-8")
    script.chmod(0o755)
    return script
