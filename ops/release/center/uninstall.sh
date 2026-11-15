#!/usr/bin/env bash
# Stop the service. Data is kept unless --purge is given.
set -eu
cd "$(dirname "$0")"
docker compose -f "$(pwd)/compose.yaml" down
if [ "${1:-}" = "--purge" ]; then
  rm -rf ./data
  echo "data removed"
fi
