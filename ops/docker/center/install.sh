#!/usr/bin/env bash
# CogLink center 离线安装脚本（Docker Compose）。
# 可在任意目录执行，脚本会切到发布包根目录；不需要联网。
#
# 幂等：可重复执行。
#   - 容器正在运行  → center.yaml、data/、管理员与全部凭据一律不动；
#   - 容器没运行且已初始化 → 保留现有凭据（要轮换见 ROTATE_CREDENTIALS）；
#   - 首次安装      → 创建管理员、准备 edge 登记令牌，控制端凭据由平台签发。
#
# 可选环境变量：
#   ADMIN_USER           初始管理员账号（默认 admin）
#   ADMIN_PASSWORD       初始管理员密码（默认见 DEFAULT_ADMIN_PASSWORD）
#   COGLINK_EDGE_ENROLL_TOKEN 可选，预设首次部署使用的 edge 登记令牌
#   COGLINK_ADMIN_TOKEN_FILE 可选，从文件导入预置的管理端 Bearer 令牌
#   COGLINK_CENTER_HOST_PORT 可选，宿主机发布端口；省略时复用上次端口或默认 8080
#   ROTATE_CREDENTIALS=1 容器未运行且尚无 center-info 时重新生成 edge 登记令牌
#   SKIP_SECRETS=1       完全不生成凭据（自行维护 tokens.*）
#   WAIT_SECONDS         等待 /admin/login 就绪的秒数（默认 90）
#
# 首次部署会创建管理员 admin，登录后请立刻改密码；凭据汇总在 data/credentials.txt。
# 首次安装还会生成 data/center-info.yaml（v2 导出唯一输入，0600）：center_id 之后不再变化，
# 令牌复用 center.yaml；admin token 由 center CLI 签发或导入，只写文件、不打印。
# 若 server.public_url 不是 https：基础安装继续，但跳过 center-info 生成（v2 导出要求 HTTPS）；
# 已有 center-info 时则直接失败，避免保留与当前配置不一致的导出信息。
# 读取凭据前关闭 xtrace，包括调用方通过 bash -x 启动的情况。
set +x
set -euo pipefail
unset ENROLL_INPUT
ENROLL_INPUT="${COGLINK_EDGE_ENROLL_TOKEN:-}"
unset COGLINK_EDGE_ENROLL_TOKEN

die() { printf 'xx %s\n' "$*" >&2; exit 1; }
admin_token_input="${COGLINK_ADMIN_TOKEN_FILE:-}"
while [ "$#" -gt 0 ]; do
  case "$1" in
    --admin-token-file)
      [[ "${2:-}" && "$2" != --* ]] || die "--admin-token-file 需要文件路径"
      admin_token_input="$2"
      shift 2 ;;
    -h|--help)
      cat <<'EOF'
用法：install.sh [--admin-token-file <f>]

  --admin-token-file <f>  导入单行预置 admin token（也可用 COGLINK_ADMIN_TOKEN_FILE）
  -h, --help              显示本帮助
EOF
      exit 0 ;;
    *) die "未知参数：$1" ;;
  esac
done

unset preset_admin_token
preset_admin_token=""
if [ -n "$admin_token_input" ]; then
  [ -f "$admin_token_input" ] && [ -r "$admin_token_input" ] \
    || die "预置 admin token 文件不存在或不可读"
  # 在切换到部署目录前读取，保证相对路径以执行目录为准。
  preset_admin_token="$(LC_ALL=C awk '
    /[^[:space:]]/ { count++; token = $0 }
    END {
      if (count != 1 || length(token) < 20 || token ~ /[^A-Za-z0-9._~+\/=-]/) exit 1
      print token
    }
  ' <"$admin_token_input")" || die "预置 admin token 文件必须包含单行合法的 Bearer 令牌"
fi

cd "$(dirname "$0")"
HERE="$(pwd)"

#: 由发布包构建器替换为真实版本；本地直接运行源码树时保持占位符。
CENTER_VERSION="@VERSION@"
DEFAULT_ADMIN_PASSWORD="Corerain@coglink2026"
ADMIN_USER="${ADMIN_USER:-admin}"
admin_password="${ADMIN_PASSWORD:-$DEFAULT_ADMIN_PASSWORD}"
unset ADMIN_PASSWORD
export -n admin_password
WAIT_SECONDS="${WAIT_SECONDS:-90}"

