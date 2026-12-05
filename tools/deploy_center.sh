#!/usr/bin/env bash
# 【仅适用于 v1 包布局】1.4.x 的 v2 包请按
# docs/deployment/CI-CD-交付手册.md 的「阶段 B：部署 center 并生成 center-info」部署。
#
# 把交付目录里的 center 部署包装到部署目录，并切换服务。
#
# 用法：
#   bash tools/deploy_center.sh <版本> [交付目录] [部署根目录]
#   bash tools/deploy_center.sh 1.2.0
#   bash tools/deploy_center.sh 1.2.0 ~/dist/1.2.0 /opt/coglink-server
#
# 约定：
# - 交付目录里必须有 `CogLink-Center-<版本>.zip`（由 CI 产出）；
# - 解压到 `<部署根目录>/<版本>/`，**不覆盖**该目录下已有的 `data/` 与 `center.yaml`；
# - 解压后按包内 `SHA256SUMS` 校验，任一不符即中止（保证部署内容与交付包一致）；
# - 停掉部署根目录下其它版本的 compose，再启动新版本，等 `/admin/login` 返回 200。
set -euo pipefail

VERSION="${1:?用法: deploy_center.sh <版本> [交付目录] [部署根目录]}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DELIVERY="${2:-$ROOT/dist/$VERSION}"
TARGET_ROOT="${3:-$HOME/software/coglink-py-server}"
# 交付目录里 center 的部署包在 `center-deploy/` 下（源码包在 `center-source/`）
PKG="$DELIVERY/center-deploy/CogLink-Center-$VERSION.zip"
[[ -f "$PKG" ]] || PKG="$DELIVERY/CogLink-Center-$VERSION.zip"   # 兼容旧布局
TARGET="$TARGET_ROOT/$VERSION"

[[ -f "$PKG" ]] || { echo "找不到交付包：$PKG" >&2; exit 1; }
command -v docker >/dev/null || { echo "docker not found" >&2; exit 1; }
command -v unzip >/dev/null || { echo "unzip not found" >&2; exit 1; }

# compose v2：优先插件 docker compose，其次独立二进制 docker-compose；脚本不受 alias 影响。
COMPOSE=()
if docker compose version >/dev/null 2>&1; then
  COMPOSE=(docker compose)
elif command -v docker-compose >/dev/null 2>&1 \
     && docker-compose version >/dev/null 2>&1; then
  case "$(docker-compose version 2>/dev/null | head -1)" in
    *"version v1."*) echo "docker-compose 是 v1，需要 v2" >&2; exit 1 ;;
  esac
  COMPOSE=(docker-compose)
else
  echo "未找到 compose v2（docker compose 或 docker-compose）" >&2
  exit 1
fi
dc() { local file="$1"; shift; "${COMPOSE[@]}" -f "$file" "$@"; }

echo "== [1/5] 解压交付包到 $TARGET"
mkdir -p "$TARGET"
unzip -oq "$PKG" -d "$TARGET"
# 交付包里没有 data/ 与 center.yaml：运行态的东西不覆盖
if [[ ! -f "$TARGET/center.yaml" ]]; then
  cp "$TARGET/center.yaml.example" "$TARGET/center.yaml"
  echo "   已从模板生成 center.yaml（首次部署）"
fi
if [[ ! -d "$TARGET/data" ]]; then
  mkdir -p "$TARGET/data"
  # 新版本目录首次部署：从最近一个旧版本目录**迁移运行态**，不要留空库。
  # 否则容器会以「签名密钥不可用」反复重启（2026-11-22 实际踩到）。
  latest=""
  for dir in "$TARGET_ROOT"/*/; do
    [[ "$dir" -ef "$TARGET/" ]] && continue
    [[ -f "$dir/data/secret_key" ]] && latest="$dir"
  done
  if [[ -n "$latest" ]]; then
    echo "   从 $(basename "$latest") 迁移 center.yaml 与 data/"
    # 不能只在缺失时复制：脚本第 1 步已经用模板生成了 center.yaml，
    # 而模板里的 secret_key_file 指向 /etc/coglink/secret_key，会启动失败。
    # 旧版本有真配置就覆盖模板（2026-11-22 实际踩到）。
    if [[ -f "$latest/center.yaml" ]] && { [[ ! -f "$TARGET/center.yaml" ]] || cmp -s "$TARGET/center.yaml" "$TARGET/center.yaml.example"; }; then
      cp -a "$latest/center.yaml" "$TARGET/center.yaml"
    fi
    cp -a "$latest/data/." "$TARGET/data/"
  fi
fi

echo "== [2/5] 校验部署内容与交付包一致"
( cd "$TARGET" && sha256sum -c SHA256SUMS ) || { echo "校验失败：部署内容与交付包不一致" >&2; exit 1; }

echo "== [3/5] 停止旧版本"
for dir in "$TARGET_ROOT"/*/; do
  [[ -f "$dir/compose.yaml" ]] || continue
  [[ "$dir" -ef "$TARGET/" ]] && continue
  if dc "$dir/compose.yaml" ps -q 2>/dev/null | grep -q .; then
    echo "   停止 $(basename "$dir")"
    dc "$dir/compose.yaml" down
  fi
done

echo "== [4/5] 载入镜像并启动 $VERSION"
docker load -i "$TARGET/images/coglink-center-$VERSION.tar" >/dev/null
dc "$TARGET/compose.yaml" up -d

echo "== [5/6] 健康检查"
ok=0
for _ in $(seq 1 30); do
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 http://127.0.0.1:8080/admin/login || true)
  if [[ "$code" == "200" ]]; then ok=1; break; fi
  sleep 2
done
if [[ "$ok" -ne 1 ]]; then
  echo "== WARN: 服务已启动，但 /admin/login 60s 内未返回 200" >&2
  docker logs coglink-center --tail 30 >&2 || true
  exit 1
fi

echo "== [6/6] 初始化管理员（仅当还没有 admin）"
DEFAULT_ADMIN_PASSWORD="${COGLINK_DEFAULT_ADMIN_PASSWORD:-Corerain@coglink2026}"
if echo "$DEFAULT_ADMIN_PASSWORD" | dc "$TARGET/compose.yaml" exec -T center \
     coglink-center create-admin --config /etc/coglink/center.yaml --username admin >/tmp/coglink-admin-init.log 2>&1; then
  echo "   管理员已创建：admin / $DEFAULT_ADMIN_PASSWORD（登录后请立即修改）"
elif grep -q "已存在管理员" /tmp/coglink-admin-init.log 2>/dev/null; then
  echo "   已有管理员，跳过初始化"
else
  echo "   管理员初始化未成功，日志：/tmp/coglink-admin-init.log" >&2
  tail -5 /tmp/coglink-admin-init.log >&2 || true
fi

echo "== OK: $VERSION 已上线（http://127.0.0.1:8080/admin/login）"
