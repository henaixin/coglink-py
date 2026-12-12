#!/usr/bin/env bash
# 生成 v2 导出唯一输入 data/center-info.yaml（契约 docs/delivery/package-contract-v2.md §4）。
#
# 由 `install.sh` 在首次安装成功后调用；也可单独运行：
#   ./gen-center-info.sh --center-yaml ./center.yaml \
#                        --ca-file /path/to/site-ca.crt --server-cert-file /path/to/fullchain.pem \
#                        --admin-token-file /run/coglink-admin.token \
#                        --version 1.2.3 --out ./data/center-info.yaml
#
# 设计约束：
#   - 只读 center.yaml 的 tokens.*；client / edge 令牌一律复用，不生成、不轮换。
#   - admin token 必须由 `coglink-center create-admin-token` 在 center 运行后签发，
#     再以 0600 文件传入；本脚本不接触数据库，也不在 stdout/日志打印任何令牌或 CA。
#   - 已有 center-info.yaml 默认不覆盖；--verify 只比较输入是否一致，--force 才允许重写。
#   - 不依赖 Python；发现站点证书时使用 OpenSSL 校验证书链。
set +x
set -euo pipefail

SCHEMA="coglink.center-info/v1"
API_VERSION="v1"

CENTER_YAML=""
CA_FILE=""
SERVER_CERT_FILE="${CENTER_TLS_CERT_FILE:-}"
ALLOW_CA_MISMATCH=0
ADMIN_TOKEN_FILE=""
OUT=""
VERSION=""
CENTER_ID=""
CENTER_ID_GIVEN=0
PUBLIC_URL=""
FORCE=0
VERIFY=0
VALIDATE=0
REFRESH_VERSION=0

usage() {
  cat <<'EOF'
用法：gen-center-info.sh --center-yaml <f> [--ca-file <f>] [--out <f>] [选项]

  --center-yaml <f>       center.yaml（必填）
  --ca-file <f>           站点信任锚 PEM；省略时仅使用通过站点证书链校验的候选 CA
  --server-cert-file <f>  站点 TLS 证书链 PEM（叶证书在首位；也可用 CENTER_TLS_CERT_FILE）
  --allow-ca-mismatch     显式允许证书链校验失败，并在 stderr 警告
  --out <f>               center-info.yaml 输出路径（生成 / --verify 必填；--validate 可省略）
  --version <v>           本次 center 发布版本（生成 / --validate 必填）
  --center-id <ulid>      指定 26 位 ULID；省略时生成新值
  --public-url <url>      覆盖 center.yaml 的 server.public_url（必须是 https）
  --admin-token-file <f>  admin Bearer token（兼容旧配置；文件只含一行）
  --validate              只校验输入，不写文件、不需要 admin token
  --verify                校验已有 center-info.yaml 与本次输入是否一致
  --refresh-version       配合 --verify：更新版本，并清除已取消配置的 client_token
  --force                 允许覆盖已有 center-info.yaml（默认拒绝）
  -h, --help              本帮助
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --center-yaml)      CENTER_YAML="${2:-}"; shift 2 ;;
    --ca-file)          CA_FILE="${2:-}"; shift 2 ;;
    --server-cert-file) SERVER_CERT_FILE="${2:-}"; shift 2 ;;
    --allow-ca-mismatch) ALLOW_CA_MISMATCH=1; shift ;;
    --admin-token-file) ADMIN_TOKEN_FILE="${2:-}"; shift 2 ;;
    --out)              OUT="${2:-}"; shift 2 ;;
    --version)          VERSION="${2:-}"; shift 2 ;;
    --center-id)        CENTER_ID="${2:-}"; CENTER_ID_GIVEN=1; shift 2 ;;
    --public-url)       PUBLIC_URL="${2:-}"; shift 2 ;;
    --validate)         VALIDATE=1; shift ;;
    --verify)           VERIFY=1; shift ;;
    --refresh-version)  REFRESH_VERSION=1; shift ;;
    --force)            FORCE=1; shift ;;
    -h|--help)          usage; exit 0 ;;
    *) echo "未知参数：$1" >&2; usage >&2; exit 2 ;;
  esac