COMPOSE_FILE="$HERE/compose.yaml"
CONFIG="$HERE/center.yaml"
EXAMPLE="$HERE/center.yaml.example"
DATA_DIR="$HERE/data"
HOST_PORT_STATE="$DATA_DIR/.install-state"
SECRET_KEY="$DATA_DIR/secret_key"
CONFIG_IN_CONTAINER="/etc/coglink/center.yaml"

log()  { printf '%s\n' "$*"; }
step() { printf '\n== [%s] %s\n' "$1" "$2"; }
warn() { printf '!! %s\n' "$*" >&2; }
trap 'warn "安装中断（第 ${LINENO} 行），请把上面的报错一起发出来"' ERR

# 锁定部署目录 inode，进程退出时自动释放，无需清理锁文件。
command -v flock >/dev/null 2>&1 || die "未找到 flock，请安装系统 util-linux"
exec {install_lock}<"$HERE"
flock -n -E 75 "$install_lock" || {
  [ "$?" -ne 75 ] || die "此部署目录已有安装正在进行，请等本次安装结束后重试"
  die "无法锁定部署目录"
}

# ---------------------------------------------------------------- [1/7]
step 1/9 "检查 docker / compose / curl"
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
step 2/9 "载入镜像"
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

# 先校验完整性与 manifest，再碰 Docker。包内路径为包根相对路径；在
# install.sh 所在目录执行 sha256sum，避免把宿主机上的同名文件当成包内文件。
command -v sha256sum >/dev/null 2>&1 || die "未找到 sha256sum，无法校验发布包"
[ -s "$HERE/manifest.json" ] || die "缺少 manifest.json，发布包不完整"
[ -s "$HERE/SHA256SUMS" ] || die "缺少 SHA256SUMS，发布包不完整"
grep -Eq '"schema"[[:space:]]*:[[:space:]]*"coglink.package/v2"' "$HERE/manifest.json" \
  || die "manifest.json schema 不是 coglink.package/v2"
grep -Eq '"component"[[:space:]]*:[[:space:]]*"center"' "$HERE/manifest.json" \
  || die "manifest.json component 不是 center"
grep -Eq "\"platform\"[[:space:]]*:[[:space:]]*\"linux-${ARCH}\"" "$HERE/manifest.json" \
  || die "manifest.json platform 与本机架构($ARCH)不一致"

IMAGE_REL="${IMAGE_TAR#"$HERE"/}"
has_checksum() {
  awk -v expected="$1" '
    length($1) == 64 && $1 ~ /^[0-9a-f]+$/ && $2 == expected { found = 1 }
    END { exit(found ? 0 : 1) }
  ' "$HERE/SHA256SUMS"
}
has_checksum "$IMAGE_REL" || die "SHA256SUMS 未覆盖镜像包：$IMAGE_REL"
has_checksum "manifest.json" || die "SHA256SUMS 未覆盖 manifest.json"
has_checksum "compose.yaml" || die "SHA256SUMS 未覆盖 compose.yaml"
( cd "$HERE" && sha256sum -c SHA256SUMS ) \
  || die "SHA256SUMS 校验失败：拒绝载入镜像"

# 只从已校验的模板生成运行配置。保留原包文件，重跑时仍可逐项校验。
host_port_override=""
if [ "${COGLINK_CENTER_HOST_PORT+x}" ] || [ -e "$HOST_PORT_STATE" ]; then
  if [ "${COGLINK_CENTER_HOST_PORT+x}" ]; then
    host_port_override="$COGLINK_CENTER_HOST_PORT"
  else
    host_port_override="$(cat "$HOST_PORT_STATE")"
  fi
  [[ "$host_port_override" =~ ^[1-9][0-9]{0,4}$ ]] && [ "$host_port_override" -le 65535 ] \
    || die "COGLINK_CENTER_HOST_PORT 或 data/.install-state 必须为 1–65535 的十进制端口"

  # 放在包根目录，使 Compose 项目名及相对挂载路径保持一致。
  runtime_tmp="$(mktemp "$HERE/.compose.runtime.XXXXXX")"
  if ! awk -v port="$host_port_override" '
    /^[[:space:]]+ports: \["8080:8080"\][[:space:]]*$/ {
      sub(/8080:8080/, port ":8080")
      count++
    }
    { print }
    END { exit(count != 1) }
  ' "$COMPOSE_FILE" >"$runtime_tmp"; then
    rm -f "$runtime_tmp"
    die "compose.yaml 缺少唯一的 center 端口映射，无法应用宿主机端口"
  fi
  COMPOSE_FILE="$HERE/.compose.runtime.yaml"
  mv -f "$runtime_tmp" "$COMPOSE_FILE"
