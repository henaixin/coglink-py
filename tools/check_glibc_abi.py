"""Report the highest required GLIBC version in Linux ELF artifacts."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from struct import error as StructError
from tempfile import TemporaryDirectory
from zlib import error as ZlibError

from PyInstaller.archive.readers import CArchiveReader
from PyInstaller.loader.pyimod01_archive import ArchiveReadError

ELF_MAGIC = b"\x7fELF"
VERSION_PATTERN = r"[0-9]+(?:\.[0-9]+){1,2}"
VERSION_NEED = re.compile(rf"\bName: GLIBC_({VERSION_PATTERN})\s")
Version = tuple[int, ...]


def _version(text: str) -> Version:
    if not re.fullmatch(VERSION_PATTERN, text):
        raise argparse.ArgumentTypeError("expected a version such as 2.28 or 2.28.1")
    parts = tuple(int(part) for part in text.split("."))
    return parts + (0,) * (3 - len(parts))


def _format_version(version: Version | None) -> str:
    if version is None:
        return "none"
    parts = version if version[2] else version[:2]
    return "GLIBC_" + ".".join(map(str, parts))


def _elf_requirement(path: Path) -> Version | None:
    result = subprocess.run(
        ["readelf", "--wide", "--version-info", "--", str(path)],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "LC_ALL": "C"},
    )
    if result.stderr:
        raise ValueError(f"readelf reported a diagnostic: {result.stderr.strip()}")
    # The needs section lists imports. Definitions are exported ABI versions.
    _, _, needs = result.stdout.partition("Version needs section ")
    return max((_version(match) for match in VERSION_NEED.findall(needs)), default=None)


def _onefile_requirements(path: Path) -> Iterator[tuple[str, Version | None]]:
    try:
        archive = CArchiveReader(str(path))
    except (ArchiveReadError, StructError, ValueError) as exc:
        raise ValueError(f"cannot open PyInstaller archive: {exc}") from exc

    found_elf = False
    with TemporaryDirectory(prefix="coglink-glibc-") as directory:
        payload = Path(directory) / "member.elf"
        for name, (_, _, _, _, kind) in archive.toc.items():
            if kind not in {"b", "x"}:
                continue
            try:
                data = archive.extract(name)
                if not data.startswith(ELF_MAGIC):
                    continue
                found_elf = True
                payload.write_bytes(data)
                yield name, _elf_requirement(payload)
            except (
                OSError, ValueError, StructError, ZlibError, subprocess.CalledProcessError
            ) as exc:
                raise ValueError(f"cannot inspect archive member {name}: {exc}") from exc
    if not found_elf:
        raise ValueError("PyInstaller archive contains no ELF members")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=_version, default="2.28")
    parser.add_argument("--onefile", action="store_true", help="also require and scan CArchive")
    parser.add_argument("artifacts", type=Path, nargs="+")
    args = parser.parse_args(argv)

    failed = False
    for path in args.artifacts:
        try:
            with path.open("rb") as artifact:
                if artifact.read(len(ELF_MAGIC)) != ELF_MAGIC:
                    raise ValueError("expected a Linux ELF file")
            highest = _elf_requirement(path)
            source = "entry ELF"
            if args.onefile:
                for name, requirement in _onefile_requirements(path):
                    if requirement is not None and (highest is None or requirement > highest):
                        highest, source = requirement, name
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            print(f"{path.name}: ABI check failed: {exc}", file=sys.stderr)
            failed = True
            continue

        exceeds_baseline = highest is not None and highest > args.baseline
        print(
            f"{path.name}: actual={_format_version(highest)} ({source}) "
            f"baseline={_format_version(args.baseline)} "
            f"{'FAIL' if exceeds_baseline else 'PASS'}"
        )
        failed |= exceeds_baseline
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