done

fail() { printf 'xx %s\n' "$*" >&2; exit 1; }
warn() { printf '!! %s\n' "$*" >&2; }

[ -n "$CENTER_YAML" ] || { echo "缺少 --center-yaml" >&2; exit 2; }
if [ -z "$OUT" ] && { [ "$VALIDATE" -eq 0 ] || [ "$VERIFY" -eq 1 ]; }; then
  echo "缺少 --out" >&2
  exit 2
fi
[ -f "$CENTER_YAML" ] || fail "center 配置不存在：$CENTER_YAML"
[ "$VERIFY" -eq 1 ] || [ -n "$VERSION" ] || fail "缺少 --version"
[ "$REFRESH_VERSION" -eq 0 ] || [ -n "$VERSION" ] || fail "--refresh-version 需要 --version"
[ "$REFRESH_VERSION" -eq 0 ] || [ "$VERIFY" -eq 1 ] \
  || fail "--refresh-version 只能与 --verify 一起使用"

# ---------------------------------------------------------------- yaml 读取

#: 取 `section.key` 的值（去掉引号），不存在则为空。
yaml_get() {
  awk -v s="$2" -v k="$3" -v presence="${4:-0}" '
    $0 ~ "^" s ":[[:space:]]*$" { inseg = 1; next }
    /^[^[:space:]#]/          { inseg = 0 }
    inseg && $0 ~ "^[[:space:]]+" k ":" {
      if (presence) { print 1; exit }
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

#: 取顶层 `key: value`（只用于 schema）。
yaml_top_get() {
  awk -v k="$2" '
    $0 ~ "^" k ":" {
      v = $0
      sub("^" k ":[[:space:]]*", "", v)
      sub(/[[:space:]]+#.*$/, "", v)
      gsub(/["\047]/, "", v)
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", v)
      print v
      exit
    }
  ' "$1"
}

#: 取 `tls.ca_pem: |` 块内容（去掉 4 空格缩进，保留原样）。
yaml_ca() {
  awk '
    /^tls:[[:space:]]*$/ { intls = 1; next }
    intls && /^[^[:space:]#]/ { intls = 0 }
    intls && /^[[:space:]]+ca_pem:[[:space:]]*\|/ { inca = 1; next }
    inca {
      if ($0 ~ /^[[:space:]]*$/) { print ""; next }
      if ($0 ~ /^    /) { print substr($0, 5); next }
      inca = 0
    }
  ' "$1"
}

# ---------------------------------------------------------------- 校验

valid_ulid() { [[ "$1" =~ ^[0-7][0-9A-HJKMNP-TV-Z]{25}$ ]]; }

valid_version() {
  local v="$1"
  [ -n "$v" ] || return 1
  case "$v" in *..*) return 1 ;; esac
  case "$v" in *[!A-Za-z0-9._+-]*) return 1 ;; esac
  case "${v:0:1}" in [A-Za-z0-9]) return 0 ;; *) return 1 ;; esac
}

#: 客户端身份：兼容存量 `config-client` / 43 字符等写法，只要求非空且可安全放入 YAML。
valid_client_id() {
  case "$1" in ""|*[[:space:]]*|*\"*|*\\*) return 1 ;; esac
  return 0
}

#: 令牌要能安全地放进双引号 YAML：非空、>=20 字符、无空白/引号/反斜杠。
valid_secret() {
  local v="$1"
  [ "${#v}" -ge 20 ] || return 1
  case "$v" in *[!A-Za-z0-9._~+/=-]*) return 1 ;; esac
  return 0
}

valid_public_url() {
  local url="$1" netloc port
  case "$url" in https://*) ;; *) return 1 ;; esac
  netloc="${url#https://}"
  [ -n "$netloc" ] || return 1
  case "$netloc" in :*) return 1 ;; esac
  case "$netloc" in *[/?#@[:space:]]*) return 1 ;; esac
  case "$netloc" in
    \[*\]) : ;;
    *:*)
      port="${netloc##*:}"
      case "$port" in ''|*[!0-9]*) return 1 ;; esac
      [ "$port" -ge 1 ] && [ "$port" -le 65535 ] || return 1
      ;;
  esac
  return 0
}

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

