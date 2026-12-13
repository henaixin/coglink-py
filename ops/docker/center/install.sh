#!/usr/bin/env bash
# CogLink center 离线安装脚本（Docker Compose）。
# 可在任意目录执行，脚本会切到发布包根目录；不需要联网。
#
# 可选环境变量：
#   COGLINK_CENTER_HOST_PORT 宿主机发布端口；省略时复用上次端口或默认 8080
#   CENTER_CA_FILE        与包内站点 CA 一致的本地 PEM（可选）
#   WAIT_SECONDS             等待 /admin/login 就绪的秒数（默认 90）
# 令牌与登录密码只由 center 读取 center.yaml。导出清单要求 HTTPS。
set +x
set -euo pipefail

die() { printf 'xx %s\n' "$*" >&2; exit 1; }
CHECK=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --check) CHECK=1; shift ;;
    -h|--help)
      cat <<'EOF'
用法：install.sh [--check]

  --check     用包内镜像校验 center.yaml（未生成时检查模板），不启动服务
  -h, --help  显示本帮助
EOF
      exit 0 ;;
    *) die "未知参数：$1" ;;
  esac
done

cd "$(dirname "$0")"
HERE="$(pwd)"

WAIT_SECONDS="${WAIT_SECONDS:-90}"

COMPOSE_FILE="$HERE/compose.yaml"
EXAMPLE="$HERE/center.yaml.example"
DATA_DIR="$HERE/data"
CONFIG="$DATA_DIR/center.yaml"
ROOT_CONFIG="$HERE/center.yaml"
HOST_PORT_STATE="$DATA_DIR/.install-state"
SECRET_KEY="$DATA_DIR/secret_key"

CENTER_INFO="$DATA_DIR/center-info.yaml"
CENTER_INFO_TEMPLATE="$HERE/images/certs/center-info.yaml"

log()  { printf '%s\n' "$*"; }
step() { printf '\n== [%s] %s\n' "$1" "$2"; }
warn() { printf '!! %s\n' "$*" >&2; }
trap 'warn "安装中断（第 ${LINENO} 行），请把上面的报错一起发出来"' ERR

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

#: 部署包自带的 center CA 证书；CENTER_CA_FILE 可显式覆盖。
center_ca_file() {
  local c
  for c in "${CENTER_CA_FILE:-}" "$HERE/images/certs/coglink-center-ca.crt"; do
    [ -n "$c" ] && [ -f "$c" ] && { printf '%s\n' "$c"; return 0; }
  done
  return 1
}

# 兼容旧生成器的 YAML 块和构建器输出的多行字符串，比较 PEM 正文。
pem_content() {
  sed -n '/-----BEGIN CERTIFICATE-----/,/-----END CERTIFICATE-----/p' "$1" \
    | sed -e 's/.*-----BEGIN CERTIFICATE-----/-----BEGIN CERTIFICATE-----/' \
          -e 's/-----END CERTIFICATE-----.*/-----END CERTIFICATE-----/' \
          -e 's/^[[:space:]]*//; s/[[:space:]]*$//; /^$/d'
}

check_existing_center_info() {
  local actual_url authority ca pem info_id client_id
  actual_url="$(yaml_value "$CONFIG" server public_url)"
  ca="$(center_ca_file)" || return 1
  pem="$(pem_content "$ca")"
  info_id="$(sed -n -E 's/^center_id:[[:space:]]*"?([0-7][0-9A-HJKMNP-TV-Z]{25})"?$/\1/p' "$CENTER_INFO")"
  [[ "$info_id" =~ ^[0-7][0-9A-HJKMNP-TV-Z]{25}$ ]] || return 1
  grep -qxE 'schema:[[:space:]]*"?coglink\.center-info/v1"?' "$CENTER_INFO" || return 1
  grep -qxE 'api_version:[[:space:]]*"?v1"?' "$CENTER_INFO" || return 1
  [[ "$actual_url" == https://?* ]] || return 1
  [ "$actual_url" = "$(yaml_value "$CENTER_INFO" server public_url)" ] || return 1
  authority="${actual_url#https://}"
  [ "$(yaml_value "$CENTER_INFO" server client_ws_url)" = "wss://$authority/ws/v1/client" ] \
    || return 1
  [ "$(yaml_value "$CENTER_INFO" server edge_ws_url)" = "wss://$authority/ws/v1/edge" ] \
    || return 1
  [ "$(yaml_value "$CENTER_INFO" server api_url)" = "$actual_url/api/v1" ] || return 1
  [ "$(yaml_value "$CENTER_INFO" server edge_enroll_url)" = "$actual_url/api/v1/edge/enroll" ] \
    || return 1
  [ "$(yaml_value "$CENTER_INFO" tls verify)" = true ] || return 1
  [ -n "$pem" ] && [ "$pem" = "$(pem_content "$CENTER_INFO")" ] || return 1
  client_id="$(yaml_value "$CONFIG" tokens client_id)"
  case "$(awk '/^tokens:$/ { t=1; next } /^[^[:space:]#]/ { t=0 } t && NF { print }' "$CENTER_INFO")" in
    "  client_id: \"${client_id:-config-client}\""|"  client_id: ${client_id:-config-client}") ;;
    $'  edge_enroll: __EDGE_ENROLL_TOKEN__\n  admin_token: __ADMIN_TOKEN__\n  admin_passwd: coglink') ;;
    *) return 1 ;;
  esac
}

