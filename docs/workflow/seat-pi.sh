#!/usr/bin/env bash
# 在 DSH 容器里调用 pi（@earendil-works/pi-coding-agent）
#
# 为什么需要这层包装：pi 要往 $HOME/.pi 写锁文件和会话，而 DSH 的沙箱只允许写工作区。
# 所以把 HOME 指到工作区内的一份副本，配置（models/auth/settings）首次运行时从真实 HOME 拷过来。
#
# 用法（一般由 wf.mjs 调用）：
#   bash docs/workflow/seat-pi.sh "<提示词>"
#   PI_MODEL=deepseek/deepseek-v4-pro PI_THINKING=high bash docs/workflow/seat-pi.sh "..."
set -euo pipefail

REAL_HOME="$HOME"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PI_BIN="$REAL_HOME/.nvm/versions/node/v24.21.0/bin/pi"

if [[ ! -x "$PI_BIN" ]]; then
  echo "找不到 pi：$PI_BIN（nvm 全局包里应该有 @earendil-works/pi-coding-agent）" >&2
  exit 127
fi

if [[ "${1:-}" == "--version" ]]; then
  exec "$PI_BIN" --version
fi

SANDBOX_HOME="$ROOT/.review-tmp/pi-home"
if [[ ! -f "$SANDBOX_HOME/.pi/agent/models.json" ]]; then
  mkdir -p "$SANDBOX_HOME/.pi/agent"
  for f in models.json settings.json auth.json trust.json mcp.json; do
    [[ -f "$REAL_HOME/.pi/agent/$f" ]] && cp "$REAL_HOME/.pi/agent/$f" "$SANDBOX_HOME/.pi/agent/$f"
  done
fi

HOME="$SANDBOX_HOME" exec "$PI_BIN" -p --mode text --no-session \
  --model "${PI_MODEL:-cc-switch-deep-seek/deepseek-v4-flash}" \
  --thinking "${PI_THINKING:-off}" \
  "$@"