# ---------------------------------------------------------------- 输入

CLIENT_ID="$(yaml_get "$CENTER_YAML" tokens client_id)"
CLIENT_TOKEN="$(yaml_get "$CENTER_YAML" tokens client)"
EDGE_TOKEN="$(yaml_get "$CENTER_YAML" tokens edge_enroll)"

if [ -z "$CLIENT_ID" ]; then
  CLIENT_ID="config-client"
  warn "center.yaml 未设置 tokens.client_id，使用兼容身份 config-client（与 tokens_sync 一致；不修改 center.yaml，不打印任何令牌）"
fi
valid_client_id "$CLIENT_ID" || fail "center.yaml 缺少合法的 tokens.client_id"
if [ -n "$CLIENT_TOKEN" ]; then
  valid_secret "$CLIENT_TOKEN" || fail "center.yaml 缺少合法的 tokens.client"
else
  warn "center.yaml 未预设 tokens.client；center-info.yaml 省略控制端令牌"
fi
valid_secret "$EDGE_TOKEN" || fail "center.yaml 缺少合法的 tokens.edge_enroll"

if [ -z "$PUBLIC_URL" ]; then
  PUBLIC_URL="$(yaml_get "$CENTER_YAML" server public_url)"
fi
valid_public_url "$PUBLIC_URL" \
  || fail "server.public_url 必须是无路径/账号的绝对 https URL：${PUBLIC_URL:-<空>}"
NETLOC="${PUBLIC_URL#https://}"

if [ "$CENTER_ID_GIVEN" -eq 1 ]; then
  valid_ulid "$CENTER_ID" || fail "--center-id 必须是 26 位 ULID"
fi

if [ "$VERIFY" -eq 0 ]; then
  valid_version "$VERSION" || fail "版本号不合法：${VERSION:-<空>}"
fi

