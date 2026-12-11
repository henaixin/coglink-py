#!/usr/bin/env bash
# 已弃用，勿改（2026-12-11）。正式 ARM64 包由 release-center.yml 构建。
# 构建并打包 CogLink center 的 linux/arm64 部署包。
#
# 产物：
#   dist/<版本>-arm64/center-deploy/CogLink-Center-<版本>-arm64.zip
#   dist/<版本>-arm64/RELEASE.md
#   dist/<版本>-arm64/SHA256SUMS
#
# 用法：
#   tools/build_center_arm64.sh <版本>
#   tools/build_center_arm64.sh 1.3.3 --reuse-image --skip-smoke
#
# 选项：
#   --reuse-image      镜像已存在时跳过 buildx 构建
#   --skip-smoke       跳过 QEMU 启动冒烟（只做构建/打包/校验）
#   --install-binfmt   缺少 arm64 binfmt 时自动安装（需 privileged docker）
#   --smoke-port PORT  冒烟端口，默认 18080
set -euo pipefail

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
VERSION=""
REUSE=0
SKIP_SMOKE=0
INSTALL_BINFMT=0
SMOKE_PORT=18080

while [ $# -gt 0 ]; do
  case "$1" in
    --reuse-image) REUSE=1 ;;
    --skip-smoke) SKIP_SMOKE=1 ;;
    --install-binfmt) INSTALL_BINFMT=1 ;;
    --smoke-port)
      shift
      SMOKE_PORT="${1:?--smoke-port 需要端口}"
      ;;
    -h|--help)
      sed -n '2,17p' "$0"
      exit 0
      ;;
    -*)
      echo "未知参数：$1" >&2
      exit 2
      ;;
    *)
      VERSION="$1"
      ;;
  esac
  shift
done

if [ -z "$VERSION" ]; then
  VERSION=$(sed -n 's/^version:[[:space:]]*//p' "$ROOT/release-v1.yaml" | head -1)
fi
[ -n "$VERSION" ] || { echo "用法：$0 <版本>" >&2; exit 2; }

BASE_IMAGE="${BASE_IMAGE:-docker.m.daocloud.io/library/python:3.12-slim}"
IMAGE="coglink-center:${VERSION}-arm64"
OUT="$ROOT/dist/${VERSION}-arm64"
PKG="$OUT/center-deploy"
ZIP="$PKG/CogLink-Center-${VERSION}-arm64.zip"

command -v docker >/dev/null 2>&1 || { echo "docker not found" >&2; exit 1; }
docker buildx version >/dev/null 2>&1 || { echo "docker buildx not found" >&2; exit 1; }

echo "== [0/6] 校验安装模板"
bash "$ROOT/ops/docker/center/verify.sh" >/dev/null || {
  echo "ops/docker/center 模板自检失败，请直接运行 ops/docker/center/verify.sh 查看" >&2
  exit 1
}

echo "== [1/6] 检查 arm64 模拟"
if ! docker run --rm --platform linux/arm64 --entrypoint uname "$BASE_IMAGE" -m >/dev/null 2>&1; then
  if [ "$INSTALL_BINFMT" -eq 1 ]; then
    echo "   安装 arm64 binfmt（privileged）"
    docker run --privileged --rm tonistiigi/binfmt --install arm64 >/dev/null
  else
    echo "缺少 arm64 binfmt。先执行：" >&2
    echo "  docker run --privileged --rm tonistiigi/binfmt --install arm64" >&2
    echo "或加 --install-binfmt 重跑。" >&2
    exit 1
  fi
fi

echo "== [2/6] 构建镜像 $IMAGE"
if [ "$REUSE" -eq 1 ] && docker image inspect "$IMAGE" >/dev/null 2>&1; then
  echo "   复用已有镜像"
else
  docker buildx build --platform linux/arm64 --load \
    -f "$ROOT/ops/docker/Dockerfile" \
    --build-arg BASE_IMAGE="$BASE_IMAGE" \
    -t "$IMAGE" "$ROOT"
fi

echo "== [3/6] 校验镜像架构与版本"
arch=$(docker image inspect "$IMAGE" --format '{{.Architecture}}')
[ "$arch" = "arm64" ] || { echo "镜像架构不是 arm64：$arch" >&2; exit 1; }
version=$(docker run --rm --platform linux/arm64 --entrypoint python "$IMAGE" \
  -c "import coglink; print(coglink.__version__)")
[ "$version" = "$VERSION" ] || { echo "镜像版本 $version != $VERSION" >&2; exit 1; }