check_config() {
  local image
  image="$(dc config --images center)"
  [ -n "$image" ] || die "compose.yaml 缺少 center 镜像"
  docker run --rm -i --network none --pull never --entrypoint coglink-center "$image" \
    check-config --config /dev/stdin <"$1"
}

# 锁定部署目录 inode，进程退出时自动释放，无需清理锁文件。
command -v flock >/dev/null 2>&1 || die "未找到 flock，请安装系统 util-linux"
exec {install_lock}<"$HERE"
flock -n -E 75 "$install_lock" || {
  [ "$?" -ne 75 ] || die "此部署目录已有安装正在进行，请等本次安装结束后重试"
  die "无法锁定部署目录"
}

step 1/6 "检查 docker / compose / curl"
command -v docker >/dev/null 2>&1 || die "未找到 docker，请先安装 Docker Engine"
if [ "$CHECK" -eq 0 ]; then
  command -v curl >/dev/null 2>&1 || die "未找到 curl，无法探测服务就绪（yum install -y curl）"
fi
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
dc() { "${COMPOSE[@]}" --project-directory "$HERE" -f "$COMPOSE_FILE" "$@"; }
log "   compose: ${COMPOSE[*]}  ($(${COMPOSE[@]} version 2>/dev/null | head -1))"

step 2/6 "校验交付包"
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
has_checksum "center.yaml.example" || die "SHA256SUMS 未覆盖 center.yaml.example"
has_checksum "images/certs/coglink-center-ca.crt" || die "SHA256SUMS 未覆盖包内 CA"
if [ -f "$CENTER_INFO_TEMPLATE" ]; then
  has_checksum "${CENTER_INFO_TEMPLATE#"$HERE"/}" || die "SHA256SUMS 未覆盖构建期 center-info"
fi
( cd "$HERE" && sha256sum -c SHA256SUMS ) \
  || die "SHA256SUMS 校验失败：拒绝载入镜像"

if [ "$CHECK" -eq 1 ]; then
  check_file="$CONFIG"
  [ -f "$check_file" ] || check_file="$ROOT_CONFIG"
  [ -f "$check_file" ] || check_file="$EXAMPLE"
  docker load -i "$IMAGE_TAR" | sed 's/^/   /'
  check_config "$check_file" || exit 1
  exit 0
fi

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

  mkdir -p "$DATA_DIR"
  runtime_tmp="$(mktemp "$DATA_DIR/.compose.runtime.XXXXXX")"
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
  COMPOSE_FILE="$DATA_DIR/.compose.runtime.yaml"
  mv -f "$runtime_tmp" "$COMPOSE_FILE"
fi

step 3/6 "准备配置和载入镜像"
mkdir -p "$DATA_DIR"
if [ ! -f "$CONFIG" ]; then
  if [ -f "$ROOT_CONFIG" ]; then
    ( umask 077; cp "$ROOT_CONFIG" "$CONFIG" )
    log "   已将旧实例配置复制到 data/center.yaml"
  else
    [ -f "$EXAMPLE" ] || die "缺少 center.yaml.example，无法生成配置"
    ( umask 077; cp "$EXAMPLE" "$CONFIG" )
    log "   已由 center.yaml.example 生成 data/center.yaml"
  fi
else
  log "   已存在 data/center.yaml，保留不覆盖"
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
CENTER_INFO_VERSION=""
PACKAGE_VERSION=""
if [ -f "$CENTER_INFO_TEMPLATE" ]; then
  CENTER_INFO_CA="$(center_ca_file)" || die "找不到 center CA 证书（可用 CENTER_CA_FILE 指定）"
  [ -s "$CENTER_INFO_CA" ] || die "Center CA 证书为空"
  cmp -s "$CENTER_INFO_CA" "$HERE/images/certs/coglink-center-ca.crt" \
    || die "站点 CA 与构建期 center-info 不一致，请使用对应站点的发布包"
  CENTER_INFO_PUBLIC_URL="$(yaml_value "$CENTER_INFO_TEMPLATE" server public_url)"
  [ "$CENTER_INFO_PUBLIC_URL" = "$(yaml_value "$CONFIG" server public_url)" ] \
    || die "server.public_url 与构建期 center-info 不一致，请使用对应站点的发布包"
