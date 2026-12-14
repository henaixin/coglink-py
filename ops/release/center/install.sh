#!/usr/bin/env bash
# Deprecated on 2026-12-14. Use the v2 center package's ./install.sh for new deployments.
# Keep this v1 installer for troubleshooting and rollback of existing v1 deployments.
# CogLink center installer. Works from any directory; no network needed.
set -eu
cd "$(dirname "$0")"
HERE="$(pwd)"

echo "== [1/4] Checking docker"
command -v docker >/dev/null 2>&1 || { echo "docker not found"; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "docker compose v2 not found"; exit 1; }

echo "== [2/4] Loading image"
docker load -i "$HERE/images/coglink-center-1.0.0.tar"

echo "== [3/4] Preparing config and data"
mkdir -p "$HERE/data"
if [ ! -f "$HERE/center.yaml" ]; then
  cp "$HERE/center.yaml.example" "$HERE/center.yaml"
  echo "   created center.yaml from template"
fi

echo "== [4/4] Starting service"
docker compose -f "$HERE/compose.yaml" up -d
printf "   waiting for /admin/login "
for _ in $(seq 1 30); do
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 http://127.0.0.1:8080/admin/login || true)
  if [ "$code" = "200" ]; then
    echo
    echo "== OK: http://127.0.0.1:8080/admin/login (HTTP 200)"
    exit 0
  fi
  printf "."
  sleep 2
done
echo
echo "== WARN: service started but /admin/login did not return 200 in 60s"
echo "   check: docker logs coglink-center --tail 50"
exit 1