fi

docker load -i "$IMAGE_TAR" | sed 's/^/   /'

# ---------------------------------------------------------------- [3/9]
step 3/9 "准备配置"
mkdir -p "$DATA_DIR"
if [ ! -f "$CONFIG" ]; then
  [ -f "$EXAMPLE" ] || die "缺少 center.yaml.example，无法生成配置"
  ( umask 077; cp "$EXAMPLE" "$CONFIG" )
  log "   已由 center.yaml.example 生成 center.yaml"
else
  log "   已存在 center.yaml，保留不覆盖"
fi
chmod 600 "$CONFIG"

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

yaml_value() {  # $1=文件 $2=段 $3=键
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

container_running() {
  local cid
  cid="$(dc ps -q center 2>/dev/null | head -1)"
  [ -n "$cid" ] || return 1
  [ "$(docker inspect -f '{{.State.Running}}' "$cid" 2>/dev/null || true)" = "true" ]
}

#: 模板里的占位值；视为「还没生成」。
PLACEHOLDER_EDGE_TOKEN="edge_enroll-00000000000000000000000000000000"

# ---------------------------------------------------------------- [4/9]
step 4/9 "准备 edge 登记令牌"
EXIST_EDGE="$(yaml_value "$CONFIG" tokens edge_enroll)"
[ "$EXIST_EDGE" = "$PLACEHOLDER_EDGE_TOKEN" ] && EXIST_EDGE=""
if [ -n "$ENROLL_INPUT" ] && [[ ! "$ENROLL_INPUT" =~ ^edge_enroll-[0-9a-f]{32}$ ]]; then
  die "edge 登记令牌格式不合法，必须是 edge_enroll-<32 位小写十六进制>"
fi
if container_running; then
  if [ -n "$ENROLL_INPUT" ] && [ "$ENROLL_INPUT" != "$EXIST_EDGE" ]; then
    die "容器正在运行：请停止容器后按部署手册更换 edge 登记令牌"
  fi
  log "   检测到容器正在运行：保留 center.yaml、data/ 与全部凭据（不重新生成）"
elif [ "${SKIP_SECRETS:-0}" = "1" ]; then
  [ -z "$ENROLL_INPUT" ] || die "SKIP_SECRETS=1 与设置 edge 登记令牌不能同时使用"
  log "   跳过凭据生成（SKIP_SECRETS=1），请自行维护 tokens.*"
elif [ -n "$EXIST_EDGE" ] && [ "${ROTATE_CREDENTIALS:-0}" != "1" ] \
     && { [ -z "$ENROLL_INPUT" ] || [ "$ENROLL_INPUT" = "$EXIST_EDGE" ]; }; then
  log "   已初始化（容器未运行）：保留现有凭据"
else
  [ ! -e "$DATA_DIR/center-info.yaml" ] \
    || die "已存在 center-info.yaml：请按部署手册同步更换 edge 登记令牌与导出清单"
  if [ -z "$ENROLL_INPUT" ] && [ -t 0 ]; then
    IFS= read -r -s -p 'edge 登记令牌（回车随机生成）：' ENROLL_INPUT || true
    printf '\n' >&2
  fi
  [ -f "$HERE/gen-secrets.sh" ] || die "缺少 gen-secrets.sh，部署包不完整"
  printf '%s\n%s\0' "$ENROLL_INPUT" "$admin_password" | bash "$HERE/gen-secrets.sh" --center-install \
    --center-yaml "$CONFIG" \
    --data-dir "$DATA_DIR" \
    --admin-user "$ADMIN_USER" \
    --center-url "$(yaml_value "$CONFIG" server public_url)"
  log "   已更新 center.yaml 中的 edge 登记令牌"
fi
unset ENROLL_INPUT EXIST_EDGE

# ---------------------------------------------------------------- [5/9]
step 5/9 "准备会话签名密钥"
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

# ---------------------------------------------------------------- [6/9]
step 6/9 "启动 center 并等待就绪"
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

# ---------------------------------------------------------------- center-info

#: 发布版本：优先构建器替换的 CENTER_VERSION，其次包内 manifest.json。
center_version() {
  local v="${CENTER_VERSION:-}"
  if [ -n "$v" ] && [ "$v" != "@VERSION@" ]; then printf '%s\n' "$v"; return 0; fi
  if [ -f "$HERE/manifest.json" ]; then
    v="$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$HERE/manifest.json" | head -1)"
  fi
  [ -n "$v" ] || return 1
  printf '%s\n' "$v"
}

