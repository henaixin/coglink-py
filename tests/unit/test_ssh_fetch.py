from __future__ import annotations

import asyncio
import hashlib
import io
import json
import time
import zipfile
from pathlib import Path
from threading import Event
from urllib.request import Request

import pytest

from coglink.edge import ssh_fetch


class Response(io.BytesIO):
    def __init__(self, url: str, data: bytes) -> None:
        super().__init__(data)
        self.url = url

    def geturl(self) -> str:
        return self.url


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch):
    monkeypatch.delenv("COGLINK_SSH_MIRROR", raising=False)


@pytest.fixture
def zip_bytes(monkeypatch) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("OpenSSH-Win64/ssh.exe", b"ssh")
        archive.writestr("OpenSSH-Win64/libcrypto.dll", b"crypto")
        archive.writestr("OpenSSH-Win64/LICENSE.txt", b"license")
        archive.writestr("OpenSSH-Win64/../../escape", b"excluded")
    data = buffer.getvalue()
    monkeypatch.setattr(ssh_fetch, "ASSET_SIZE", len(data))
    monkeypatch.setattr(ssh_fetch, "ASSET_SHA256", hashlib.sha256(data).hexdigest())
    return data


async def test_mirrors_order_then_atomic_install(tmp_path: Path, zip_bytes: bytes, monkeypatch):
    monkeypatch.setenv("COGLINK_SSH_MIRROR", "https://one.example/ssh/, https://two.example/ssh")
    calls = []
    target = tmp_path / ssh_fetch.CACHE_NAME

    def open_asset(url: str, timeout: float) -> Response:
        assert not target.exists()
        assert 0 < timeout <= 20
        calls.append(url)
        if len(calls) <= 3:
            return Response(url, b"bad hash")
        return Response(url, zip_bytes)

    result = await ssh_fetch.fetch(tmp_path, budget=120, opener=open_asset)
    expected = f"{ssh_fetch.TAG}/{ssh_fetch.ASSET}"
    assert calls[:3] == [
        f"https://one.example/ssh/{expected}",
        f"https://two.example/ssh/{expected}",
        "https://gh-proxy.com/" + calls[3],
    ]
    assert calls[3].startswith("https://github.com/") and calls[3].endswith(expected)
    assert result.ok and result.path == target / "ssh.exe" and result.source == calls[3]
    assert (target / "ssh.exe").read_bytes() == b"ssh"
    assert (target / "libcrypto.dll").read_bytes() == b"crypto"
    stamp = json.loads((target / "stamp.json").read_text())
    assert stamp["source"] == calls[3] and stamp["sha256"] == ssh_fetch.ASSET_SHA256
    assert stamp["tag"] == ssh_fetch.TAG and stamp["time"]
    assert set(tmp_path.iterdir()) == {target}
    assert not (target / "escape").exists()
    assert (await ssh_fetch.fetch(tmp_path, budget=120, opener=open_asset)).source == "cache"
    assert len(calls) == 4


@pytest.mark.parametrize(
    "case, reason, message",
    [
        ("hash", "hash_mismatch", "sha256"),
        ("size", "download_failed", "8 MiB"),
        ("timeout", "download_failed", "mock timeout"),
        ("redirect", "download_failed", "HTTPS"),
    ],
)
async def test_failure_cleans_staging(tmp_path: Path, case, reason, message):
    def open_asset(url: str, timeout: float) -> Response:
        if case == "timeout":
            raise TimeoutError("mock timeout")
        if case == "size":
            return Response(url, b"x" * (ssh_fetch.MAX_SIZE + 1))
        if case == "redirect":
            return Response("http://example.test/file", b"content")
        return Response(url, b"wrong zip")

    result = await ssh_fetch.fetch(tmp_path, budget=20, opener=open_asset)
    assert not result.ok and result.reason == reason
    assert result.detail is not None and message in result.detail
    assert list(tmp_path.iterdir()) == []


async def test_rejects_non_https_mirrors_before_opening(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("COGLINK_SSH_MIRROR", "http://example.test/ssh,file:///opt/foo")
    calls = []

    def open_asset(url: str, timeout: float) -> Response:
        calls.append(url)
        raise OSError("unreachable")

    result = await ssh_fetch.fetch(tmp_path, budget=20, opener=open_asset)
    assert not result.ok and "HTTPS" in result.detail
    assert len(calls) == 2 and all(url.startswith("https://") for url in calls)
    handler = ssh_fetch._HttpsRedirectHandler()
    with pytest.raises(ValueError, match="HTTPS"):
        handler.redirect_request(Request(calls[0]), None, 302, "", None, "http://example.test")


@pytest.mark.parametrize("valid", [True, False])
async def test_concurrent_fetches_share_one_attempt(tmp_path: Path, zip_bytes: bytes, valid: bool):
    entered, release = Event(), Event()
    calls = []

    def open_asset(url: str, timeout: float) -> Response:
        calls.append(url)
        entered.set()
        assert release.wait(2)
        return Response(url, zip_bytes if valid else b"bad zip")

    first = asyncio.create_task(ssh_fetch.fetch(tmp_path, budget=20, opener=open_asset))
    assert await asyncio.to_thread(entered.wait, 2)
    second = asyncio.create_task(ssh_fetch.fetch(tmp_path, budget=20, opener=open_asset))
    await asyncio.sleep(0)
    release.set()
    a, b = await asyncio.gather(first, second)
    assert a == b and a.ok is valid
    assert len(calls) == (1 if valid else 2)


async def test_budget_expires_without_late_install(tmp_path: Path, zip_bytes: bytes):
    entered, release = Event(), Event()

    def open_asset(url: str, timeout: float) -> Response:
        entered.set()
        assert release.wait(2)
        return Response(url, zip_bytes)

    started = time.monotonic()
    try:
        result = await ssh_fetch.fetch(tmp_path, budget=0.1, opener=open_asset)
        assert entered.is_set() and time.monotonic() - started < 1
        assert not result.ok and result.reason == "download_failed"
    finally:
        release.set()
        if task := ssh_fetch._pending.get(tmp_path / ssh_fetch.CACHE_NAME):
            await task
    assert list(tmp_path.iterdir()) == []


async def test_refresh_keeps_an_existing_askpass(tmp_path: Path, zip_bytes: bytes):
    target = tmp_path / ssh_fetch.CACHE_NAME
    target.mkdir()
    helper = target / "coglink-askpass.exe"
    helper.write_bytes(b"provisioned helper")
    result = await ssh_fetch.fetch(
        tmp_path,
        budget=20,
        opener=lambda url, timeout: Response(url, zip_bytes),
        refresh=True,
    )
    assert result.ok
    assert helper.read_bytes() == b"provisioned helper"
    assert list(tmp_path.iterdir()) == [target]


async def test_restores_askpass_after_cache_is_lost(tmp_path: Path, zip_bytes: bytes):
    cache_root = tmp_path / "cache"
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    first = bundle / "coglink-askpass.exe"
    first.write_bytes(b"bundled helper")
    second = tmp_path / "coglink-askpass.exe"
    second.write_bytes(b"other helper")
    result = await ssh_fetch.fetch(
        cache_root,
        budget=20,
        opener=lambda url, timeout: Response(url, zip_bytes),
        helpers=[tmp_path / "missing" / first.name, first, second],
    )
    target = cache_root / ssh_fetch.CACHE_NAME
    assert result.ok and result.path == target / "ssh.exe"
    assert (target / first.name).read_bytes() == b"bundled helper"
    assert list(cache_root.iterdir()) == [target]
