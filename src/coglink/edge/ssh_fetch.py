"""Fetch and atomically install the pinned Win32-OpenSSH runtime."""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import json
import os
import shutil
import tempfile
import time
import zipfile
from collections.abc import Callable, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path
from threading import Thread
from typing import IO, Protocol
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from coglink.common.time import utc_now_rfc3339

TAG = "10.4.0.0p1-Preview"
ASSET = "OpenSSH-Win64.zip"
ASSET_SIZE = 6_021_393
ASSET_SHA256 = "b67ff8becd203502190ec42ac7787c24c2cd3325ed7700485fe7a1c83d2a7957"
CACHE_NAME = f"{TAG}-win64"
MAX_SIZE = 8 * 1024 * 1024
CONNECT_TIMEOUT = 20.0
PREFETCH_BUDGET = 20.0
REPAIR_BUDGET = 120.0
_RELEASE = "https://github.com/PowerShell/Win32-OpenSSH/releases/download"
_REQUIRED_FILES = ("ssh.exe", "libcrypto.dll")
_OPTIONAL_FILES = ("LICENSE.txt", "NOTICE.txt")
_DOWNLOAD_ERRORS = (OSError, ValueError, http.client.HTTPException)


@dataclass(frozen=True)
class FetchResult:
    ok: bool
    reason: str | None = None
    path: Path | None = None
    source: str | None = None
    detail: str | None = None


class DownloadResponse(Protocol):
    def geturl(self) -> str: ...
    def read(self, size: int) -> bytes: ...
    def close(self) -> None: ...


Opener = Callable[[str, float], DownloadResponse]
_pending: dict[Path, asyncio.Task[FetchResult]] = {}
_lock = asyncio.Lock()


def _is_https(url: str) -> bool:
    parsed = urlsplit(url)
    return parsed.scheme == "https" and bool(parsed.hostname)


class _HttpsRedirectHandler(HTTPRedirectHandler):
    def redirect_request(
        self,
        req: Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> Request | None:
        if not _is_https(newurl):
            raise ValueError("OpenSSH download requires HTTPS redirects")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str, timeout: float) -> DownloadResponse:
    response: DownloadResponse = build_opener(_HttpsRedirectHandler()).open(url, timeout=timeout)
    return response


def _sources() -> list[str]:
    asset_path = f"{TAG}/{ASSET}"
    mirrors = os.environ.get("COGLINK_SSH_MIRROR", "").split(",")
    direct = f"{_RELEASE}/{asset_path}"
    return [
        *(f"{prefix.strip().rstrip('/')}/{asset_path}" for prefix in mirrors if prefix.strip()),
        f"https://gh-proxy.com/{direct}",
        direct,
    ]


def _download(url: str, deadline: float, opener: Opener) -> bytes | None:
    if not _is_https(url):
        raise ValueError("OpenSSH download requires HTTPS")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("OpenSSH download budget exhausted")
    digest = hashlib.sha256()
    data = bytearray()
    with closing(opener(url, min(remaining, CONNECT_TIMEOUT))) as response:
        if not _is_https(response.geturl()):
            raise ValueError("OpenSSH download requires HTTPS redirects")
        read = getattr(response, "read1", response.read)
        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError("OpenSSH download budget exhausted")
            chunk = read(64 * 1024)
            if not chunk:
                break
            if len(data) + len(chunk) > MAX_SIZE:
                raise ValueError("OpenSSH download exceeds 8 MiB")
            digest.update(chunk)
            data.extend(chunk)
    if len(data) == ASSET_SIZE and digest.hexdigest() == ASSET_SHA256:
        return bytes(data)
    return None


def _download_sources(deadline: float, opener: Opener) -> tuple[FetchResult, bytes | None]:
    sources = _sources()
    mismatches = 0
    failures: list[str] = []
    for source in sources:
        try:
            if (contents := _download(source, deadline, opener)) is not None:
                return FetchResult(True, source=source), contents
            mismatches += 1
            failures.append("asset size or sha256 mismatch")
        except _DOWNLOAD_ERRORS as exc:
            failures.append(str(exc))
        if time.monotonic() >= deadline:
            break
    reason = "hash_mismatch" if mismatches == len(sources) else "download_failed"
    return FetchResult(False, reason, detail="; ".join(dict.fromkeys(failures))), None


def _unpack(archive: Path, payload: Path) -> None:
    with zipfile.ZipFile(archive) as bundle:
        members = set(bundle.namelist())
        for name in (*_REQUIRED_FILES, *_OPTIONAL_FILES):
            member = f"OpenSSH-Win64/{name}"
            if name in _OPTIONAL_FILES and member not in members:
                continue
            # Use stationary filenames so the ZIP cannot select a filesystem destination.
            (payload / name).write_bytes(bundle.read(member))


