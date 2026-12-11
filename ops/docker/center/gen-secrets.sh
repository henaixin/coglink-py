#!/usr/bin/env bash
# 生成部署期凭据：控制端 client id + client token、被控端 edge 登记令牌（R20）。
#
# 由 `install.sh` 在「首次安装」时调用；也可单独跑：
#   ./gen-secrets.sh --center-yaml ./center.yaml \
#                    --client-yaml ./client.yaml --edge-yaml ./edge.yaml \
#                    --data-dir ./data
#
# 写回规则：只改目标那一行，注释原样保留；值形如
#   center.yaml   tokens.client_id / tokens.client / tokens.edge_enroll
#   client.yaml   client.id / knowledge.node_id / credentials.token
#   edge.yaml     tokens.edge_token
#
# 纯 bash + awk + coreutils，不依赖 python：部署机只需要 docker 与 curl。
set +x
set -euo pipefail
umask 077

CENTER_YAML=""
CLIENT_YAML=""
EDGE_YAML=""
DATA_DIR=""
ADMIN_USER=""
ADMIN_PASSWORD=""
CENTER_URL=""
AS_JSON=0
SHOW_SECRETS=0
CENTER_INSTALL=0

usage() {
  cat <<'EOF'
用法：gen-secrets.sh --center-yaml <path> [选项]

  --center-yaml <f>     center.yaml（必填）：写 tokens.client_id / client / edge_enroll
  --client-yaml <f>     可选：写 client.id / knowledge.node_id / credentials.token
  --edge-yaml <f>       可选：写 tokens.edge_token
  --data-dir <d>        可选：把结果另存 <d>/credentials.txt（0600）
  --admin-user <u>      可选：一并记进 credentials.txt
  --admin-password <p>  可选：一并记进 credentials.txt
  --center-url <u>      可选：一并记进 credentials.txt
  --center-install      从 stdin 读取一行 edge 令牌（空行随机生成）及可选的 NUL 结尾管理员密码
  --json                只输出一行 JSON（显式机器可读，含 client_token / edge_token）
  --show-secrets        人类可读输出显示 client_token / edge_token / admin_password
  -h, --help            本帮助
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --center-yaml)    CENTER_YAML="${2:-}"; shift 2 ;;
    --client-yaml)    CLIENT_YAML="${2:-}"; shift 2 ;;
    --edge-yaml)      EDGE_YAML="${2:-}"; shift 2 ;;
    --data-dir)       DATA_DIR="${2:-}"; shift 2 ;;
    --admin-user)     ADMIN_USER="${2:-}"; shift 2 ;;
    --admin-password) ADMIN_PASSWORD="${2:-}"; shift 2 ;;
    --center-url)     CENTER_URL="${2:-}"; shift 2 ;;
    --center-install) CENTER_INSTALL=1; shift ;;
    --json)           AS_JSON=1; shift ;;
    --show-secrets)   SHOW_SECRETS=1; shift ;;
    -h|--help)        usage; exit 0 ;;
    *) echo "未知参数：$1" >&2; usage >&2; exit 2 ;;
  esac
done

[ -n "$CENTER_YAML" ] || { echo "缺少 --center-yaml" >&2; exit 2; }
[ -f "$CENTER_YAML" ] || { echo "center 配置不存在：$CENTER_YAML" >&2; exit 2; }

# ---------------------------------------------------------------- 生成原语

rand_hex() {  # $1 = 字节数
  od -An -tx1 -N"$1" /dev/urandom | tr -d ' \n'
}

#: ULID：10 位毫秒时间戳 + 16 位随机，Crockford Base32（与 `common/ids.py` 同形态）。
new_ulid() {
  local alphabet="0123456789ABCDEFGHJKMNPQRSTVWXYZ"
  local ts n out="" b i
  ts="$(date +%s%3N 2>/dev/null || true)"
  case "$ts" in
    *[!0-9]*|"") ts=$(( $(date +%s) * 1000 )) ;;
  esac
  n=$ts
  for i in 1 2 3 4 5 6 7 8 9 10; do
    out="${alphabet:$((n % 32)):1}${out}"
    n=$((n / 32))
  done
  for i in $(seq 1 16); do
    b="$(od -An -tu1 -N1 /dev/urandom | tr -d ' ')"
    out="${out}${alphabet:$((b % 32)):1}"
  done
  printf '%s' "$out"
}

# ---------------------------------------------------------------- yaml 读写

