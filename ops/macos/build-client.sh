#!/usr/bin/env sh
# Thin entry: locate Python, hand everything to tools/make_bundle.py. ASCII only.
set -eu
export MACOSX_DEPLOYMENT_TARGET=13.0
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if [ -f "$here/tools/make_bundle.py" ]; then root=$here; else root=$(CDPATH= cd -- "$here/../.." && pwd); fi
cd "$root"
if command -v uv >/dev/null 2>&1; then
  exec uv run --all-extras python tools/make_bundle.py --kind client --platform macos-arm64 "$@"
fi
exec python3 tools/make_bundle.py --kind client --platform macos-arm64 "$@"
