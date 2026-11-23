#!/usr/bin/env bash
# CogLink center 1.3.3 离线安装脚本（Docker Compose）。
# 可在任意目录执行，脚本会切到发布包根目录；不需要联网。
#
# 幂等：可重复执行。已存在的 center.yaml、data/secret_key、管理员都会保留。
#
# 可选环境变量：
#   ADMIN_PASSWORD      初始管理员密码（默认见 DEFAULT_ADMIN_PASSWORD）
#   SKIP_CLIENT_TOKEN=1 不自动补 tokens.client
#   WAIT_SECONDS        等待 /admin/login 就绪的秒数（默认 90）
#
# 首次部署会创建管理员 admin，登录后请立刻改密码。
set -euo pipefail

cd "$(dirname "$0")"
HERE="$(pwd)"

DEFAULT_ADMIN_PASSWORD="Corerain@coglink2026"
ADMIN_USER="admin"
ADMIN_PASSWORD="${ADMIN_PASSWORD:-$DEFAULT_ADMIN_PASSWORD}"
WAIT_SECONDS="${WAIT_SECONDS:-90}"

COMPOSE_FILE="$HERE/compose.yaml"
CONFIG="$HERE/center.yaml"
EXAMPLE="$HERE/center.yaml.example"
DATA_DIR="$HERE/data"
SECRET_KEY="$DATA_DIR/secret_key"
CONFIG_IN_CONTAINER="/etc/coglink/center.yaml"

log()  { printf '%s\n' "$*"; }
step() { printf '\n== [%s] %s\n' "$1" "$2"; }
warn() { printf '!! %s\n' "$*" >&2; }
die()  { printf 'xx %s\n' "$*" >&2; exit 1; }
trap 'warn "安装中断（第 ${LINENO} 行），请把上面的报错一起发出来"' ERR

# ---------------------------------------------------------------- [1/7]
step 1/7 "检查 docker / compose / curl"
command -v docker >/dev/null 2>&1 || die "未找到 docker，请先安装 Docker Engine"
command -v curl   >/dev/null 2>&1 || die "未找到 curl，无法探测服务就绪（yum install -y curl）"
[ -f "$COMPOSE_FILE" ] || die "缺少 compose.yaml，请在发布包根目录执行本脚本"

# compose v2：优先插件 docker compose，其次独立二进制 docker-compose。
# 脚本是非交互 shell，不受 ~/.bashrc 里 alias docker-compose='docker compose' 影响。
COMPOSE=()
if docker compose version >/dev/null 2>&1; then
  COMPOSE=(docker compose)
elif command -v docker-compose >/dev/null 2>&1 \
     && docker-compose version >/dev/null 2>&1; then
  case "$(docker-compose version 2>/dev/null | head -1)" in
    *"version v1."*) die "docker-compose 是 v1，本 compose.yaml 需要 v2，请升级" ;;
  esac
  COMPOSE=(docker-compose)
else
  die "未找到 compose v2：既没有 docker compose 插件，也没有可用的 docker-compose 二进制"
fi
dc() { "${COMPOSE[@]}" -f "$COMPOSE_FILE" "$@"; }
log "   compose: ${COMPOSE[*]}  ($(${COMPOSE[@]} version 2>/dev/null | head -1))"

# ---------------------------------------------------------------- [2/7]
step 2/7 "载入镜像"
case "$(uname -m)" in
  aarch64|arm64) ARCH=arm64 ;;
  x86_64|amd64)  ARCH=amd64 ;;
  *) die "不支持的 CPU 架构：$(uname -m)" ;;
esac

shopt -s nullglob
tars=( "$HERE"/images/coglink-center-*.tar )
shopt -u nullglob
[ "${#tars[@]}" -gt 0 ] || die "images/ 下没有 coglink-center-*.tar，发布包可能不完整"

IMAGE_TAR=""
for f in "${tars[@]}"; do
  case "$f" in *-"$ARCH".tar) IMAGE_TAR="$f"; break ;; esac
done
if [ -z "$IMAGE_TAR" ]; then
  [ "${#tars[@]}" -eq 1 ] || die "找不到本机架构($ARCH)的镜像包，现有：${tars[*]##*/}"
  IMAGE_TAR="${tars[0]}"
  warn "镜像包名不含架构，按单包处理：${IMAGE_TAR##*/}（本机 $ARCH）"
