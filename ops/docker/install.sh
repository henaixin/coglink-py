#!/bin/sh
# CogLink center 容器包安装器（P6-05）。
#
# 契约：零交互；只负责把包内 `compose.yaml` 起起来，不碰宿主机的其它容器。
# 镜像来源由部署方决定：可以是 `docker load` 导入的 `coglink-center:1.0.0`，
# 也可以直接就地构建（包内自带 pyproject.toml / src / migrations）。
# `--build` 会尝试就地构建（build context = 包根）。
#
# 用法：
#   ./install.sh --check     只检查 docker / compose / 包内文件，输出 JSON
#   ./install.sh             启动（等价于 docker compose up -d）
#   ./install.sh --build     先构建再启动
#   ./install.sh --verify    检查容器是否在运行

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
MODE=install
BUILD=0

json_escape() {
    printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'
}

while [ $# -gt 0 ]; do
    case "$1" in
        --check) MODE=check ;;
        --verify) MODE=verify ;;
        --build) BUILD=1 ;;
        -h|--help)
            cat <<'EOF'
CogLink center 安装器

  --check     只检查环境并输出 JSON
  --verify    检查 coglink-center 容器是否在运行
  --build     启动前执行 docker compose build
  -h, --help  显示本帮助
EOF
            exit 0
            ;;
        *)
            echo "install: 未知参数：$1" >&2
            exit 2
            ;;
    esac
    shift
done

missing=""
for file in compose.yaml center.yaml; do
    [ -f "$SCRIPT_DIR/$file" ] || missing="$missing $file"
done

have_docker=0
command -v docker >/dev/null 2>&1 && have_docker=1
have_compose=0
COMPOSE_KIND=""
if [ "$have_docker" -eq 1 ] && docker compose version >/dev/null 2>&1; then
    have_compose=1
    COMPOSE_KIND="plugin"
elif [ "$have_docker" -eq 1 ] && command -v docker-compose >/dev/null 2>&1 \
     && docker-compose version >/dev/null 2>&1; then
    case "$(docker-compose version 2>/dev/null | head -1)" in
        *"version v1."*) : ;;   # v1 不支持 compose.yaml，按不可用处理
        *) have_compose=1; COMPOSE_KIND="standalone" ;;
    esac
fi
compose() {
    if [ "$COMPOSE_KIND" = "plugin" ]; then
        docker compose "$@"
    else
        docker-compose "$@"
    fi
}

if [ "$MODE" = check ]; then
    ready=true
    [ -z "$missing" ] || ready=false
    [ "$have_docker" -eq 1 ] || ready=false
    [ "$have_compose" -eq 1 ] || ready=false
    printf '{"ready": %s, "checks": [' "$ready"
    printf '{"id": "files", "ok": %s, "detail": "%s"},' \
        "$([ -z "$missing" ] && echo true || echo false)" "$(json_escape "missing:${missing:-none}")"
    printf '{"id": "docker", "ok": %s},' "$([ "$have_docker" -eq 1 ] && echo true || echo false)"
    printf '{"id": "compose", "ok": %s}' "$([ "$have_compose" -eq 1 ] && echo true || echo false)"
    printf ']}\n'
    [ "$ready" = true ] || exit 2
    exit 0
fi

if [ -n "$missing" ]; then
    echo "install: 包不完整，缺少：$missing" >&2
    exit 2
fi
if [ "$have_docker" -eq 0 ]; then
    echo '{"error": {"code": "E_CENTER_DOCKER", "next_action": "retry_later", "message": "未找到 docker"}}' >&2
    exit 2
fi
if [ "$have_compose" -eq 0 ]; then
    echo '{"error": {"code": "E_CENTER_COMPOSE", "next_action": "retry_later", "message": "docker compose / docker-compose v2 不可用"}}' >&2
    exit 2
fi

cd "$SCRIPT_DIR"

if [ "$MODE" = verify ]; then
    if docker inspect -f '{{.State.Running}}' coglink-center 2>/dev/null | grep -qx true; then
        printf '{"ok": true, "container": "coglink-center"}\n'
        exit 0
    fi
    printf '{"ok": false, "container": "coglink-center"}\n'
    exit 1
fi

if [ "$BUILD" -eq 1 ]; then
    compose -f compose.yaml build
fi
compose -f compose.yaml up -d
printf '{"pack": "coglink-center", "result": "installed", "container": "coglink-center"}\n'
