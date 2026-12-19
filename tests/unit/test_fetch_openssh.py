from __future__ import annotations

import hashlib
import io
import zipfile
from threading import Event

import pytest
from tools import fetch_openssh


@pytest.fixture
def asset(tmp_path, monkeypatch):
    monkeypatch.delenv("COGLINK_OPENSSH_MIRROR", raising=False)
    files = {name: f"fixture:{name}".encode() for name in fetch_openssh.FILE_SHA256}
    source = tmp_path / "test.zip"
    with zipfile.ZipFile(source, "w") as archive:
        for name, data in files.items():
            archive.writestr(f"OpenSSH-Win64/{name}", data)
        archive.writestr("OpenSSH-Win64/sshd.exe", b"excluded")
        archive.writestr("OpenSSH-Win64/../../escape", b"excluded")
    contents = source.read_bytes()
    monkeypatch.setattr(fetch_openssh, "ASSET_SIZE", len(contents))
    monkeypatch.setattr(fetch_openssh, "ASSET_SHA256", hashlib.sha256(contents).hexdigest())
    monkeypatch.setattr(fetch_openssh, "FILE_SHA256", {
        name: hashlib.sha256(data).hexdigest() for name, data in files.items()
    })
    return source, files


def _no_network(*args, **kwargs):
    pytest.fail("unexpected network access")


def test_local_mirror_download_and_offline_cache(asset, tmp_path, monkeypatch):
    source, files = asset
    out = tmp_path / "cache"
    monkeypatch.setenv("COGLINK_OPENSSH_MIRROR", "https://example.test/mirror/")
    calls = []

    def opener(url, *, timeout):
        calls.append(url)
        assert timeout == fetch_openssh.PROGRESS_TIMEOUT
        if len(calls) < 3:
            raise OSError("unavailable")
        return source.open("rb")

    assert fetch_openssh.main(["--out", str(out)], opener=opener) == 0
    suffix = f"{fetch_openssh.TAG}/{fetch_openssh.ASSET}"
    upstream = f"https://github.com/PowerShell/Win32-OpenSSH/releases/download/{suffix}"
    assert calls == [f"https://example.test/mirror/{suffix}", f"https://gh-proxy.com/{upstream}",
                     upstream]
    assert {path.name: path.read_bytes() for path in out.iterdir()} == files
    assert fetch_openssh.main(["--out", str(out)], opener=_no_network) == 0
    assert fetch_openssh.main(["--out", str(out), "--check"], opener=_no_network) == 0

    ssh = out / "ssh.exe"
    ssh.write_bytes(b"x" * ssh.stat().st_size)
    assert fetch_openssh.main(["--out", str(out), "--check"], opener=_no_network) == 1
    assert fetch_openssh.main(["--out", str(out)], opener=opener) == 0
    assert ssh.read_bytes() == files["ssh.exe"]


@pytest.mark.parametrize("kind", ["hash", "short", "large"])
def test_rejects_bad_asset(asset, tmp_path, capsys, kind):
    contents = asset[0].read_bytes()
    invalid = {
        "hash": b"x" * len(contents), "short": contents[:-1], "large": contents + b"x",
    }[kind]
    out = tmp_path / "cache"
    assert fetch_openssh.main(["--out", str(out)], opener=lambda *a, **kw: io.BytesIO(invalid)) == 1
    message = capsys.readouterr().err
    assert ("SHA-256 mismatch" if kind == "hash" else "asset size") in message
    assert "all OpenSSH sources failed" in message
    assert not out.exists()


def test_check_missing_never_connects(tmp_path):
    assert fetch_openssh.main(["--out", str(tmp_path), "--check"], opener=_no_network) == 1


def test_development_skip_writes_marker_near_dist(tmp_path, monkeypatch):
    marker = tmp_path / "openssh-skipped.txt"
    out = tmp_path / "build" / "openssh" / "win64"
    monkeypatch.setattr(fetch_openssh, "SKIP_MARKER", marker)
    assert fetch_openssh.main(["--openssh=skip", "--out", str(out)], opener=_no_network) == 0
    assert marker.read_text(encoding="ascii").strip()
    assert not out.exists()


def test_source_times_out_while_opening(monkeypatch):
    release = Event()
    monkeypatch.setattr(fetch_openssh, "PROGRESS_TIMEOUT", 0.01)

    def opener(*args, **kwargs):
        release.wait(2)
        return io.BytesIO(b"")

    try:
        with pytest.raises(TimeoutError, match="insufficient download progress"):
            fetch_openssh._download("https://example.test/test", opener)
    finally:
        release.set()
