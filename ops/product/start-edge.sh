#!/usr/bin/env bash
# CogLink Edge launcher: enroll once, then run. Keep this window open.
# ASCII only.
set -u
cd "$(dirname "$0")"
chmod +x ./bin/coglink-edge 2>/dev/null
echo "=== Registering this device ==="
./bin/coglink-edge enroll --config edge.yaml || { echo "enroll failed"; exit 1; }
echo
echo "=== Running. KEEP THIS WINDOW OPEN ==="
exec ./bin/coglink-edge run --config edge.yaml
