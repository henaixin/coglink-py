#!/usr/bin/env bash
# CogLink center 管理助手：登录一次，之后自动带 cookie + CSRF。
# 依赖：curl。会话文件：${COGLINK_ADMIN_STATE:-$HOME/.coglink-admin}/session
set -u

CENTER="${COGLINK_CENTER:-https://center.example.com:10083}"
STATE="${COGLINK_ADMIN_STATE:-$HOME/.coglink-admin}"
# $HOME 不可写时退到临时目录，不让权限问题挡住排障。
if ! mkdir -p "$STATE" 2>/dev/null; then
  STATE="${COGLINK_ADMIN_STATE:-${TMPDIR:-/tmp}/coglink-admin-$(id -u)}"
  mkdir -p "$STATE" 2>/dev/null || { echo "无法创建状态目录 $STATE" >&2; exit 1; }
fi
chmod 700 "$STATE" 2>/dev/null
JAR="$STATE/session"
CSRF="$STATE/csrf"

die() { echo "$1" >&2; exit 1; }

login() {
  local user="${COGLINK_ADMIN_USER:?需要 COGLINK_ADMIN_USER}"
  local pass="${COGLINK_ADMIN_PASSWORD:?需要 COGLINK_ADMIN_PASSWORD}"
  local body
  body=$(printf '{"username":"%s","password":"%s"}' "$user" "$pass")
  local resp status
  resp=$(curl -skS -c "$JAR" -o /tmp/.cg_login.$$ -w '%{http_code}' \
    -X POST "$CENTER/api/v1/admin/session" -H 'Content-Type: application/json' -d "$body")
  status=$resp
  if [ "$status" != "200" ]; then
    echo "登录失败（HTTP $status）：$(cat /tmp/.cg_login.$$)" >&2; rm -f /tmp/.cg_login.$$; exit 1
  fi
  python3 -c '
import json, sys
data = json.load(open(sys.argv[2]))
open(sys.argv[1], "w").write(data.get("csrf_token", ""))
print("登录成功，会话已保存")
' "$CSRF" /tmp/.cg_login.$$
  chmod 600 "$JAR" "$CSRF" 2>/dev/null
  rm -f /tmp/.cg_login.$$
}

call() {
  local method="$1" path="$2" data="${3:-}"
  [ -f "$JAR" ] || die "还没有登录：先跑 $0 login"
  local token=""
  [ -f "$CSRF" ] && token=$(cat "$CSRF")
  local args=(-skS -b "$JAR" -X "$method" "$CENTER$path" -H "X-CSRF-Token: $token")
  if [ -n "$data" ]; then args+=(-H 'Content-Type: application/json' -d "$data"); fi
  curl "${args[@]}"
  echo
}

cmd="${1:-}"; shift || true
case "$cmd" in
  login) login ;;
  ping) curl -skS -o /dev/null -w '{"ok":true,"status":%{http_code}}\n' "$CENTER/api/v1/admin/me" || die "连不上 $CENTER" ;;
  overview) call GET /api/v1/admin/overview ;;
  publish) call POST /api/v1/admin/kb/releases "$(printf '{"summary":"%s"}' "${1:-}")" ;;
  create-node) call POST /api/v1/admin/kb/nodes "$(printf '{"name":"%s"}' "${1:?需要节点名}")" ;;
  put-draft)
    path="${1:?需要知识库路径}"; file="${2:?需要本地文件}"
    rev=$(curl -skS -b "$JAR" "$CENTER/api/v1/admin/kb/draft" | python3 -c 'import json,sys;print(json.load(sys.stdin).get("revision",0))')
    python3 - "$path" "$file" "$rev" > /tmp/.cg_body.$$ <<'PY'
import base64, json, sys
path, filename, rev = sys.argv[1], sys.argv[2], int(sys.argv[3])
data = open(filename, "rb").read()
body = {"expected_revision": rev}
if filename.lower().endswith((".md", ".markdown", ".txt")):
    body["content"] = data.decode("utf-8", "replace")
else:
    body["content_base64"] = base64.b64encode(data).decode()
print(json.dumps(body))
PY
    call PUT "/api/v1/admin/kb/draft/files/$path" "$(cat /tmp/.cg_body.$$)"; rm -f /tmp/.cg_body.$$ ;;
  GET|POST|PUT|DELETE) call "$cmd" "${1:?需要 path}" "${2:-}" ;;
  *) echo "用法：$0 {login|ping|overview|publish|create-node|put-draft|GET|POST|PUT|DELETE} ..." >&2; exit 2 ;;
esac
