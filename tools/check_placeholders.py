"""Reject real endpoints in tracked release inputs and CogLink release packages.

Check git-tracked packaging inputs copied by the release exporters.
Check text in CogLink ZIPs and unpacked packages under dist/ and packages/,
or in the build output selected by --packages. Edge packages may contain site
hostnames and tokens. IPv4 literals in all packages must be documentation or
loopback addresses, with 0.0.0.0 reserved for bind configuration.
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
# Exact provider hosts used to install dependencies and connect to DashScope.
PUBLIC_HOSTS = {
    "docs.astral.sh": "uv installation documentation",
    "pypi.org": "Python Package Index",
    "dashscope.aliyuncs.com": "DashScope API (China)",
    "dashscope-intl.aliyuncs.com": "DashScope API (international)",
}
# Angle brackets, variable references and format specifiers are template syntax.
TEMPLATE_HOST = re.compile(r"<[\w-]+>|\$\{[A-Za-z_]\w*\}|\$[A-Za-z_]\w*|%s|host\[:port\]")
TEMPLATE_PORT = re.compile(r":(?:[0-9]+|\$?\{[A-Za-z_]\w*\}|<[\w-]+>)$")
WORKSPACE_HOST = "{WorkspaceId}.cn-beijing.maas.aliyuncs.com"  # Unbound DashScope workspace.
# Shell scheme globs and prefix removal do not specify an endpoint.
SHELL_SCHEME = re.compile(r"\$\{[A-Za-z_]\w*##?https?://\}|https?://\?\*(?=\s|$)")
# User-agent versions are not IPv4 literals.
IPV4 = re.compile(r"(?<!Chrome/)(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?!\w|\.\d)")
URL_HOST = re.compile(r"\b(?:https?|wss?)://([^/\"'`\s),;|，）：。]+)", re.IGNORECASE)
HOST_FIELD = re.compile(
    r"(?:^\s*|[{,]\s*)(?:[\"'](?:host|hostname|server_name|domain)[\"']|"
    r"(?:host|hostname|server_name|domain))\s*[:=]\s*[\"']?((?:\$?\{[A-Za-z_]\w*\}|[^\"'`\s,}])+)",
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
# Match the exporter/verifier contract in common/config.py without project dependencies.
ADMIN_TOKEN_PLACEHOLDER = re.compile(
    r"\s*admin_token:\s*(?:admin-0{32}|'admin-0{32}'|\"admin-0{32}\")\s*"
)
# V1 source mappings come from release-v1.yaml. V2 skill and CA inputs are
# copied by export_skills_v2.py and build_center_package.py.
SHIPPED_INPUTS = tuple(
    PurePosixPath("ops/packaging") / name
    for name in (
        "AGENT-INSTALL.md",
        "client.yaml",
        "certs",
        "mcp",
        "skills",
        "install.sh",
        "start.sh",
        "start.cmd",
        "admin",
        "admin-skill",
    )
)
PACKAGE_PREFIXES = ("CogLink-Center-", "CogLink-Client-", "CogLink-Admin-", "CogLink-Edge-")


def _allowed_ip(value: str) -> bool:
    try:
        address = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError:
        return False
    return (
        address.is_unspecified
        or address.is_loopback
        or any(address in network for network in DOCUMENTATION_NETWORKS)
    )


def _allowed_host(authority: str) -> bool:
    name = authority if authority == "host[:port]" else TEMPLATE_PORT.sub("", authority)
    name = name.removesuffix(".")
    return (
        name.lower() in PUBLIC_HOSTS
        or name.lower() == "localhost"  # Local loopback hostname.
        or name.lower() == "center.example.invalid"  # Client and Admin configuration template.
        or name == WORKSPACE_HOST
        or bool(TEMPLATE_HOST.fullmatch(name))
        or bool(DOMAIN.fullmatch(name.lower()))
        or _allowed_ip(name)
    )


def _tracked_files(root: Path) -> Iterator[PurePosixPath]:
    result = subprocess.run(
        ["git", "ls-files", "--cached", "-z"], cwd=root, check=True, stdout=subprocess.PIPE
    )
    for name in result.stdout.decode("utf-8", "surrogateescape").split("\0"):
        if not name:
            continue
        path = PurePosixPath(name)
        if path.suffix.lower() in TEXT_SUFFIXES and any(
            path.is_relative_to(source) for source in SHIPPED_INPUTS
        ):
            yield path


def _scan_text(filename: str, text: str, *, edge: bool = False, admin_config: bool = False) -> int:
    problems = 0
    for lineno, line in enumerate(text.splitlines(), 1):
        for match in IPV4.finditer(line):
            if not _allowed_ip(match[0]):
                print(f"{filename}:{lineno}: real IPv4 {match[0]}")
                problems += 1
        if edge:
            continue
        for match in URL_HOST.finditer(SHELL_SCHEME.sub("", line)):
            # Userinfo or a query can carry credentials.
            host = re.split(r"[?#]", match[1], maxsplit=1)[0].rsplit("@", 1)[-1]
            if not host.startswith("<") and not re.search(r":<[\w-]+>$", host):
                host = host.removesuffix(">")
            if not _allowed_host(host):
                print(f"{filename}:{lineno}: real URL host {host}")
                problems += 1
        for match in HOST_FIELD.finditer(line):
            host = match[1]
            if not _allowed_host(host):
                print(f"{filename}:{lineno}: real host {host}")
                problems += 1
        if admin_config and ADMIN_TOKEN_PLACEHOLDER.fullmatch(line):
            continue
        if RELEASE_TOKEN.search(line) or TOKEN_FIELD.search(line):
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
    admin = path.name.startswith("CogLink-Admin-")
    print(f"Scanning package: {path}")
    problems = 0
    try:
        if path.is_dir():
            for member in sorted(path.rglob("*")):
                if member.is_file() and member.suffix.lower() in TEXT_SUFFIXES:
                    problems += _scan_text(
                        str(member),
                        member.read_text(encoding="utf-8"),
                        edge=edge,
                        admin_config=admin
                        and member.parent == path
                        and member.name == "admin.yaml",
                    )
        else:
            with zipfile.ZipFile(path) as bundle:
                for entry in bundle.infolist():
                    member = PurePosixPath(entry.filename)
                    if not entry.is_dir() and member.suffix.lower() in TEXT_SUFFIXES:
                        problems += _scan_text(
                            f"{path}!{entry.filename}",
                            bundle.read(entry).decode("utf-8"),
                            edge=edge,
                            admin_config=admin
                            and member.parts
                            in {
                                ("admin.yaml",),
                                (path.stem, "admin.yaml"),
                            },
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
