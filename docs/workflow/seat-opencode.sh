#!/usr/bin/env bash
# 在 DSH 容器里调用 opencode（@opencode/cli v2）
#
# 同样的道理：opencode 要往 XDG 目录写日志/状态，DSH 沙箱只允许写工作区，
# 所以把 XDG_{DATA,STATE,CONFIG,CACHE}_HOME 全部指到工作区内的副本，
# 并把真实 ~/.config/opencode/opencode.json（provider 配置）拷过来。
#
# 用法（一般由 wf.mjs 调用）：
#   bash docs/workflow/seat-opencode.sh "<提示词>"
#   OPENCODE_MODEL=deepseek/deepseek-v4-flash bash docs/workflow/seat-opencode.sh "..."
set -euo pipefail

REAL_HOME="$HOME"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
OC_BIN="$REAL_HOME/.nvm/versions/node/v24.21.0/bin/opencode"

if [[ ! -x "$OC_BIN" ]]; then
  echo "找不到 opencode：$OC_BIN（nvm 全局包里应该有 @opencode/cli）" >&2
  exit 127
fi

SBX="$ROOT/.review-tmp/opencode"
mkdir -p "$SBX/data" "$SBX/state" "$SBX/config/opencode" "$SBX/cache"
if [[ ! -f "$SBX/config/opencode/opencode.json" && -f "$REAL_HOME/.config/opencode/opencode.json" ]]; then
  cp "$REAL_HOME/.config/opencode/opencode.json" "$SBX/config/opencode/opencode.json"
fi

export XDG_DATA_HOME="$SBX/data"
export XDG_STATE_HOME="$SBX/state"
export XDG_CONFIG_HOME="$SBX/config"
export XDG_CACHE_HOME="$SBX/cache"

if [[ "${1:-}" == "--version" ]]; then
  exec "$OC_BIN" --version
fi

exec "$OC_BIN" run --format default \
  ${OPENCODE_MODEL:+--model "$OPENCODE_MODEL"} \
  -- "$@"
