#!/usr/bin/env python3
"""Cross-compile and inspect the Windows x64 CogLink askpass helper."""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "build" / "askpass" / "win64"
NAME = "coglink-askpass.exe"
COMPILER = "x86_64-w64-mingw32-gcc"
_SYSTEM_DLLS = {"kernel32.dll", "msvcrt.dll"}


def validate(binary: Path, objdump: str) -> None:
    report = subprocess.run(
        [objdump, "-p", str(binary)], check=True, capture_output=True, text=True,
    ).stdout
    if not (
        re.search(r"file format\s+pei-x86-64\b", report)
        and re.search(r"^Magic\s+020b\s+\(PE32\+\)", report, re.M)
        and re.search(r"^Subsystem\s+0*3\s+\(Windows CUI\)", report, re.M)
    ):
        raise ValueError("askpass must be a Windows x64 PE32+ console executable")
    imports = {dll.lower() for dll in re.findall(r"DLL Name:\s*(\S+)", report)}
    if "kernel32.dll" not in imports or imports - _SYSTEM_DLLS:
        raise ValueError(f"unexpected askpass DLL imports: {', '.join(sorted(imports))}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args(argv)
    compiler = shutil.which(COMPILER)
    if not compiler:
        print(f"askpass: MinGW compiler {COMPILER} not found; install gcc-mingw-w64-x86-64",
              file=sys.stderr)
        return 1
    objdump = shutil.which("x86_64-w64-mingw32-objdump") or shutil.which("objdump")
    if not objdump:
        print("askpass: objdump not found; install MinGW binutils", file=sys.stderr)
        return 1
    out = args.out / NAME
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=out.parent) as directory:
            binary = Path(directory) / NAME
            subprocess.run(
                [compiler, "-O2", "-s", "-municode", str(ROOT / "tools" / "askpass" / "askpass.c"),
                 "-o", str(binary)], check=True,
            )
            validate(binary, objdump)
            sha256 = hashlib.sha256(binary.read_bytes()).hexdigest()
            binary.replace(out)
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        print(f"askpass: {exc}", file=sys.stderr)
        return 1
    print(f"{sha256}  {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
