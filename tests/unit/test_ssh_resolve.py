from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from coglink.edge import ssh_resolve


def _file(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    return path


@pytest.mark.parametrize("frozen, meipass", [(False, True), (True, False), (True, True)])
def test_candidate_priority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, frozen, meipass):
    override = _file(tmp_path / "override.exe")
    bundled = _file(tmp_path / "bin" / "ssh" / "ssh.exe")
    extracted = _file(tmp_path / "bundle" / "ssh" / "ssh.exe")
    on_path = _file(tmp_path / "path" / "ssh.exe")
    monkeypatch.setenv(ssh_resolve.SSH_BINARY_ENV, str(override))
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    if meipass:
        monkeypatch.setattr(sys, "_MEIPASS", str(extracted.parent.parent), raising=False)
    else:
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    options = ssh_resolve.candidates(
        exe_dir=tmp_path / "bin",
        windows=True,
        which=lambda name: str(on_path) if name == "ssh.exe" else str(tmp_path / "missing"),
    )
    expected = [(override, "env"), (bundled, "bundled")]
    if frozen and meipass:
        expected.append((extracted, "meipass"))
    # R28 起 Windows 包内不再有 OpenSSH，候选里也就没有"下载缓存"这一档。
    expected.append((on_path, "path"))
    assert [(candidate.path, candidate.source) for candidate in options] == expected


def test_posix_candidate_and_missing_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bundled = _file(tmp_path / "ssh" / "ssh")
    monkeypatch.setenv(ssh_resolve.SSH_BINARY_ENV, str(tmp_path / "missing"))
    calls = []

    def which(name: str) -> str:
        calls.append(name)
        return str(bundled)

    assert ssh_resolve.candidates(exe_dir=tmp_path, windows=False, which=which) == [
        ssh_resolve.Candidate(bundled, "bundled")
    ]
    assert calls == ["ssh"]


@pytest.mark.parametrize(
    "text, code, version",
    [
        ("OpenSSH_for_Windows_10.4p1, LibreSSL\nline two", 0, (10, 4)),
        ("OpenSSH_9.6p1 Ubuntu-3ubuntu13", 0, (9, 6)),
        ("OpenSSH_for_Windows_7.7p1", 0, (7, 7)),
        ("OpenSSH_9.6p1", 1, None),
        ("not an OpenSSH client", 0, None),
    ],
)
def test_probe_parses_and_caches_by_file_stat(tmp_path: Path, text, code, version):
    path = _file(tmp_path / "ssh")
    calls = []

    def run(binary: Path) -> subprocess.CompletedProcess[str]:
        calls.append(binary)
        return subprocess.CompletedProcess([str(binary), "-V"], code, "", text)

    expected = ssh_resolve.SshProbe(version is not None, version, text.splitlines()[0])
    assert ssh_resolve.probe(path, run=run) == expected
    assert ssh_resolve.probe(path, run=run) == expected
    assert calls == [path]
    path.write_bytes(b"a new executable")
    assert ssh_resolve.probe(path, run=run) == expected
    assert calls == [path, path]


def test_probe_timeout(tmp_path: Path):
    path = _file(tmp_path / "ssh")

    def run(binary: Path) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired([str(binary), "-V"], 3)

    assert ssh_resolve.probe(path, run=run) == ssh_resolve.SshProbe(False, None, "")


def test_cache_root_is_only_runtime_scratch(tmp_path: Path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    assert ssh_resolve.cache_root_for(str(state_dir)) == tmp_path / "ssh"
    # fix_command 不再指向已删除的 --fix-ssh（Windows 包内置 PuTTY，没有"下载修复"）。
    assert "--fix-ssh" not in ssh_resolve.fix_command()


def test_compat_profile():
    assert ssh_resolve.compat_profile((7, 7)) == ssh_resolve.compat_profile((8, 4)) == ()
    assert ssh_resolve.compat_profile((8, 8)) == (
        "HostKeyAlgorithms=+ssh-rsa",
        "PubkeyAcceptedAlgorithms=+ssh-rsa",
    )


def test_sshpass_binary_requires_a_pty_and_honours_the_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = tmp_path / "sshpass"
    fake.write_text("#!/bin/sh\n", encoding="utf-8")
    fake.chmod(0o755)
    pty = tmp_path / "ptmx"
    pty.write_text("", encoding="utf-8")

    monkeypatch.setenv(ssh_resolve.SSHPASS_BINARY_ENV, str(fake))
    assert ssh_resolve.sshpass_binary(pty_device=pty) == fake
    # sshpass 靠伪终端注入口令；没有 /dev/ptmx 的容器里它必然以 3 退出，
    # 与其半路失败，不如一开始就不选它。
    assert ssh_resolve.sshpass_binary(pty_device=tmp_path / "absent") is None

    monkeypatch.delenv(ssh_resolve.SSHPASS_BINARY_ENV)
    assert ssh_resolve.sshpass_binary(pty_device=pty, which=lambda name: str(fake)) == fake
    assert ssh_resolve.sshpass_binary(pty_device=pty, which=lambda name: None) is None


def test_sshpass_override_pointing_nowhere_disables_the_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pty = tmp_path / "ptmx"
    pty.write_text("", encoding="utf-8")
    monkeypatch.setenv(ssh_resolve.SSHPASS_BINARY_ENV, str(tmp_path / "missing"))
    assert ssh_resolve.sshpass_binary(pty_device=pty, which=lambda name: "/usr/bin/sshpass") is None