fi
log "   镜像包：${IMAGE_TAR##*/}（本机架构 $ARCH）"

if grep -q 'platform:' "$COMPOSE_FILE" \
   && ! grep -q "platform:[[:space:]]*linux/${ARCH}" "$COMPOSE_FILE"; then
  warn "compose.yaml 的 platform 与 $(uname -m) 不一致，容器可能起不来，请确认该字段"
fi

docker load -i "$IMAGE_TAR" | sed 's/^/   /'

# ---------------------------------------------------------------- [3/7]
step 3/7 "准备配置"
mkdir -p "$DATA_DIR"
if [ ! -f "$CONFIG" ]; then
  [ -f "$EXAMPLE" ] || die "缺少 center.yaml.example，无法生成配置"
  cp "$EXAMPLE" "$CONFIG"
  log "   已由 center.yaml.example 生成 center.yaml"
else
  log "   已存在 center.yaml，保留不覆盖"
fi

# 本 compose 只挂载 ./data:/data：镜像内不存在 /var/lib/coglink、/var/log/coglink，
# 也没有 /etc/coglink/secret_key。模板里的裸机路径会让 center 启动即退出并无限重启。
normalize_config() {
  local f="$1" backup
  if grep -qE '"/var/lib/coglink|"/etc/coglink/secret_key"|"/var/log/coglink"' "$f"; then
    backup="$f.bak.$(date +%Y%m%d%H%M%S)"
    cp -p "$f" "$backup"
    sed -i \
      -e 's#"/var/lib/coglink/#"/data/#g' \
      -e 's#"/etc/coglink/secret_key"#"/data/secret_key"#g' \
      -e 's#"/var/log/coglink"#"/data/logs"#g' \
      "$f"
    log "   已把容器内路径统一到 /data/*（备份 ${backup##*/}）"
  fi
}
normalize_config "$CONFIG"

# tokens.client 是可选字段（长度 >= 20）。模板里给了空的 client: "" 占位，
# 没填就自动生成：center 启动时把它同步成 principal(config-client)，客户端可直接用它登录。
# 下面几个函数只看 tokens: 段内，避免误命中别处的同名键。
tokens_line_no() { awk '/^tokens:[[:space:]]*$/ { print NR; exit }' "$1"; }

