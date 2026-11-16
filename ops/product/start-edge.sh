#!/usr/bin/env bash
# CogLink Edge launcher: enroll once, then run. Keep this window open.
# ASCII only.
set -u
cd "$(dirname "$0")"
chmod +x ./bin/coglink-edge 2>/dev/null
echo "=== Registering this device ==="
# enroll prints the device code and the 6-digit local password. That password is
# stored in device.json and is asked for by the controlling side when connecting.
./bin/coglink-edge enroll --config edge.yaml || { echo "enroll failed"; exit 1; }
echo
echo "=== Running. KEEP THIS WINDOW OPEN ==="
echo "Give the device code and local password above to whoever connects to this device."
exec ./bin/coglink-edge run --config edge.yaml