echo "== [4/6] 打包 $PKG"
rm -rf "$PKG"
mkdir -p "$PKG/images"
docker save "$IMAGE" -o "$PKG/images/coglink-center-${VERSION}-arm64.tar"
cp "$ROOT/ops/docker/center/compose-arm64.yaml" "$PKG/compose.yaml"
cp "$ROOT/ops/docker/center/install.sh" "$PKG/install.sh"
cp "$ROOT/ops/docker/center/uninstall.sh" "$PKG/uninstall.sh"
cp "$ROOT/ops/docker/center/RELEASE.md" "$PKG/RELEASE.md"
cp "$ROOT/ops/docker/center/center.yaml.example" "$PKG/center.yaml.example"
# R20：部署期凭据生成 + 两份待填的客户端 / 被控端配置（安装脚本写完后可直接拿去编译）
cp "$ROOT/ops/docker/center/gen-secrets.sh" "$PKG/gen-secrets.sh"
cp "$ROOT/ops/docker/center/gen-center-info.sh" "$PKG/gen-center-info.sh"
cp "$ROOT/ops/packaging/client.yaml" "$PKG/client.yaml"
cp "$ROOT/ops/packaging/edge.yaml" "$PKG/edge.yaml"
chmod +x "$PKG/install.sh" "$PKG/uninstall.sh" "$PKG/gen-secrets.sh" "$PKG/gen-center-info.sh"
sed -i "s/@VERSION@/$VERSION/g; s/@ARCH@/linux\/arm64/g" "$PKG/compose.yaml" "$PKG/install.sh" "$PKG/uninstall.sh" "$PKG/RELEASE.md"
cat > "$PKG/manifest.json" <<JSON
{
  "product": "CogLink",
  "component": "center",
  "version": "$VERSION",
  "platforms": ["linux/arm64"],
  "reproducible": false,
  "files": [
    "images/coglink-center-${VERSION}-arm64.tar",
    "install.sh",
    "uninstall.sh",
    "compose.yaml",
    "center.yaml.example",
    "gen-secrets.sh",
    "gen-center-info.sh",
    "client.yaml",
    "edge.yaml",
    "RELEASE.md"
  ]
}
JSON

echo "== [5/6] 校验和与 zip"
( cd "$PKG" && sha256sum images/coglink-center-${VERSION}-arm64.tar install.sh uninstall.sh \
    compose.yaml center.yaml.example gen-secrets.sh gen-center-info.sh \
    client.yaml edge.yaml \
    manifest.json RELEASE.md > SHA256SUMS )
python3 - "$PKG" "$ZIP" <<'PY'
import sys, zipfile
from pathlib import Path
root = Path(sys.argv[1]); out = Path(sys.argv[2])
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
    for path in sorted(root.rglob("*")):
        if path.is_file() and path != out:
            zf.write(path, path.relative_to(root).as_posix())
print(f"   {out.name} {out.stat().st_size/1048576:.1f} MiB")
PY
cp "$ROOT/ops/docker/center/RELEASE.md" "$OUT/RELEASE.md"
sed -i "s/@VERSION@/$VERSION/g; s/@ARCH@/linux\/arm64/g" "$OUT/RELEASE.md"
( cd "$OUT" && sha256sum "center-deploy/CogLink-Center-${VERSION}-arm64.zip" > SHA256SUMS )

if [ "$SKIP_SMOKE" -eq 0 ]; then
  echo "== [6/6] QEMU 冒烟（端口 $SMOKE_PORT）"
  TMP=$(mktemp -d)
  NAME="coglink-center-arm-smoke-$$"
  cleanup() {
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    rm -rf "$TMP" 2>/dev/null || \
      docker run --rm -v "$TMP:/mnt" --entrypoint sh "$BASE_IMAGE" -c 'rm -rf /mnt/*' >/dev/null 2>&1 || true
  }
  trap cleanup EXIT
  cp "$PKG/center.yaml.example" "$TMP/center.yaml"
  mkdir -p "$TMP/data"
  head -c 32 /dev/urandom > "$TMP/data/secret_key"
  chmod 600 "$TMP/data/secret_key"
  docker run -d --name "$NAME" --platform linux/arm64 --user "$(id -u):$(id -g)" \
    -p "127.0.0.1:${SMOKE_PORT}:8080" \
    -v "$TMP/center.yaml:/etc/coglink/center.yaml:ro" \
    -v "$TMP/data:/data" \
    "$IMAGE" >/dev/null
  ok=0
  for _ in $(seq 1 60); do
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 \
      "http://127.0.0.1:${SMOKE_PORT}/admin/login" || true)
    if [ "$code" = "200" ]; then ok=1; break; fi
    sleep 2
  done
  if [ "$ok" -ne 1 ]; then
    echo "冒烟失败：/admin/login 未返回 200" >&2
    docker logs --tail 30 "$NAME" >&2 || true
    exit 1
  fi
  smoke_version=$(docker exec "$NAME" python -c "import coglink; print(coglink.__version__)")
  [ "$smoke_version" = "$VERSION" ] || { echo "冒烟版本不一致：$smoke_version" >&2; exit 1; }
  echo "   OK：/admin/login=200，version=$smoke_version"
else
  echo "== [6/6] 跳过冒烟"
fi

echo
echo "完成：$ZIP"
echo "校验：cd $OUT && sha256sum -c SHA256SUMS"
