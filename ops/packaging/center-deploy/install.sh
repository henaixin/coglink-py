#!/usr/bin/env bash
# CogLink center 1.2.0 安装脚本。可在任意目录执行；不需要联网。
#
# 首次部署会自动创建管理员 `admin`，默认密码见 DEFAULT_ADMIN_PASSWORD。
# 登录后请立刻在管理页改掉默认密码。
set -eu
cd "$(dirname "$0")"
HERE="$(pwd)"
DEFAULT_ADMIN_PASSWORD="Corerain@coglink2026"

echo "== [1/5] 检查 docker"
command -v docker >/dev/null 2>&1 || { echo "docker not found"; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "docker compose v2 not found"; exit 1; }

echo "== [2/5] 载入镜像"
docker load -i "$HERE/images/coglink-center-1.2.0.tar"

echo "== [3/5] 准备配置与数据"
mkdir -p "$HERE/data"
if [ ! -f "$HERE/center.yaml" ]; then
  cp "$HERE/center.yaml.example" "$HERE/center.yaml"
  echo "   已从模板生成 center.yaml（按需修改后再重跑本脚本）"
fi
if [ ! -f "$HERE/data/secret_key" ]; then
  head -c 32 /dev/urandom > "$HERE/data/secret_key"
  chmod 600 "$HERE/data/secret_key"
  echo "   已生成签名密钥 data/secret_key（0600）"
fi

echo "== [4/5] 启动服务"
docker compose -f "$HERE/compose.yaml" up -d
printf "   等待 /admin/login "
for _ in $(seq 1 30); do
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 http://127.0.0.1:8080/admin/login || true)
  if [ "$code" = "200" ]; then echo; break; fi
  printf "."
  sleep 2
done

echo "== [5/5] 初始化管理员（仅当还没有 admin）"
if echo "$DEFAULT_ADMIN_PASSWORD" | docker compose -f "$HERE/compose.yaml" exec -T center \
     coglink-center create-admin --config /etc/coglink/center.yaml --username admin >/tmp/coglink-admin-init.log 2>&1; then
  echo "   管理员已创建：admin / $DEFAULT_ADMIN_PASSWORD（登录后请立即修改）"
else
  if grep -q "已存在管理员" /tmp/coglink-admin-init.log 2>/dev/null; then
    echo "   已有管理员，跳过初始化"
  else
    echo "   管理员初始化未成功，日志：/tmp/coglink-admin-init.log" >&2
    tail -5 /tmp/coglink-admin-init.log >&2 || true
  fi
fi

echo "== OK: http://127.0.0.1:8080/admin/login（账号 admin）"