#: 部署包自带的 center CA 证书；CENTER_CA_FILE 可显式覆盖。
center_ca_file() {
  local c
  for c in "${CENTER_CA_FILE:-}" "$HERE/certs/coglink-center-ca.crt"; do
    [ -n "$c" ] && [ -f "$c" ] && { printf '%s\n' "$c"; return 0; }
  done
  return 1
}

#: 用 center CLI 签发 DB-backed admin token，写入 0600 文件（$1）。
#: token 只经由管道落到文件，stdout / 日志都不出现。
mint_admin_token() {
  local dest="$1" out err token
  out="$(mktemp "${TMPDIR:-/tmp}/coglink-admin-token.XXXXXX")"
  err="$(mktemp "${TMPDIR:-/tmp}/coglink-admin-token-err.XXXXXX")"
  chmod 600 "$out" "$err"
  if ! dc exec -T center coglink-center create-admin-token \
         --config "$CONFIG_IN_CONTAINER" --role admin --expires-days 90 --json \
         >"$out" 2>"$err"; then
    warn "admin token 签发失败："
    tail -n 10 "$err" 2>/dev/null | sed 's/^/   /' || true
    rm -f "$out" "$err"
    return 1
  fi
  token="$(sed -n 's/.*"token"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$out" | head -1)"
  rm -f "$out" "$err"
  [ -n "$token" ] || { warn "admin token 签发结果为空"; return 1; }
  ( umask 077 && printf '%s\n' "$token" >"$dest" ) || { unset token; return 1; }
  chmod 600 "$dest"
  unset token
}

register_preset_admin_token() {
  [ -n "$preset_admin_token" ] || return 0
  if ! printf '%s\n' "$preset_admin_token" | dc exec -T center coglink-center create-admin-token \
       --config "$CONFIG_IN_CONTAINER" --role admin --expires-days 90 --from-stdin >/dev/null; then
    die "预置 admin token 导入失败，未覆盖现有令牌"
  fi
  log "   已确认预置 admin token（只保存哈希，不打印）"
}

#: center-info / v2 导出只接受 https 对外地址（通常是 TLS 反向代理）。
center_info_https() {
  case "$1" in
    https://*) return 0 ;;
    *) return 1 ;;
  esac
}

HOST_PORT="${host_port_override:-$(compose_host_port)}"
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
if [ -n "$host_port_override" ]; then
  state_tmp="$(mktemp "$HOST_PORT_STATE.XXXXXX")"
  printf '%s\n' "$host_port_override" >"$state_tmp"
  mv -f "$state_tmp" "$HOST_PORT_STATE"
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

# ---------------------------------------------------------------- [7/9]
step 7/9 "初始化管理员（仅在还没有管理员时）"
if ! grep -q "$CONFIG_IN_CONTAINER" "$COMPOSE_FILE"; then
  warn "compose.yaml 未见 ${CONFIG_IN_CONTAINER} 挂载，管理员初始化可能失败"
fi
ADMIN_LOG="$(mktemp "${TMPDIR:-/tmp}/coglink-admin-init.XXXXXX")"

if printf '%s\n' "$admin_password" | dc exec -T center \
     coglink-center create-admin --config "$CONFIG_IN_CONTAINER" --username "$ADMIN_USER" \
     >"$ADMIN_LOG" 2>&1; then
  log "   管理员已创建：${ADMIN_USER}（登录后请立即修改密码）"
  rm -f "$ADMIN_LOG"
elif grep -q '已存在管理员' "$ADMIN_LOG"; then
  log "   已有管理员，跳过初始化"
  rm -f "$ADMIN_LOG"
