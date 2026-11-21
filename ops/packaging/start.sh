#!/usr/bin/env bash
# Start coglink-edge in the foreground. Enrolls first if this host has no device.json.
set -eu
cd "$(dirname "$0")"
export COGLINK__AGENT__STATE_DIR="${COGLINK__AGENT__STATE_DIR:-$PWD/state}"
export COGLINK__LOGGING__DIR="${COGLINK__LOGGING__DIR:-$PWD/logs}"
mkdir -p "$COGLINK__AGENT__STATE_DIR" "$COGLINK__LOGGING__DIR"
if [ ! -f "$COGLINK__AGENT__STATE_DIR/device.json" ]; then
  echo "[start] no device.json, enrolling..."
  if ! ./bin/coglink-edge enroll; then
    echo "[start] enroll failed. If the center uses a self-signed cert, either"
    echo "        install that CA into the system trust store, or set"
    echo "        center.tls_verify: false in the edge config and rebuild."
    exit 1
  fi
fi
exec ./bin/coglink-edge run "$@"
