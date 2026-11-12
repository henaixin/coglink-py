#!/usr/bin/env bash
# 用「一个全新的 DSH 会话」执行某个席位（独立上下文，不继承主会话的任何历史）
#
# 实现方式：dsh headless —— 起一个独立进程、独立 profile、跑完即退，答案打到 stdout。
# 沙箱约束：DSH_HOME 必须指到工作区内，否则 profile 目录建不出来（EACCES）。
# 凭据：默认从 pi 的 models.json 里取 DeepSeek key；可用 DSH_SEAT_API_KEY 覆盖。
#
# 用法：
#   bash docs/workflow/seat-dsh.sh "<提示词>"
set -euo pipefail

REAL_HOME="$HOME"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DSH_BIN="$(command -v dsh || echo /usr/local/bin/dsh)"

if [[ "${1:-}" == "--version" ]]; then
  exec "$DSH_BIN" --version
fi

export DSH_HOME="$ROOT/.review-tmp/dsh-home"
mkdir -p "$DSH_HOME"

if [[ -z "${DSH_SEAT_API_KEY:-}" ]]; then
  export DEEPSEEK_API_KEY="$(python3 - "$REAL_HOME" <<'PY'
import json, sys
try:
    d = json.load(open(sys.argv[1] + "/.pi/agent/models.json"))
    print(d["providers"]["cc-switch-deep-seek"]["apiKey"])
except Exception:
    print("")
PY
)"
fi

exec "$DSH_BIN" headless "$@"
