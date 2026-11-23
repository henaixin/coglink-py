#!/usr/bin/env bash
# CogLink center @VERSION@ (arm64) 卸载脚本：停容器，默认不动数据。
set -eu
cd "$(dirname "$0")"
HERE="$(pwd)"
docker compose -f "$HERE/compose.yaml" down
if [ "${1:-}" = "--purge" ]; then
  echo "== --purge：删除 $HERE/data（不可恢复）"
  rm -rf "$HERE/data"
else
  echo "== 已停止服务，数据保留在 $HERE/data"
  echo "   要一并删除数据：./uninstall.sh --purge"
fi
