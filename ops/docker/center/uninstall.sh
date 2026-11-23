#!/usr/bin/env bash
# CogLink center @VERSION@ 卸载脚本：停容器，默认不动数据。
# 兼容 docker compose（插件）与 docker-compose（独立 v2 二进制）。
set -euo pipefail
cd "$(dirname "$0")"
HERE="$(pwd)"

command -v docker >/dev/null 2>&1 || { echo "docker not found" >&2; exit 1; }

COMPOSE=()
if docker compose version >/dev/null 2>&1; then
  COMPOSE=(docker compose)
elif command -v docker-compose >/dev/null 2>&1 \
     && docker-compose version >/dev/null 2>&1; then
  case "$(docker-compose version 2>/dev/null | head -1)" in
    *"version v1."*) echo "docker-compose 是 v1，本 compose.yaml 需要 v2" >&2; exit 1 ;;
  esac
  COMPOSE=(docker-compose)
else
  echo "未找到 compose v2（docker compose 或 docker-compose）" >&2
  exit 1
fi

"${COMPOSE[@]}" -f "$HERE/compose.yaml" down
if [ "${1:-}" = "--purge" ]; then
  echo "== --purge：删除 $HERE/data（不可恢复）"
  rm -rf "$HERE/data"
else
  echo "== 已停止服务，数据保留在 $HERE/data"
  echo "   要一并删除数据：./uninstall.sh --purge"
fi
