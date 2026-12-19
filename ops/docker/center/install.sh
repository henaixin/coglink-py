#!/usr/bin/env bash
# CogLink center 离线安装脚本（Docker Compose）。
# 可在任意目录执行，脚本会切到发布包根目录；不需要联网。
#
# 可选环境变量：
#   COGLINK_CENTER_HOST_PORT 宿主机发布端口；省略时复用上次端口或默认 8080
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
SECRET_KEY="$DATA_DIR/secret_key"
ROOT_CONFIG="$HERE/center.yaml"
HOST_PORT_STATE="$DATA_DIR/.install-state"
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

check_config() {
  local image tag
  if ! image="$(dc config --images center 2>/dev/null)" || [ -z "$image" ]; then
    [ "$COMPOSE_MAJOR" = 1 ] || die "无法从 compose.yaml 读取 center 镜像"
    dc config -q || die "compose.yaml 无法解析"
    # Compose v1 不支持此参数时可能返回成功但没有镜像名。
    # 按正式包的镜像文件名还原标签。
    tag="${IMAGE_REL##*/coglink-center-}"
    tag="${tag%.tar}"
    case "$tag" in
      *-linux-amd64) tag="${tag%-linux-amd64}" ;;
      *-linux-arm64) tag="${tag%-linux-arm64}-arm64" ;;
    esac
    [[ "$tag" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]] \
      || die "无法从镜像包文件名读取 center 镜像标签：$IMAGE_REL"
    image="coglink-center:$tag"
  fi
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

step 1/5 "检查 docker / compose / curl"
command -v docker >/dev/null 2>&1 || die "未找到 docker，请先安装 Docker Engine"
if [ "$CHECK" -eq 0 ]; then
  command -v curl >/dev/null 2>&1 || die "未找到 curl，无法探测服务就绪（yum install -y curl）"
fi
[ -f "$COMPOSE_FILE" ] || die "缺少 compose.yaml，请在发布包根目录执行本脚本"

# 插件优先。独立 v2 与 v1 共用 docker-compose 命令。
COMPOSE_MAJOR=""
if compose_version="$(docker compose version --short 2>/dev/null)"; then
  COMPOSE=(docker compose)
elif command -v docker-compose >/dev/null 2>&1 && {
  compose_version="$(docker-compose version --short 2>/dev/null)" ||
  compose_version="$(docker-compose version 2>/dev/null | sed -nE 's/^docker-compose version (v?[0-9][^ ,]*).*/\1/p')"
} && [ -n "$compose_version" ]; then
  COMPOSE=(docker-compose)
  COMPOSE_MAJOR="${compose_version#v}"
  COMPOSE_MAJOR="${COMPOSE_MAJOR%%.*}"
else
  die "未找到可用的 docker compose 或 docker-compose"
fi
dc() { "${COMPOSE[@]}" --project-directory "$HERE" -f "$COMPOSE_FILE" "$@"; }
log "   compose: ${COMPOSE[*]}  ($compose_version)"

step 2/5 "校验交付镜像"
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

# 加载前检查包类型、架构及所选镜像的校验和。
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
image_hash="$(sha256sum < "$IMAGE_TAR")"
image_hash="${image_hash%% *}"
awk -v expected="$IMAGE_REL" -v digest="$image_hash" '
  { path = $0; sub(/^[^[:space:]]+[[:space:]]+\*?/, "", path) }
  path == expected { count++; matches += ("sha256:" $1 == "sha256:" digest) }
  END { exit !(count == 1 && matches == 1) }
' "$HERE/SHA256SUMS" || die "SHA256SUMS 校验失败：拒绝载入镜像 $IMAGE_REL"

if [ "$CHECK" -eq 1 ]; then
  check_file="$CONFIG"
  [ -f "$check_file" ] || check_file="$ROOT_CONFIG"
  [ -f "$check_file" ] || check_file="$EXAMPLE"
  docker load -i "$IMAGE_TAR" | sed 's/^/   /'
  check_config "$check_file" || exit 1
  if [ ! -e "$SECRET_KEY" ] && [ ! -L "$SECRET_KEY" ]; then
    log "   缺少 data/secret_key，正式安装会生成"
  fi
  exit 0
fi

# 生成运行配置时保留原包文件。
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

step 3/5 "准备配置和载入镜像"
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

# 将旧实例的裸机数据和日志路径迁到 Compose 的数据挂载点。
normalize_config() {
  local f="$1" backup
  if grep -qE '"/var/lib/coglink|"/var/log/coglink"' "$f"; then
    backup="$f.bak.$(date +%Y%m%d%H%M%S)"
    cp -p "$f" "$backup"
    sed -i \
      -e 's#"/var/lib/coglink/#"/data/#g' \
      -e 's#"/var/log/coglink"#"/data/logs"#g' \
      "$f"
    log "   已把容器内路径统一到 /data/*（备份 ${backup##*/}）"
  fi
}
docker load -i "$IMAGE_TAR" | sed 's/^/   /'
check_config "$CONFIG" || exit 1
normalize_config "$CONFIG"

step 4/5 "准备会话签名密钥"
if [ ! -e "$SECRET_KEY" ] && [ ! -L "$SECRET_KEY" ]; then
  # 先写完整密钥，再原子落位。写入失败可以重试，ln 不覆盖已有路径。
  (
    umask 077
    key_tmp="$(mktemp "$DATA_DIR/.secret_key.XXXXXX")"
    trap 'rm -f -- "$key_tmp"' EXIT
    head -c 32 /dev/urandom > "$key_tmp"
    chmod 600 "$key_tmp"
    ln -T -- "$key_tmp" "$SECRET_KEY"
  )
  log "   已生成 data/secret_key"
fi

step 5/5 "启动 center 并等待就绪"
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
  die "服务未就绪。常见原因：center.yaml 路径未指向 /data、宿主机端口被占用"
fi
log "   ${URL} -> 200（宿主机 ${HOST_PORT} -> 容器 ${CONTAINER_PORT}）"

log "安装完成"
log "   管理页  : $URL"
admin_user="$(yaml_value "$CONFIG" admin username)"
[ -z "$admin_user" ] || log "   配置账号: $admin_user"
log "   数据目录: $DATA_DIR  （备份整个 data/，含实例配置）"
if [ -z "$(yaml_value "$CONFIG" tokens client)" ]; then
  log "   client_token 未预设，安装完成后在平台生成。"
  log "   登录 /admin/clients，选择新建客户端并签发激活码，再用 coglink-client init --enrollment-code-file 兑换。"
fi
CLIENT_ID_SHOWN="$(yaml_value "$CONFIG" tokens client_id)"
if [ -n "$CLIENT_ID_SHOWN" ]; then
  log "   client_id   : $CLIENT_ID_SHOWN"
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
