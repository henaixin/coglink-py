"""Reject tracked paths reserved for deployment credentials."""

import argparse
import subprocess
from pathlib import Path, PurePosixPath
from urllib.parse import quote


def blocked_path(filename: str) -> bool:
    path = PurePosixPath(filename.lower())
    return (
        bool({"deploy", "secrets"}.intersection(path.parts[:-1]))
        or path.name.endswith((".pem", ".key"))
        or path.name.startswith("site-b.")
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    result = subprocess.run(
        ["git", "ls-files", "-z"], cwd=args.root, check=True, stdout=subprocess.PIPE
    )
    violations = sorted(
        {
            name
            for name in result.stdout.decode("utf-8", "surrogateescape").split("\0")
            if blocked_path(name)
        }
    )
    for name in violations:
        escaped = quote(name, safe="/ ._-", errors="surrogateescape")
        print(f"::error file={escaped},line=1::Tracked deployment credential path")
    return int(bool(violations))


if __name__ == "__main__":
    raise SystemExit(main())