elif [ -f "$CENTER_INFO" ]; then
  PACKAGE_VERSION="$(sed -n 's/^[[:space:]]*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' \
    "$HERE/manifest.json")"
  CENTER_INFO_VERSION="$(sed -nE "s/^version:[[:space:]]*(['\"]?)([A-Za-z0-9._+-]+)\1[[:space:]]*$/\2/p" \
    "$CENTER_INFO")"
  version_pattern='^[A-Za-z0-9][A-Za-z0-9._+-]*$'
  [[ "$PACKAGE_VERSION" =~ $version_pattern && "$PACKAGE_VERSION" != *..* &&
     "$CENTER_INFO_VERSION" =~ $version_pattern && "$CENTER_INFO_VERSION" != *..* ]] &&
  [ "$(grep -c '^version:' "$CENTER_INFO")" -eq 1 ] &&
  check_existing_center_info \
    || die "现有 center-info 与当前 HTTPS 地址、CA、身份或版本不一致。请安装对应站点的正式包，或备份并移走旧清单后重试。"
fi
docker load -i "$IMAGE_TAR" | sed 's/^/   /'
check_config "$CONFIG" || exit 1
normalize_config "$CONFIG"

step 4/6 "准备会话签名密钥"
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

step 5/6 "启动 center 并等待就绪"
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

step 6/6 "安装构建期 center-info"
if [ -f "$CENTER_INFO_TEMPLATE" ]; then
  if ! cmp -s "$CENTER_INFO_TEMPLATE" "$CENTER_INFO"; then
    info_tmp="$(mktemp "$DATA_DIR/.center-info.XXXXXX")"
    cp "$CENTER_INFO_TEMPLATE" "$info_tmp"
    mv -f "$info_tmp" "$CENTER_INFO"
  fi
  log "   已安装构建期 center-info"
elif [ -f "$CENTER_INFO" ]; then
  if [ "$CENTER_INFO_VERSION" != "$PACKAGE_VERSION" ]; then
    info_tmp="$(mktemp "$DATA_DIR/.center-info.XXXXXX")"
    if ! sed "s/^version:.*/version: \"$PACKAGE_VERSION\"/" "$CENTER_INFO" > "$info_tmp" \
      || ! mv -f "$info_tmp" "$CENTER_INFO"; then
      rm -f "$info_tmp"
      die "无法刷新 center-info 版本，已保留原清单"
    fi
    log "   已刷新现有 center-info 版本（保留站点身份）"
  else
    log "   已校验并保留现有 center-info"
  fi
fi
if [ -f "$CENTER_INFO" ]; then
  chmod 600 "$CENTER_INFO"
fi

log "安装完成"
log "   管理页  : $URL"
admin_user="$(yaml_value "$CONFIG" admin username)"
[ -z "$admin_user" ] || log "   配置账号: $admin_user"
log "   数据目录: $DATA_DIR  （备份整个 data/，含实例配置与 secret_key）"
if [ -z "$(yaml_value "$CONFIG" tokens client)" ]; then
  log "   client_token 未预设，安装完成后在平台生成。"
  log "   登录 /admin/clients，选择新建客户端并签发激活码，再用 coglink-client init --enrollment-code-file 兑换。"
fi
CLIENT_ID_SHOWN="$(yaml_value "$CONFIG" tokens client_id)"
if [ -n "$CLIENT_ID_SHOWN" ]; then
  log "   client_id   : $CLIENT_ID_SHOWN"
fi
if [ -f "$CENTER_INFO" ]; then
  log "   站点元数据: $CENTER_INFO（0600）"
fi
log "   v2 导出    : 按 CI/CD 交付手册使用构建期站点配置"
if [ -f "$DATA_DIR/credentials.txt" ]; then
  log "   凭据汇总    : $DATA_DIR/credentials.txt（0600）"
fi
log ""
log "   常用命令（在 $HERE 下执行）："
log "     ${COMPOSE[*]} --project-directory . -f ${COMPOSE_FILE#"$HERE"/} ps"
log "     ${COMPOSE[*]} --project-directory . -f ${COMPOSE_FILE#"$HERE"/} logs -f --tail 50 center"
log "     ${COMPOSE[*]} --project-directory . -f ${COMPOSE_FILE#"$HERE"/} restart center"
log "     ${COMPOSE[*]} --project-directory . -f ${COMPOSE_FILE#"$HERE"/} down"
