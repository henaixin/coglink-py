#!/usr/bin/env sh
# Thin entry: locate Python, hand everything to tools/make_bundle.py. ASCII only.
set -eu
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if [ -f "$here/tools/make_bundle.py" ]; then root=$here; else root=$(CDPATH= cd -- "$here/../.." && pwd); fi
cd "$root"
if command -v uv >/dev/null 2>&1; then
  exec uv run python tools/make_bundle.py --kind client --platform linux-x86_64 "$@"
fi
exec python3 tools/make_bundle.py --kind client --platform linux-x86_64 "$@"
