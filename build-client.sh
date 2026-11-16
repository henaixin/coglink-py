#!/usr/bin/env bash
# Build the CogLink client bundle for THIS machine. Platform is detected in Python.
set -eu
cd "$(dirname "$0")"
exec python3 tools/make_bundle.py --kind client "$@"
