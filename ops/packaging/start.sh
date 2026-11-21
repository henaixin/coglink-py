#!/usr/bin/env bash
# Start coglink-edge in the foreground. Enrolls first if this host has no device.json.
set -eu
cd "$(dirname "$0")"
export COGLINK__AGENT__STATE_DIR="${COGLINK__AGENT__STATE_DIR:-$PWD/state}"
export COGLINK__LOGGING__DIR="${COGLINK__LOGGING__DIR:-$PWD/logs}"
mkdir -p "$COGLINK__AGENT__STATE_DIR" "$COGLINK__LOGGING__DIR"
if [ ! -f "$COGLINK__AGENT__STATE_DIR/device.json" ]; then
  echo "[start] no device.json, enrolling..."
  ./bin/coglink-edge enroll
fi
exec ./bin/coglink-edge run "$@"
