"""Reject real endpoints in tracked release inputs and CogLink release packages.

Check git-tracked text files in ops/ and Python files in src/ and tools/.
Also check text in CogLink ZIPs and unpacked packages under dist/ and packages/,
or in the build output selected by --packages. Edge packages may contain site
hostnames and tokens. IPv4 literals in all packages must be documentation or
loopback addresses.
"""

from __future__ import annotations

import argparse
import ipaddress
import re
import subprocess
import zipfile
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

TEXT_SUFFIXES = frozenset(
    {
        ".md",
        ".sh",
        ".ps1",
        ".yaml",
        ".yml",
        ".json",
        ".cmd",
        ".bat",
        ".txt",
        ".toml",
        ".cfg",
        ".ini",
        ".xml",
        ".http",
        ".py",
        ".env",
        ".conf",
        ".service",
        ".html",
        ".properties",
    }
)
DOCUMENTATION_NETWORKS = tuple(
    ipaddress.IPv4Network(cidr) for cidr in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")
)
DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)*example\.(?:com|net|org)")
TEMPLATE_HOST = re.compile(r"<[A-Z_][A-Z0-9_]*>|\$\{[A-Z_][A-Z0-9_]*\}|%s|host\[:port\]")
# User-agent versions are not IPv4 literals.
IPV4 = re.compile(r"(?<!Chrome/)(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?!\w|\.\d)")
URL_HOST = re.compile(r"\b(?:https?|wss?)://([^/\"'`\s),;|，）：。]+)", re.IGNORECASE)
HOST_FIELD = re.compile(
    r"(?<![\w-])[\"']?(?:host|hostname|server_name|domain)[\"']?\s*[:=]\s*"
    r"[\"']?(\$\{[A-Z_][A-Z0-9_]*\}|[\w.<%][^\"'`\s,;}，）：。]*)",
    re.IGNORECASE,
)
TOKEN_FIELD = re.compile(
    r"(?<![\w-])[\"']?(?:admin_token|client_token|edge_token|edge_enroll)[\"']?\s*[:=]\s*"
    r"[\"']?[a-zA-Z0-9_-]{43}(?![\w-])"
)
# The formats used by the release verifier. Report only the token type of violation.
RELEASE_TOKEN = re.compile(
    r"\b(?:edge_enroll|admin|client(?:_enroll)?)-[0-9a-f]{32}\b", re.IGNORECASE
)
PACKAGE_PREFIXES = ("CogLink-Center-", "CogLink-Client-", "CogLink-Admin-", "CogLink-Edge-")


def _allowed_ip(value: str) -> bool:
    try:
        address = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError:
        return False
    return address.is_loopback or any(address in network for network in DOCUMENTATION_NETWORKS)


def _allowed_host(authority: str) -> bool:
    name = authority
    port = re.search(r":\d+$", name)
    if port:
        name = name[: port.start()]
    if TEMPLATE_HOST.fullmatch(name):
        return True
    name = name.removesuffix(".")
    return bool(DOMAIN.fullmatch(name.lower())) or _allowed_ip(name)


def _tracked_files(root: Path) -> Iterator[PurePosixPath]:
    result = subprocess.run(
        ["git", "ls-files", "--cached", "-z"], cwd=root, check=True, stdout=subprocess.PIPE
    )
    for name in result.stdout.decode("utf-8", "surrogateescape").split("\0"):
        if not name:
            continue
        path = PurePosixPath(name)
        directory, suffix = path.parts[0], path.suffix.lower()
        if (directory == "ops" and suffix in TEXT_SUFFIXES) or (
            directory in {"src", "tools"} and suffix == ".py"
        ):
            yield path


def _scan_text(filename: str, text: str, *, edge: bool = False, package: bool = False) -> int:
    problems = 0
    for lineno, line in enumerate(text.splitlines(), 1):
        for match in IPV4.finditer(line):
            if not _allowed_ip(match[0]):
                print(f"{filename}:{lineno}: real IPv4 {match[0]}")
                problems += 1
        if edge:
            continue
        for match in URL_HOST.finditer(line):
            # Userinfo or a query can carry credentials.
            host = re.split(r"[?#]", match[1], maxsplit=1)[0].rsplit("@", 1)[-1]
            if not host.startswith("<"):
                host = host.removesuffix(">")
            if not _allowed_host(host):
                print(f"{filename}:{lineno}: real URL host {host}")
                problems += 1
        if package:
            for match in HOST_FIELD.finditer(line):
                if not _allowed_host(match[1]):
                    print(f"{filename}:{lineno}: real host {match[1]}")
                    problems += 1
        if package and (RELEASE_TOKEN.search(line) or TOKEN_FIELD.search(line)):
            print(f"{filename}:{lineno}: real release token")
            problems += 1
    return problems


def _is_package(path: Path) -> bool:
    return path.name.startswith(PACKAGE_PREFIXES) and (
        path.is_dir() or path.suffix.lower() == ".zip"
    )


def _packages(directory: Path) -> Iterator[Path]:
    if _is_package(directory):
        yield directory
    elif directory.is_dir():
        for path in sorted(directory.iterdir()):
            if not path.is_symlink():
                yield from _packages(path)


def _scan_package(path: Path) -> int:
    edge = path.name.startswith("CogLink-Edge-")
    print(f"Scanning package: {path}")
    problems = 0
    try:
        if path.is_dir():
            for member in sorted(path.rglob("*")):
                if member.is_file() and member.suffix.lower() in TEXT_SUFFIXES:
                    problems += _scan_text(
                        str(member), member.read_text(encoding="utf-8"), edge=edge, package=True
                    )
        else:
            with zipfile.ZipFile(path) as bundle:
                for entry in bundle.infolist():
                    suffix = PurePosixPath(entry.filename).suffix.lower()
                    if not entry.is_dir() and suffix in TEXT_SUFFIXES:
                        problems += _scan_text(
                            f"{path}!{entry.filename}",
                            bundle.read(entry).decode("utf-8"),
                            edge=edge,
                            package=True,
                        )
    except (OSError, UnicodeError, RuntimeError, NotImplementedError, zipfile.BadZipFile) as exc:
        print(f"{path}: unable to scan package ({type(exc).__name__})")
        return problems + 1
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--packages", type=Path, help="Scan this output and require packages")
    args = parser.parse_args(argv)

    try:
        files = list(_tracked_files(args.root))
    except (OSError, subprocess.CalledProcessError):
        print(f"{args.root}: unable to list tracked files")
        return 1
    output_dirs = (
        [args.root / args.packages]
        if args.packages is not None
        else [args.root / "dist", args.root / "packages"]
    )
    packages = [path for directory in output_dirs for path in _packages(directory)]
    problems = sum(_scan_package(path) for path in packages)
    if args.packages is not None and not packages:
        print(f"{output_dirs[0]}: no CogLink packages found")
        problems += 1
    for relative in files:
        path = args.root / relative
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            # A tracked path can be deleted in the working tree.
            continue
        except (OSError, UnicodeError) as exc:
            print(f"{relative}: unable to scan tracked file ({type(exc).__name__})")
            problems += 1
            continue
        problems += _scan_text(relative.as_posix(), text)
    print(
        f"placeholder check: {len(files)} tracked files, "
        f"{len(packages)} packages, {problems} violations"
    )
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main())