def _cached_result(target: Path) -> FetchResult | None:
    try:
        stamp = json.loads((target / "stamp.json").read_text(encoding="utf-8"))
        if (
            isinstance(stamp, dict)
            and stamp.get("tag") == TAG
            and stamp.get("sha256") == ASSET_SHA256
            and all((target / name).is_file() for name in _REQUIRED_FILES)
        ):
            return FetchResult(True, path=target / "ssh.exe", source="cache")
    except (OSError, ValueError):
        pass
    return None


def _install(
    archive: Path, target: Path, source: str, deadline: float, helpers: Sequence[Path] = (),
) -> FetchResult:
    payload = archive.parent / "payload"
    payload.mkdir()
    _unpack(archive, payload)
    # The upstream asset does not contain CogLink's helper. Preserve a provisioned copy.
    name = "coglink-askpass.exe"
    for helper in (*helpers, target / name):
        if helper.is_file():
            shutil.copy2(helper, payload / name)
            break
    (payload / "stamp.json").write_text(
        json.dumps(
            {"tag": TAG, "sha256": ASSET_SHA256, "source": source, "time": utc_now_rfc3339()}
        ),
        encoding="utf-8",
    )
    if time.monotonic() >= deadline:
        raise TimeoutError("OpenSSH download budget exhausted")
    previous = archive.parent / "previous"
    if target.exists():
        target.rename(previous)
    try:
        payload.rename(target)
    except OSError:
        if previous.exists() and not target.exists():
            previous.rename(target)
        raise
    if previous.exists():
        shutil.rmtree(previous, ignore_errors=True)
    return FetchResult(True, path=target / "ssh.exe", source=source)


def _fetch_sync(
    target: Path, deadline: float, opener: Opener, *, refresh: bool, helpers: Sequence[Path] = (),
) -> FetchResult:
    try:
        if not refresh and (cached := _cached_result(target)) is not None:
            return cached
        target.parent.mkdir(parents=True, exist_ok=True)
        result, contents = _download_sources(deadline, opener)
        if contents is None or result.source is None:
            return result
        if time.monotonic() >= deadline:
            raise TimeoutError("OpenSSH download budget exhausted")
        # Stage only verified bytes, so a timed-out worker waiting on I/O leaves no .part file.
        with tempfile.TemporaryDirectory(prefix=f".{CACHE_NAME}-", dir=target.parent) as directory:
            archive = Path(directory) / f"{ASSET}.part"
            archive.write_bytes(contents)
            return _install(archive, target, result.source, deadline, helpers)
    except (*_DOWNLOAD_ERRORS, KeyError, RuntimeError, zipfile.BadZipFile) as exc:
        return FetchResult(False, "download_failed", detail=str(exc))


async def _fetch_locked(
    target: Path, deadline: float, opener: Opener, refresh: bool, helpers: Sequence[Path],
) -> FetchResult:
    try:
        async with _lock:
            loop = asyncio.get_running_loop()
            done: asyncio.Future[FetchResult] = loop.create_future()

            def publish(result: FetchResult) -> None:
                if not done.done():
                    done.set_result(result)

            def work() -> None:
                result = _fetch_sync(target, deadline, opener, refresh=refresh, helpers=helpers)
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(publish, result)

            # urllib can outlive the budget in DNS or a socket read. A worker cannot
            # install after the deadline or hold asyncio.run open on shutdown.
            Thread(target=work, name="coglink-ssh-download", daemon=True).start()
            return await done
    finally:
        _pending.pop(target, None)


async def fetch(
    cache_root: Path,
    *,
    budget: float,
    opener: Opener = _open,
    refresh: bool = False,
    helpers: Sequence[Path] = (),
) -> FetchResult:
    """Coalesce concurrent repairs of the same cache and enforce the caller's time budget."""
    deadline = time.monotonic() + budget
    try:
        target = cache_root.resolve() / CACHE_NAME
        task = _pending.get(target)
        if task is None:
            task = asyncio.create_task(
                _fetch_locked(target, deadline, opener, refresh, tuple(helpers))
            )
            _pending[target] = task
        return await asyncio.wait_for(asyncio.shield(task), timeout=budget)
    except TimeoutError:
        return FetchResult(False, "download_failed", detail="OpenSSH download budget exhausted")
    except (OSError, RuntimeError, ValueError) as exc:
        return FetchResult(False, "download_failed", detail=str(exc))
