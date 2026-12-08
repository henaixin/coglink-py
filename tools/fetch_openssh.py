#!/usr/bin/env python3
"""Fetch and cache the four pinned Win32-OpenSSH build inputs."""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import sys
import tempfile
import time
import zipfile
from collections.abc import Callable
from http.client import HTTPException
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
from typing import BinaryIO
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "build" / "openssh" / "win64"
SKIP_MARKER = ROOT / "openssh-skipped.txt"
TAG = "10.4.0.0p1-Preview"
ASSET = "OpenSSH-Win64.zip"
ASSET_SIZE = 6_021_393
ASSET_SHA256 = "b67ff8becd203502190ec42ac7787c24c2cd3325ed7700485fe7a1c83d2a7957"
# Digests of the individual members of the pinned archive for offline cache validation.
FILE_SHA256 = {
    "ssh.exe": "ee115a1b833261034dcb2e5b862e6571f6dcedc084c555ea0df45ae7fd42c5e0",
    "libcrypto.dll": "b4cbfd202d52ec0f094bfa328414c74b05b51234df95d2eb42e5fdb47160c9b5",
    "LICENSE.txt": "568c41f330a50a7d2d2eba9d3f7807caaaf4e091705ab6652ec26a3f9d1acfdb",
    "NOTICE.txt": "2cd5f5d0064bc909dfe0f0fc8f4787882c7c379f2730d89e5faa0c2bc57c620b",
}
SOURCE_TIMEOUT = 45.0
PROGRESS_TIMEOUT = 6.0
PROGRESS_BYTES = 24 * 1024
Opener = Callable[..., BinaryIO]


def _sources() -> list[str]:
    suffix = f"{TAG}/{ASSET}"
    upstream = f"https://github.com/PowerShell/Win32-OpenSSH/releases/download/{suffix}"
    mirror = os.environ.get("COGLINK_OPENSSH_MIRROR", "").strip().rstrip("/")
    return [*([f"{mirror}/{suffix}"] if mirror else []),
            f"https://gh-proxy.com/{upstream}", upstream]


def _download(url: str, opener: Opener) -> bytes:
    messages: Queue[bytes | Exception | None] = Queue()
    stop = Event()

    def read() -> None:
        try:
            with opener(url, timeout=PROGRESS_TIMEOUT) as response:
                read_chunk = getattr(response, "read1", response.read)
                data = bytearray()
                next_progress = PROGRESS_BYTES
                while not stop.is_set():
                    chunk = read_chunk(64 * 1024)
                    if not chunk:
                        messages.put(bytes(data))
                        return
                    data.extend(chunk)
                    if len(data) > ASSET_SIZE:
                        raise ValueError(f"asset size exceeds {ASSET_SIZE} bytes")
                    if len(data) >= next_progress:
                        messages.put(None)
                        next_progress = len(data) + PROGRESS_BYTES
        except Exception as exc:
            messages.put(exc)

    deadline = time.monotonic() + SOURCE_TIMEOUT
    # DNS and some response reads can outlive urllib's socket timeout.
    Thread(target=read, name="openssh-fetch", daemon=True).start()
    try:
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                message = messages.get(timeout=min(PROGRESS_TIMEOUT, remaining))
            except Empty:
                if time.monotonic() >= deadline:
                    break
                raise TimeoutError("insufficient download progress in 6 seconds") from None
            if isinstance(message, Exception):
                raise message
            if message is not None:
                return message
        raise TimeoutError("45-second source budget exhausted")
    finally:
        stop.set()


def _cache_valid(out: Path) -> bool:
    try:
        return all(hashlib.sha256((out / name).read_bytes()).hexdigest() == expected
                   for name, expected in FILE_SHA256.items())
    except OSError:
        return False


def _install(data: bytes, out: Path) -> None:
    if len(data) != ASSET_SIZE:
        raise ValueError(f"asset size mismatch: got {len(data)}, expected {ASSET_SIZE} bytes")
    if hashlib.sha256(data).hexdigest() != ASSET_SHA256:
        raise ValueError("asset SHA-256 mismatch")
    out.mkdir(parents=True, exist_ok=True)
    with (zipfile.ZipFile(io.BytesIO(data)) as archive,
          tempfile.TemporaryDirectory(dir=out) as directory):
        staging = Path(directory)
        for name in FILE_SHA256:
            (staging / name).write_bytes(archive.read(f"OpenSSH-Win64/{name}"))
        if not _cache_valid(staging):
            raise ValueError("extracted file SHA-256 mismatch")
        for name in FILE_SHA256:
            (staging / name).replace(out / name)


def main(argv: list[str] | None = None, *, opener: Opener = urlopen) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--openssh", choices=("required", "skip"), default="required")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument(
        "--check", action="store_true", help="validate cached files without network",
    )
    args = parser.parse_args(argv)
    try:
        if args.check:
            if not _cache_valid(args.out):
                raise ValueError(f"cache missing or failed SHA-256 validation: {args.out}")
        elif args.openssh == "skip":
            SKIP_MARKER.write_text("OpenSSH skipped for development packaging.\n", encoding="ascii")
            print(f"OpenSSH skipped: {SKIP_MARKER}")
            return 0
        elif not _cache_valid(args.out):
            for index, url in enumerate(_sources(), start=1):
                try:
                    _install(_download(url, opener), args.out)
                    break
                except (OSError, ValueError, HTTPException, KeyError, zipfile.BadZipFile) as exc:
                    print(f"OpenSSH source {index}: {exc}", file=sys.stderr)
            else:
                raise ValueError("all OpenSSH sources failed")
        if not args.check and args.out.resolve() == DEFAULT_OUT.resolve():
            SKIP_MARKER.unlink(missing_ok=True)
    except (OSError, ValueError) as exc:
        print(f"OpenSSH: {exc}", file=sys.stderr)
        return 1
    print(f"OpenSSH {TAG} verified: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