#: 取 `section.key` 的值（去掉引号），不存在则为空。
yaml_get() {
  awk -v s="$2" -v k="$3" '
    $0 ~ "^" s ":[[:space:]]*$" { inseg = 1; next }
    /^[^[:space:]#]/          { inseg = 0 }
    inseg && $0 ~ "^[[:space:]]+" k ":" {
      v = $0
      sub("^[[:space:]]+" k ":[[:space:]]*", "", v)
      sub(/(^|[[:space:]]+)#.*$/, "", v)
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", v)
      if (v ~ /^(~|null|Null|NULL)$/) v = ""
      gsub(/["\047]/, "", v)
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", v)
      print v
      exit
    }
  ' "$1"
}

#: `section.key` 是否存在（只看 key 行，不看值）。
yaml_has() {
  awk -v s="$2" -v k="$3" '
    $0 ~ "^" s ":[[:space:]]*$" { inseg = 1; next }
    /^[^[:space:]#]/          { inseg = 0 }
    inseg && $0 ~ "^[[:space:]]+" k ":" { found = 1; exit }
    END { exit(found ? 0 : 1) }
  ' "$1"
}

#: 写 `section.key = value`。
#: - key 已存在：就地替换，保留缩进与行尾注释（那行注释通常是现场说明）；
#: - key 不存在：插到该段**末尾**（下一个顶格行之前），不打断已有注释块；
#: - 整段不存在：文件末尾补一段。
yaml_set() {
  local f="$1" section="$2" key="$3" value="$4" tmp
  tmp="$(mktemp "${f}.XXXXXX")"
  cp -p -- "$f" "$tmp"

  if yaml_has "$f" "$section" "$key"; then
    printf '%s\n' "$value" | awk -v s="$section" -v k="$key" '
      FILENAME == "-" { v = $0; next }
      $0 ~ "^" s ":[[:space:]]*$" { inseg = 1; print; next }
      /^[^[:space:]#]/          { inseg = 0 }
      inseg && $0 ~ "^[[:space:]]+" k ":" {
        line = $0
        sub(/^[[:space:]]+/, "", line)
        rest = substr(line, length(k) + 2)
        cmt = ""
        p = index(rest, "#")
        if (p > 0) cmt = " " substr(rest, p)
        indent = $0
        sub(/[^[:space:]].*$/, "", indent)
        print indent k ": \"" v "\"" cmt
        inseg = 0
        next
      }
      { print }
    ' - "$f" >"$tmp"
  else
    printf '%s\n' "$value" | awk -v s="$section" -v k="$key" '
      FILENAME == "-" { v = $0; next }
      {
        if ($0 ~ "^" s ":[[:space:]]*$") { inseg = 1; print; next }
        if (inseg && /^[^[:space:]#]/) {
          print "  " k ": \"" v "\""
          inseg = 0
          inserted = 1
        }
        print
      }
      END {
        if (inseg) { print "  " k ": \"" v "\""; inserted = 1 }
        if (!inserted) {
          print ""
          print s ":"
          print "  " k ": \"" v "\""
        }
      }
    ' - "$f" >"$tmp"
  fi

  [ -s "$tmp" ] || { rm -f "$tmp"; return 1; }
  # 同目录替换：先落盘再 rename；临时文件已用 cp -p 继承目标权限/属主。
  sync -f "$tmp" 2>/dev/null || sync || true
  mv -f -- "$tmp" "$f"
}

# ---------------------------------------------------------------- 生成

unset EDGE_TOKEN
EDGE_TOKEN=""
if [ "$CENTER_INSTALL" -eq 1 ]; then
  if [ -n "$CLIENT_YAML" ] || [ -n "$EDGE_YAML" ] || [ "$SHOW_SECRETS" -eq 1 ]; then
    printf '%s\n' 'xx --center-install 不支持修改客户端配置或显示凭据' >&2
    exit 2
  fi
  IFS= read -r EDGE_TOKEN || true
  IFS= read -r -d '' ADMIN_PASSWORD || true
  if [ -n "$EDGE_TOKEN" ] && [[ ! "$EDGE_TOKEN" =~ ^edge_enroll-[0-9a-f]{32}$ ]]; then
    printf '%s\n' 'xx edge 登记令牌格式不合法，必须是 edge_enroll-<32 位小写十六进制>' >&2
    exit 2
  fi
  chmod 600 "$CENTER_YAML"
  CLIENT_ID="$(yaml_get "$CENTER_YAML" tokens client_id)"
  CLIENT_TOKEN="$(yaml_get "$CENTER_YAML" tokens client)"
else
  CLIENT_ID="$(new_ulid)"
  CLIENT_TOKEN="client-$(rand_hex 16)"
  yaml_set "$CENTER_YAML" tokens client_id "$CLIENT_ID"
  yaml_set "$CENTER_YAML" tokens client "$CLIENT_TOKEN"
fi
EDGE_TOKEN="${EDGE_TOKEN:-edge_enroll-$(rand_hex 16)}"

yaml_set "$CENTER_YAML" tokens edge_enroll "$EDGE_TOKEN"

CLIENT_NOTE=""
if [ -n "$CLIENT_YAML" ]; then
  if [ -f "$CLIENT_YAML" ]; then
    yaml_set "$CLIENT_YAML" client id "$CLIENT_ID"
    yaml_set "$CLIENT_YAML" knowledge node_id "$CLIENT_ID"
    yaml_set "$CLIENT_YAML" credentials token "$CLIENT_TOKEN"
    CLIENT_NOTE="已写入 $CLIENT_YAML"
  else
    CLIENT_NOTE="未找到 $CLIENT_YAML，已跳过（构建前把它和本文件放在一起）"
  fi
fi

EDGE_NOTE=""
if [ -n "$EDGE_YAML" ]; then
  if [ -f "$EDGE_YAML" ]; then
    yaml_set "$EDGE_YAML" tokens edge_token "$EDGE_TOKEN"
    EDGE_NOTE="已写入 $EDGE_YAML"
  else
    EDGE_NOTE="未找到 $EDGE_YAML，已跳过（构建前把它和本文件放在一起）"
  fi
fi

if [ -n "$DATA_DIR" ]; then
  mkdir -p "$DATA_DIR"
  chmod 700 "$DATA_DIR" 2>/dev/null || true
  CRED="$DATA_DIR/credentials.txt"
  (
    umask 077
    {
      echo "# CogLink 部署凭据（$(date '+%Y-%m-%d %H:%M:%S')）—— 只在本机保存，勿随包分发"
      echo "# 改 token = 改 center.yaml / client.yaml / edge.yaml 后重启 center"
      if [ -n "$CENTER_URL" ]; then echo "center_url=$CENTER_URL"; fi
      if [ -n "$ADMIN_USER" ]; then echo "admin_user=$ADMIN_USER"; fi
      if [ -n "$ADMIN_PASSWORD" ]; then printf 'admin_password=%s\n' "$ADMIN_PASSWORD"; fi
      if [ -n "$CLIENT_ID" ]; then echo "client_id=$CLIENT_ID"; fi
      if [ -n "$CLIENT_TOKEN" ]; then echo "client_token=$CLIENT_TOKEN"; fi
      echo "edge_enroll_token=$EDGE_TOKEN"
    } >"$CRED"
  )
  chmod 600 "$CRED"
fi

if [ "$AS_JSON" -eq 1 ]; then
  printf '{"client_id":"%s","client_token":"%s","edge_token":"%s"}\n' \
    "$CLIENT_ID" "$CLIENT_TOKEN" "$EDGE_TOKEN"
  exit 0
fi

echo "   已生成部署凭据："
if [ -n "$CLIENT_ID" ]; then echo "     client_id   : $CLIENT_ID"; fi
if [ "$SHOW_SECRETS" -eq 1 ]; then
  echo "     client_token: $CLIENT_TOKEN"
  echo "     edge_token  : $EDGE_TOKEN"
  if [ -n "$ADMIN_PASSWORD" ]; then
    echo "     admin_password: $ADMIN_PASSWORD"
  fi
elif [ "$CENTER_INSTALL" -eq 0 ]; then
  echo "     client_token: [已隐藏；--show-secrets 显示]"
  echo "     edge_token  : [已隐藏；--show-secrets 显示]"
fi
if [ -n "$CLIENT_NOTE" ]; then echo "     $CLIENT_NOTE"; fi
if [ -n "$EDGE_NOTE" ]; then echo "     $EDGE_NOTE"; fi
if [ -n "$DATA_DIR" ]; then echo "     汇总文件    : $DATA_DIR/credentials.txt（0600）"; fi
echo "   注意：默认不打印 token；改完需重启 center 才会把 tokens.* 同步进库。"
