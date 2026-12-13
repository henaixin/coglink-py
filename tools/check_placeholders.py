"""Reject real endpoints in shipped artifacts (packaging, skills, examples).

Placeholder convention (CORE-80):

- IPv4 literals must stay inside the RFC 5737 documentation ranges
  (``192.0.2.0/24``, ``198.51.100.0/24``, ``203.0.113.0/24``) or loopback.
- URL hosts must be a placeholder domain (``example.com``/``*.example.com``,
  ``*.example.test``), a documentation/loopback address, a template
  (``<HOST>``, ``${VAR}``, ``%s``), or a known third-party host.

Only tracked files under ``ops/`` are scanned: that tree is what ships as the
release artifact. Historical records under ``docs/`` and ``specs/`` are out of
scope (see CORE-80).
"""

from __future__ import annotations

import argparse
import ipaddress
import re
import subprocess
from pathlib import Path, PurePosixPath

SCAN_PREFIX = PurePosixPath("ops")
TEXT_SUFFIXES = frozenset(
    {
        ".md",
        ".sh",
        ".ps1",
        ".yaml",
        ".yml",
        ".json",
        ".cmd",
        ".txt",
        ".toml",
        ".cfg",
        ".ini",
        ".xml",
        ".http",
    }
)
DOCUMENTATION_NETWORKS = (
    ipaddress.IPv4Network("192.0.2.0/24"),
    ipaddress.IPv4Network("198.51.100.0/24"),
    ipaddress.IPv4Network("203.0.113.0/24"),
)
ALLOWED_LOOPBACK = ipaddress.IPv4Network("127.0.0.0/8")
ALLOWED_HOSTS = frozenset(
    {
        "localhost",
        "example.com",
        "example.test",
        "host",
        # Third-party install/download endpoints referenced by the packaging docs.
        "astral.sh",
        "docker.m.daocloud.io",
        "docker.1ms.run",
        "github.com",
        "pypi.org",
        "objects.githubusercontent.com",
        "raw.githubusercontent.com",
        "files.pythonhosted.org",
    }
)
IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
URL_HOST = re.compile(r"https?://([^/\"'`\s>)|]+)")
TEMPLATE_CHARS = frozenset("<>{}%$*?")


def _allowed_ip(value: str) -> bool:
    address = ipaddress.IPv4Address(value)
    if address in ALLOWED_LOOPBACK or address.is_unspecified:
        return True
    return any(address in network for network in DOCUMENTATION_NETWORKS)


def _allowed_host(host: str) -> bool:
    if any(char in host for char in TEMPLATE_CHARS):
        return True
    name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    if name in ALLOWED_HOSTS or name.endswith(".example.com") or name.endswith(
        ".example.test"
    ):
        return True
    try:
        return _allowed_ip(name)
    except ValueError:
        return False


def _tracked_files(root: Path) -> list[PurePosixPath]:
    result = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, check=True, stdout=subprocess.PIPE
    )
    names = result.stdout.decode("utf-8", "surrogateescape").split("\0")
    files: list[PurePosixPath] = []
    for name in names:
        if not name:
            continue
        path = PurePosixPath(name)
        if path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        if path.parts[0] != SCAN_PREFIX.name:
            continue
        files.append(path)
    return files


def _violations(text: str) -> list[str]:
    found: list[str] = []
    for match in IPV4.finditer(text):
        if not _allowed_ip(match.group(0)):
            found.append(f"real IPv4 {match.group(0)}")
    for match in URL_HOST.finditer(text):
        if not _allowed_host(match.group(1)):
            found.append(f"real URL host {match.group(1)}")
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)

    problems = 0
    scanned = 0
    for relative in _tracked_files(args.root):
        path = args.root / relative
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        scanned += 1
        for lineno, line in enumerate(text.splitlines(), 1):
            for violation in _violations(line):
                problems += 1
                print(f"{relative}:{lineno}: {violation}")
    print(f"placeholder check: {scanned} files scanned, {problems} violations")
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main())