read_client_token() {
  awk '
    /^tokens:[[:space:]]*$/ { intok = 1; next }
    /^[^[:space:]#]/        { intok = 0 }
    intok && /^[[:space:]]+client:/ {
      v = $0
      sub(/^[[:space:]]+client:[[:space:]]*/, "", v)
      sub(/[[:space:]]+#.*$/, "", v)
      gsub(/["\047[:space:]]/, "", v)
      print v
      exit
    }
  ' "$1"
}

write_client_token() {   # $1=文件 $2=令牌；段内有 client 行就就地替换，没有就插到 tokens: 之后
  local f="$1" tok="$2" tmp
  if [ -z "$(tokens_line_no "$f")" ]; then
    {
      printf '\n# 令牌（只有 center 有这一段）\n'
      printf 'tokens:\n'
      printf '  # 客户端固定令牌：center 启动时同步为 principal(config-client)，长度须 >= 20\n'
      printf '  client: "%s"\n' "$tok"
    } >> "$f"
    return 0
  fi
  tmp="$(mktemp "${f}.XXXXXX")"
  if awk -v tok="$tok" '
      /^tokens:[[:space:]]*$/ { intok = 1; print; next }
      /^[^[:space:]#]/        { intok = 0 }
      intok && !done && /^[[:space:]]+client:/ {
        print "  # 客户端固定令牌：center 启动时同步为 principal(config-client)，长度须 >= 20"
        print "  client: \"" tok "\""
        done = 1
        next
      }
      { print }
      END { exit(done ? 0 : 3) }
    ' "$f" > "$tmp"; then
    cat "$tmp" > "$f"                       # cat 回写，保留原文件属主与权限
  else
    awk -v tok="$tok" '
      /^tokens:[[:space:]]*$/ && !done {
        print
        print "  # 客户端固定令牌：center 启动时同步为 principal(config-client)，长度须 >= 20"
        print "  client: \"" tok "\""
        done = 1
        next
      }
      { print }
    ' "$f" > "$tmp"
    [ -s "$tmp" ] || { rm -f "$tmp"; die "写回 tokens.client 失败：$f"; }
    cat "$tmp" > "$f"
  fi
  rm -f "$tmp"
}

CLIENT_TOKEN="$(read_client_token "$CONFIG")"
if [ "${SKIP_CLIENT_TOKEN:-0}" = "1" ]; then
  log "   跳过 tokens.client 自动补全（SKIP_CLIENT_TOKEN=1）"
elif [ -n "$CLIENT_TOKEN" ]; then
  log "   tokens.client 已存在，保留"
else
  CLIENT_TOKEN="client-$(od -An -tx1 -N16 /dev/urandom | tr -d ' \n')"
  write_client_token "$CONFIG" "$CLIENT_TOKEN"
  log "   已补 tokens.client = $CLIENT_TOKEN"
fi
chmod 600 "$CONFIG"

# ---------------------------------------------------------------- [4/7]
step 4/7 "准备会话签名密钥"
# 程序只要求“非空字节”，缺失或为空都会拒绝启动，且绝不自动生成。
if [ -s "$SECRET_KEY" ]; then
  chmod 600 "$SECRET_KEY" 2>/dev/null || true
  log "   复用已有 data/secret_key（$(wc -c < "$SECRET_KEY" | tr -d ' ') 字节）——换掉它会让所有已登录会话失效"
else
  ( umask 077 && head -c 32 /dev/urandom > "$SECRET_KEY" )
  chmod 600 "$SECRET_KEY"
  log "   已生成 data/secret_key（32 字节随机，0600）"
fi
[ -s "$SECRET_KEY" ] || die "data/secret_key 生成失败或为空，请检查 $DATA_DIR 权限"

# ---------------------------------------------------------------- [5/7]
# center.yaml 里的 server.port 是容器内监听端口；宿主机访问端口以 compose.yaml 的 ports 为准。
CONTAINER_PORT="$(awk '
  /^server:[[:space:]]*$/ { f = 1; next }
  /^[^[:space:]#]/        { f = 0 }
  f && /^[[:space:]]+port:[[:space:]]*[0-9]+/ { gsub(/[^0-9]/, "", $2); print $2; exit }
' "$CONFIG")"
CONTAINER_PORT="${CONTAINER_PORT:-8080}"

# compose.yaml 的 ports 写法都兼容：ports: ["8080:8080"] / - "8080:8080" / - 8080:8080
compose_host_port() {
  local v
  v="$(sed -n 's/^[[:space:]]*ports:[[:space:]]*\[[[:space:]]*"\{0,1\}\([^",]*\).*/\1/p' "$COMPOSE_FILE" | head -1)"
  if [ -z "$v" ]; then
    v="$(sed -n 's/^[[:space:]]*-[[:space:]]*"\{0,1\}\([0-9][0-9.:]*\)"\{0,1\}[[:space:]]*$/\1/p' "$COMPOSE_FILE" | head -1)"
  fi
  case "$v" in
    *:*) printf '%s\n' "$v" | awk -F: '{ print $(NF-1) }' ;;
    *)   printf '\n' ;;      # 只写了容器端口 → 宿主机端口随机，交给 docker inspect
  esac
}

container_id() { dc ps -q center 2>/dev/null | head -1; }

container_host_port() {
  local cid
  cid="$(container_id)"
  [ -n "$cid" ] || return 1
  docker inspect \
    -f '{{range $k, $v := .NetworkSettings.Ports}}{{range $v}}{{.HostPort}}{{"\n"}}{{end}}{{end}}' \
    "$cid" 2>/dev/null | grep -E '^[0-9]+$' | head -1
}

container_health() {
  local cid
  cid="$(container_id)"
  if [ -z "$cid" ]; then printf '\n'; return 0; fi
  docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' \
    "$cid" 2>/dev/null || printf '\n'
}

HOST_PORT="$(compose_host_port)"
HOST_PORT="${HOST_PORT:-$CONTAINER_PORT}"
if ss -ltn 2>/dev/null | tail -n +2 | grep -qE "[:.]${HOST_PORT}[[:space:]]"; then
  if docker ps --filter "publish=${HOST_PORT}" --format '{{.Names}}' 2>/dev/null | grep -q .; then
    log "   宿主机端口 ${HOST_PORT} 已被容器占用（重复执行，正常）"
  else
    warn "宿主机端口 ${HOST_PORT} 被其他进程占用，容器可能起不来：sudo ss -ltnp | grep :${HOST_PORT}"
  fi
fi

if ! dc up -d; then
  warn "compose up 失败，最近日志："
  dc logs --tail 40 center 2>&1 | sed 's/^/   /' || true
  exit 1
fi

# 容器起来后用 docker inspect 的真实映射端口校正（compose 只写容器端口时也能拿到）
sleep 1
_real_port="$(container_host_port || true)"
if [ -n "$_real_port" ]; then HOST_PORT="$_real_port"; fi
unset _real_port

URL="http://127.0.0.1:${HOST_PORT}/admin/login"
printf '   等待 %s（宿主机 %s -> 容器 %s，最长 %ss） ' "$URL" "$HOST_PORT" "$CONTAINER_PORT" "$WAIT_SECONDS"
code=""; health=""; ok=0
deadline=$(( $(date +%s) + WAIT_SECONDS ))
while [ "$(date +%s)" -lt "$deadline" ]; do
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 "$URL" || true)"
  if [ "$code" = "200" ]; then ok=1; break; fi
  health="$(container_health)"
  if [ "$health" = "unhealthy" ]; then break; fi
  printf '.'
  sleep 2
done
printf '\n'
if [ "$ok" -ne 1 ]; then
  warn "等待 ${WAIT_SECONDS}s 仍未就绪（最后状态码：${code:-无}，容器健康：${health:-未知}）"
  dc ps 2>&1 | sed 's/^/   /' || true
  warn "容器最近日志："
  dc logs --tail 60 center 2>&1 | sed 's/^/   /' || true
  die "服务未就绪。常见原因：center.yaml 路径未指向 /data、secret_key 缺失、宿主机端口被占用"
fi
log "   ${URL} -> 200（宿主机 ${HOST_PORT} -> 容器 ${CONTAINER_PORT}）"

# ---------------------------------------------------------------- [6/7]
step 6/7 "初始化管理员（仅在还没有管理员时）"
if ! grep -q "$CONFIG_IN_CONTAINER" "$COMPOSE_FILE"; then
  warn "compose.yaml 未见 ${CONFIG_IN_CONTAINER} 挂载，管理员初始化可能失败"
fi
ADMIN_LOG="$(mktemp "${TMPDIR:-/tmp}/coglink-admin-init.XXXXXX")"

if printf '%s\n' "$ADMIN_PASSWORD" | dc exec -T center \
     coglink-center create-admin --config "$CONFIG_IN_CONTAINER" --username "$ADMIN_USER" \
     >"$ADMIN_LOG" 2>&1; then
  log "   管理员已创建：${ADMIN_USER} / ${ADMIN_PASSWORD}（登录后请立即修改）"
  rm -f "$ADMIN_LOG"
elif grep -q '已存在管理员' "$ADMIN_LOG"; then
  log "   已有管理员，跳过初始化"
  rm -f "$ADMIN_LOG"
else
  warn "管理员初始化失败，完整日志：$ADMIN_LOG"
  tail -n 10 "$ADMIN_LOG" 2>/dev/null | sed 's/^/   /' || true
  die "管理员未创建。修好后可重跑本脚本，或手动执行：
   ${COMPOSE[*]} -f compose.yaml exec -T center coglink-center create-admin --config ${CONFIG_IN_CONTAINER} --username ${ADMIN_USER}"
fi

# ---------------------------------------------------------------- [7/7]
step 7/7 "完成"
log "   管理页  : $URL"
log "   账号    : $ADMIN_USER"
log "   数据目录: $DATA_DIR  （备份 = data/ + center.yaml，secret_key 必须一起备份）"
if [ -n "${CLIENT_TOKEN:-}" ]; then
  log "   客户端令牌: $CLIENT_TOKEN  （principal_id=config-client）"
fi
log ""
log "   常用命令（在 $HERE 下执行）："
log "     ${COMPOSE[*]} -f compose.yaml ps"
log "     ${COMPOSE[*]} -f compose.yaml logs -f --tail 50 center"
log "     ${COMPOSE[*]} -f compose.yaml restart center"
log "     ${COMPOSE[*]} -f compose.yaml down"
if [ "$ADMIN_PASSWORD" = "$DEFAULT_ADMIN_PASSWORD" ]; then
  log ""
  warn "当前用的是默认密码，请登录后立刻修改"
fi