# 离线读取站点证书，避免把网络探测结果当成信任来源。
DEPLOY_DIR="$(dirname "$CENTER_YAML")"
if [ -z "$SERVER_CERT_FILE" ]; then
  SERVER_CERT_FILE="$(yaml_get "$CENTER_YAML" tls cert_file)"
  case "$SERVER_CERT_FILE" in
    /*|'') ;;
    *) SERVER_CERT_FILE="$DEPLOY_DIR/$SERVER_CERT_FILE" ;;
  esac
fi
if [ -z "$SERVER_CERT_FILE" ]; then
  for cert in "$DEPLOY_DIR/server.crt" "$DEPLOY_DIR/certs/server.crt"; do
    if [ -f "$cert" ]; then SERVER_CERT_FILE="$cert"; break; fi
  done
fi
SITE_CA_FILE=""
if [ -n "$SERVER_CERT_FILE" ]; then
  [ -f "$SERVER_CERT_FILE" ] || fail "站点 TLS 证书文件不存在：$SERVER_CERT_FILE"
  command -v openssl >/dev/null || fail "校验站点 TLS 证书需要 openssl"
  SITE_CA_FILE="$(dirname "$SERVER_CERT_FILE")/ca.crt"
fi
if [ -z "$CA_FILE" ]; then
  [ -n "$SERVER_CERT_FILE" ] || fail "缺少 --ca-file；请指定站点 CA PEM"
  CA_FILE="$DEPLOY_DIR/certs/coglink-center-ca.crt"
  if [ ! -f "$CA_FILE" ]; then CA_FILE="$SITE_CA_FILE"; fi
fi
[ -f "$CA_FILE" ] || fail "CA 文件不存在：$CA_FILE；请用 --ca-file 指定站点 CA PEM"
CA_PEM="$(cat "$CA_FILE")"
[ -n "$CA_PEM" ] || fail "CA 文件为空：$CA_FILE"
case "$CA_PEM" in *"BEGIN CERTIFICATE"*) : ;; *) fail "CA 文件缺少 PEM CERTIFICATE 块：$CA_FILE" ;; esac
case "$CA_PEM" in *"END CERTIFICATE"*) : ;; *) fail "CA 文件缺少 PEM CERTIFICATE 块：$CA_FILE" ;; esac
case "$CA_PEM" in *"PRIVATE KEY"*) fail "CA 文件不得包含私钥：$CA_FILE" ;; esac
case "$CA_PEM" in *"BEGIN TRUSTED CERTIFICATE"*) fail "CA 文件请使用标准 PEM CERTIFICATE 块：$CA_FILE" ;; esac

cert_fingerprint() {
  local result
  result="$(openssl x509 -in "$1" -noout -fingerprint -sha256 2>/dev/null)" || return 1
  printf '%s\n' "${result#*=}"
}

# -trusted 仅信任候选 PEM，-untrusted 提供反代证书链中的中间证书。
if [ -n "$SERVER_CERT_FILE" ]; then
  server_fp="$(cert_fingerprint "$SERVER_CERT_FILE")" || fail "站点 TLS 证书 PEM 无法解析"
  ca_fp="$(cert_fingerprint "$CA_FILE")" || fail "CA 文件 PEM 无法解析：$CA_FILE"
  server_pem="$(openssl x509 -in "$SERVER_CERT_FILE" -outform PEM 2>/dev/null)" \
    || fail "站点 TLS 证书 PEM 无法解析"
  # -partial_chain 也能直接信任叶证书。忽略 PEM 折行和空白，检查整个 CA bundle。
  if awk '
    /-----BEGIN CERTIFICATE-----/ { body = ""; in_cert = 1; next }
    /-----END CERTIFICATE-----/ {
      if (NR == FNR) leaf = body
      else if (body == leaf) found = 1
      in_cert = 0
    }
    in_cert { gsub(/[[:space:]]/, ""); body = body $0 }
    END { exit !found }
  ' <(printf '%s\n' "$server_pem") "$CA_FILE"; then
    fail "CA 文件含有站点叶证书；请提供站点 CA PEM（叶证书 SHA-256=$server_fp）"
  fi
  if ! openssl verify -partial_chain -purpose sslserver -trusted "$CA_FILE" \
      -untrusted "$SERVER_CERT_FILE" <(printf '%s\n' "$server_pem") >/dev/null 2>&1; then
    # 若证书链含签发证书，或运维提供了同目录的 ca.crt，可报告签发者指纹。
    issuer_fp=""
    issuer_pem="$(awk '/BEGIN CERTIFICATE/ {n++} n == 2 {print} n == 2 && /END CERTIFICATE/ {exit}' \
      "$SERVER_CERT_FILE")"
    if [ -n "$issuer_pem" ] && openssl verify -partial_chain \
        -trusted <(printf '%s\n' "$issuer_pem") <(printf '%s\n' "$server_pem") >/dev/null 2>&1; then
      issuer_fp="$(cert_fingerprint <(printf '%s\n' "$issuer_pem"))"
    elif [ -f "$SITE_CA_FILE" ] && openssl verify -partial_chain -trusted "$SITE_CA_FILE" \
        <(printf '%s\n' "$server_pem") >/dev/null 2>&1; then
      issuer_fp="$(cert_fingerprint "$SITE_CA_FILE")"
    fi
    message="站点 TLS 证书链校验失败；候选 CA SHA-256=$ca_fp"
    if [ -n "$issuer_fp" ]; then
      message="$message；站点签发证书 SHA-256=$issuer_fp"
    else
      message="$message；站点叶证书 SHA-256=$server_fp（缺少签发证书，无法获取其指纹）"
    fi
    [ "$ALLOW_CA_MISMATCH" -eq 1 ] || fail "$message"
    warn "警告（--allow-ca-mismatch）：$message"
  fi
else
  if [ "$CA_FILE" -ef "$DEPLOY_DIR/certs/coglink-center-ca.crt" ]; then
    warn "警告：找不到站点 TLS 证书，未校验证书链，正在使用交付包内 CA：$CA_FILE"
  else
    warn "警告：找不到站点 TLS 证书，未校验证书链，正在使用指定的 CA：$CA_FILE"
  fi
  warn "用 --server-cert-file 或 CENTER_TLS_CERT_FILE 指定站点证书链以启用校验"
fi

ADMIN_TOKEN="$(yaml_get "$CENTER_YAML" tokens admin)"
if [ -n "$ADMIN_TOKEN" ]; then
  [[ "$ADMIN_TOKEN" =~ ^admin-[0-9a-f]{32}$ && ! "$ADMIN_TOKEN" =~ ^admin-0{32}$ ]] \
    || fail "请在 center.yaml 的 tokens.admin 填入真实管理令牌"
elif [ "$VERIFY" -eq 0 ] && [ "$VALIDATE" -eq 0 ]; then
  [ -n "$ADMIN_TOKEN_FILE" ] || fail "缺少 tokens.admin 或 --admin-token-file"
  [ -f "$ADMIN_TOKEN_FILE" ] || fail "admin token 文件不存在：$ADMIN_TOKEN_FILE"
  _admin_lines="$(grep -c -v '^[[:space:]]*$' "$ADMIN_TOKEN_FILE" || true)"
  [ "$_admin_lines" -eq 1 ] || fail "admin token 文件必须只包含一行：$ADMIN_TOKEN_FILE"
  ADMIN_TOKEN="$(grep -v '^[[:space:]]*$' "$ADMIN_TOKEN_FILE" | head -1)"
  unset _admin_lines
  valid_secret "$ADMIN_TOKEN" || fail "admin token 格式不合法（至少 20 字符、无空白/引号）"
fi

# ---------------------------------------------------------------- 校验已有文件

check_existing() {
  [ -f "$OUT" ] || fail "center-info.yaml 不存在：$OUT（--verify 需要已有文件）"

  local existing_id existing_ca existing_admin
  existing_id="$(yaml_top_get "$OUT" center_id)"
  valid_ulid "$existing_id" || fail "已有 center-info.yaml 的 center_id 必须是 26 位 ULID"

  [ "$(yaml_top_get "$OUT" schema)" = "$SCHEMA" ] || fail "已有 center-info.yaml 的 schema 不符"
  [ "$(yaml_top_get "$OUT" api_version)" = "$API_VERSION" ] \
    || fail "已有 center-info.yaml 的 api_version 不符"

  [ "$(yaml_get "$OUT" server public_url)" = "$PUBLIC_URL" ] \
    || fail "已有 center-info.yaml 的 server.public_url 与 center.yaml 不一致"
  [ "$(yaml_get "$OUT" tokens client_id)" = "$CLIENT_ID" ] \
    || fail "已有 center-info.yaml 的 tokens.client_id 与 center.yaml 不一致"
  if [ -n "$CLIENT_TOKEN" ]; then
    [ "$(yaml_get "$OUT" tokens client_token)" = "$CLIENT_TOKEN" ] \
      || fail "已有 center-info.yaml 的 tokens.client_token 与 center.yaml 不一致"
  fi
  [ "$(yaml_get "$OUT" tokens edge_enroll_token)" = "$EDGE_TOKEN" ] \
    || fail "已有 center-info.yaml 的 tokens.edge_enroll_token 与 center.yaml 不一致"
  existing_admin="$(yaml_get "$OUT" tokens admin_token)"
  [ -n "$existing_admin" ] || fail "已有 center-info.yaml 缺少 tokens.admin_token"
  [ -z "$ADMIN_TOKEN" ] || [ "$existing_admin" = "$ADMIN_TOKEN" ] \
    || fail "已有 center-info.yaml 的 tokens.admin_token 与 center.yaml 不一致"

  existing_ca="$(yaml_ca "$OUT")"
  [ "$existing_ca" = "$CA_PEM" ] \
    || fail "已有 center-info.yaml 的 tls.ca_pem 与本次 CA 文件不一致"

  if [ "$CENTER_ID_GIVEN" -eq 1 ] && [ "$(yaml_top_get "$OUT" center_id)" != "$CENTER_ID" ]; then
    fail "已有 center-info.yaml 的 center_id 与 --center-id 不一致"
  fi
}

if [ "$VERIFY" -eq 1 ]; then
  check_existing
  stale_client_token=""
  if [ -z "$CLIENT_TOKEN" ]; then
    stale_client_token="$(yaml_get "$OUT" tokens client_token 1)"
  fi
  if [ "$REFRESH_VERSION" -eq 1 ] \
     && { [ "$(yaml_top_get "$OUT" version)" != "$VERSION" ] || [ -n "$stale_client_token" ]; }; then
    valid_version "$VERSION" || fail "版本号不合法：${VERSION:-<空>}"
    CENTER_ID="$(yaml_top_get "$OUT" center_id)"
    CENTER_ID_GIVEN=1
    ADMIN_TOKEN="$(yaml_get "$OUT" tokens admin_token)"
    valid_secret "$ADMIN_TOKEN" || fail "已有 center-info.yaml 的 tokens.admin_token 不合法"
    FORCE=1
    VERIFY=0
  elif [ -n "$stale_client_token" ]; then
    fail "已有 center-info.yaml 保留了已取消配置的控制端令牌；请加 --refresh-version 和 --version 清除"
  else
    echo "center-info 校验通过：$OUT"
    exit 0
  fi
fi

if [ "$VALIDATE" -eq 1 ]; then
  echo "center-info 输入校验通过"
  exit 0
fi

if [ -f "$OUT" ] && [ "$FORCE" -ne 1 ]; then
  fail "center-info.yaml 已存在；升级不覆盖。确认要重写请加 --force：$OUT"
fi

if [ "$CENTER_ID_GIVEN" -eq 0 ]; then
  CENTER_ID="$(new_ulid)"
fi

# ---------------------------------------------------------------- 写文件

OUT_DIR="$(dirname "$OUT")"
mkdir -p "$OUT_DIR"
chmod 700 "$OUT_DIR" 2>/dev/null || true

TMP="$(mktemp "${OUT}.XXXXXX")"
chmod 600 "$TMP"
trap 'rm -f "${TMP:-}"' EXIT

{
  printf 'schema: "%s"\n' "$SCHEMA"
  printf 'center_id: "%s"\n' "$CENTER_ID"
  printf 'version: "%s"\n' "$VERSION"
  printf 'api_version: "%s"\n' "$API_VERSION"
  printf 'generated_at: "%s"\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  printf 'server:\n'
  printf '  public_url: "https://%s"\n' "$NETLOC"
  printf '  client_ws_url: "wss://%s/ws/v1/client"\n' "$NETLOC"
  printf '  edge_ws_url: "wss://%s/ws/v1/edge"\n' "$NETLOC"
  printf '  api_url: "https://%s/api/v1"\n' "$NETLOC"
  printf '  edge_enroll_url: "https://%s/api/v1/edge/enroll"\n' "$NETLOC"
  printf 'tls:\n'
  printf '  verify: true\n'
  printf '  ca_pem: |\n'
  printf '%s\n' "$CA_PEM" | sed 's/^/    /'
  printf 'tokens:\n'
  printf '  client_id: "%s"\n' "$CLIENT_ID"
  if [ -n "$CLIENT_TOKEN" ]; then printf '  client_token: "%s"\n' "$CLIENT_TOKEN"; fi
  printf '  edge_enroll_token: "%s"\n' "$EDGE_TOKEN"
  printf '  admin_token: "%s"\n' "$ADMIN_TOKEN"
} >"$TMP"

mv -f "$TMP" "$OUT"
trap - EXIT
chmod 600 "$OUT"

# 只输出路径，不输出任何令牌 / CA 内容。
echo "center-info: $OUT"