else
  warn "管理员初始化失败，完整日志：$ADMIN_LOG"
  die "管理员未创建。修好后可重跑本脚本，或手动执行：
   ${COMPOSE[*]} -f ${COMPOSE_FILE##*/} exec -T center coglink-center create-admin --config ${CONFIG_IN_CONTAINER} --username ${ADMIN_USER}"
fi

# ---------------------------------------------------------------- [8/9]
step 8/9 "生成 center-info.yaml（v2 导出输入）"
CENTER_INFO="$DATA_DIR/center-info.yaml"
CENTER_INFO_GEN="$HERE/gen-center-info.sh"
CENTER_INFO_CA=""
CENTER_INFO_VERSION=""
CENTER_INFO_TMP=""

if [ -f "$CENTER_INFO" ]; then
  chmod 600 "$CENTER_INFO" 2>/dev/null || true
fi
CENTER_INFO_PUBLIC_URL="$(yaml_value "$CONFIG" server public_url)"

if ! center_info_https "$CENTER_INFO_PUBLIC_URL"; then
  if [ -f "$CENTER_INFO" ]; then
    die "server.public_url 不是 https（当前：${CENTER_INFO_PUBLIC_URL:-<空>}），但已存在 data/center-info.yaml。
   继续保留会留下与当前配置不一致的导出信息（v2 center-info 只接受 HTTPS）。
   请恢复 HTTPS public_url（通常是 TLS 反向代理）后重跑；
   确认旧导出包不再使用后，可先备份并移走该文件，本次安装会跳过 center-info 生成。"
  fi
  warn "server.public_url 不是 https（当前：${CENTER_INFO_PUBLIC_URL:-<空>}），跳过 center-info.yaml 生成。"
  warn "v2 center-info / 导出要求 HTTPS 对外地址（通常是 TLS 反向代理）。"
  warn "基础安装继续；配置 HTTPS 后重跑本脚本即可补生成。"
  register_preset_admin_token
elif [ "${SKIP_SECRETS:-0}" = "1" ] && [ ! -f "$CENTER_INFO" ] \
     && [ -z "${ADMIN_TOKEN_FILE:-}" ] && [ -z "$preset_admin_token" ]; then
  log "   SKIP_SECRETS=1：跳过 center-info.yaml 生成（不会伪造令牌或 admin 凭据）"
  log "   自行维护 tokens.* 后，设置 ADMIN_TOKEN_FILE=/path/admin.token 重跑可生成"
elif [ -f "$CENTER_INFO" ]; then (
  if [ -n "$preset_admin_token" ] \
     && [ "$(yaml_value "$CENTER_INFO" tokens admin_token)" != "$preset_admin_token" ]; then
    die "预置 admin token 与 data/center-info.yaml 不一致，已保留旧文件"
  fi
  [ -f "$CENTER_INFO_GEN" ] || die "缺少 gen-center-info.sh，部署包不完整"
  CENTER_INFO_CA="$(center_ca_file)" || die "找不到 center CA 证书（应为 certs/coglink-center-ca.crt，可用 CENTER_CA_FILE 指定）"
  CENTER_INFO_VERSION="$(center_version)" || die "无法确定 center 版本（manifest.json 缺失或 CENTER_VERSION 未渲染）"
  verify_out="$CENTER_INFO"
  if [ -n "$preset_admin_token" ]; then
    # 先校验和刷新副本，令牌导入成功后再发布。副本与正式清单位于同一文件系统。
    verify_out="$(mktemp "$DATA_DIR/.center-info.XXXXXX")"
    trap 'rm -f -- "$verify_out"' EXIT
    cat -- "$CENTER_INFO" >"$verify_out"
  fi
  if ! bash "$CENTER_INFO_GEN" --verify --refresh-version \
         --center-yaml "$CONFIG" --ca-file "$CENTER_INFO_CA" \
         --version "$CENTER_INFO_VERSION" --out "$verify_out"; then
    die "data/center-info.yaml 与本次安装输入不一致，已保留旧文件。
   确认要更换 center_id / URL / 令牌或 CA，请先备份并移走旧文件，再显式重跑；
   不要直接覆盖，否则已导出的 client/edge/admin 包会与 center 不匹配。"
  fi
  register_preset_admin_token
  if [ -n "$preset_admin_token" ] && ! cmp -s -- "$verify_out" "$CENTER_INFO"; then
    mv -f -- "$verify_out" "$CENTER_INFO"
  fi
  log "   已校验 data/center-info.yaml（保留 center_id 和管理员令牌）"
)
else
  [ -f "$CENTER_INFO_GEN" ] || die "缺少 gen-center-info.sh，部署包不完整"
  CENTER_INFO_VERSION="$(center_version)" || die "无法确定 center 版本（manifest.json 缺失或 CENTER_VERSION 未渲染）"
  CENTER_INFO_CA="$(center_ca_file)" || die "找不到 center CA 证书（应为 certs/coglink-center-ca.crt，可用 CENTER_CA_FILE 指定）"

  # 先校验除 admin token 外的全部输入，避免签发后才发现配置不合法（留下孤儿 token）。
  bash "$CENTER_INFO_GEN" --validate \
    --center-yaml "$CONFIG" --ca-file "$CENTER_INFO_CA" \
    --version "$CENTER_INFO_VERSION" \
    --public-url "$(yaml_value "$CONFIG" server public_url)"

  if [ -z "$preset_admin_token" ] && [ -n "${ADMIN_TOKEN_FILE:-}" ]; then
    [ -f "$ADMIN_TOKEN_FILE" ] || die "ADMIN_TOKEN_FILE 不存在：$ADMIN_TOKEN_FILE"
    CENTER_INFO_ADMIN="$ADMIN_TOKEN_FILE"
    log "   使用显式提供的 ADMIN_TOKEN_FILE 作为 admin token"
  else
    register_preset_admin_token
    CENTER_INFO_ADMIN="$(mktemp "${TMPDIR:-/tmp}/coglink-center-info-admin.XXXXXX")"
    chmod 600 "$CENTER_INFO_ADMIN"
    CENTER_INFO_TMP="$CENTER_INFO_ADMIN"
    if [ -n "$preset_admin_token" ]; then
      printf '%s\n' "$preset_admin_token" >"$CENTER_INFO_ADMIN"
    elif ! mint_admin_token "$CENTER_INFO_ADMIN"; then
      rm -f "$CENTER_INFO_TMP"
      die "admin token 签发失败，center-info.yaml 未生成"
    else
      log "   已签发 DB-backed admin token（只写入临时 0600 文件，不打印）"
    fi
  fi

  if ! bash "$CENTER_INFO_GEN" \
        --center-yaml "$CONFIG" --ca-file "$CENTER_INFO_CA" \
        --admin-token-file "$CENTER_INFO_ADMIN" \
        --version "$CENTER_INFO_VERSION" \
        --public-url "$(yaml_value "$CONFIG" server public_url)" \
        --out "$CENTER_INFO"; then
    if [ -n "$CENTER_INFO_TMP" ]; then rm -f "$CENTER_INFO_TMP"; fi
    die "center-info.yaml 生成失败"
  fi
  if [ -n "$CENTER_INFO_TMP" ]; then rm -f "$CENTER_INFO_TMP"; fi
  log "   已生成 data/center-info.yaml（0600；内容不打印）"
fi
unset CENTER_INFO_ADMIN CENTER_INFO_TMP preset_admin_token

# ---------------------------------------------------------------- [9/9]
step 9/9 "完成"
log "   管理页  : $URL"
log "   账号    : $ADMIN_USER"
log "   数据目录: $DATA_DIR  （备份 = data/ + center.yaml，secret_key 必须一起备份）"
if [ -z "$(yaml_value "$CONFIG" tokens client)" ]; then
  log "   client_token 未预设，安装完成后在平台生成。"
  log "   登录 /admin/clients，选择新建客户端并签发激活码，再用 coglink-client init --enrollment-code-file 兑换。"
fi
CLIENT_ID_SHOWN="$(yaml_value "$CONFIG" tokens client_id)"
if [ -n "$CLIENT_ID_SHOWN" ]; then
  log "   client_id   : $CLIENT_ID_SHOWN"
fi
if [ -f "$DATA_DIR/center-info.yaml" ]; then
  log "   导出输入    : $DATA_DIR/center-info.yaml（0600，含令牌，勿外传）"
  log "   v2 导出    : 在源码仓库按 CI/CD 交付手册执行导出工具"
else
  log "   v2 导出    : 先生成 data/center-info.yaml，再在源码仓库按 CI/CD 交付手册执行导出工具"
fi
if [ -f "$DATA_DIR/credentials.txt" ]; then
  log "   凭据汇总    : $DATA_DIR/credentials.txt（0600）"
fi
log ""
log "   常用命令（在 $HERE 下执行）："
log "     ${COMPOSE[*]} -f ${COMPOSE_FILE##*/} ps"
log "     ${COMPOSE[*]} -f ${COMPOSE_FILE##*/} logs -f --tail 50 center"
log "     ${COMPOSE[*]} -f ${COMPOSE_FILE##*/} restart center"
log "     ${COMPOSE[*]} -f ${COMPOSE_FILE##*/} down"
if [ "$admin_password" = "$DEFAULT_ADMIN_PASSWORD" ]; then
  log ""
  warn "当前用的是默认密码，请登录后立刻修改"
fi
