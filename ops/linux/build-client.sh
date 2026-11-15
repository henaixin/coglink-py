#!/usr/bin/env bash
# CogLink Client - Linux build & package (one command -> one archive)
# Usage: bash build-client.sh [--skip-build]
# ASCII only.
set -eu
cd "$(dirname "$0")"
ROOT="$(pwd)"
VERSION="1.0.0"
CENTER="https://8.160.112.188:10083"
SKIP=""
[ "${1:-}" = "--skip-build" ] && SKIP=1

echo "== [1/4] Checking environment"
command -v python3 >/dev/null || { echo "python3 not found"; exit 1; }
# Prefer uv; fall back to an already-prepared python environment (e.g. .venv).
RUN=()
if command -v uv >/dev/null 2>&1; then
  RUN=(uv run python)
  echo "== [2/4] uv sync --all-groups"
  uv sync --all-groups
else
  if python3 -c "import PyInstaller" >/dev/null 2>&1; then
    RUN=(python3)
    echo "== [2/4] uv not found, using python3 with existing deps"
  else
    echo "uv not found and PyInstaller missing: install uv (curl -LsSf https://astral.sh/uv/install.sh | sh)"
    exit 1
  fi
fi
python3 -c 'import sys; assert sys.version_info[:2] >= (3,11)' || { echo "need python >= 3.11"; exit 1; }


TOKEN="$(cat client-token.txt 2>/dev/null | tr -d '[:space:]')"
[ -n "$TOKEN" ] || { echo "client-token.txt missing or empty"; exit 1; }

export COGLINK_BUILD_PLATFORM="linux-x86_64"
if [ -n "$SKIP" ] && [ -f dist/coglink-client ]; then
  echo "== [3/4] --skip-build: reusing dist/coglink-client"
  "${RUN[@]}" tools/build.py --only client --assemble-only
else
  echo "== [3/4] Building coglink-client (PyInstaller onefile, 3-6 min)"
  "${RUN[@]}" tools/build.py --only client
fi

echo "== [4/4] Packaging"
PACK="packs/coglink-client-${VERSION}-linux-x86_64"
STAGE="dist/pkg-client-linux"
rm -rf "$STAGE"; mkdir -p "$STAGE/CogLink-Client-${VERSION}-linux-x86_64/bin"
PKG="$STAGE/CogLink-Client-${VERSION}-linux-x86_64"
cp dist/coglink-client "$PKG/bin/coglink-client"
[ -d "$PACK/mcp" ] && cp -r "$PACK/mcp" "$PKG/mcp"
[ -d "$PACK/skills" ] && cp -r "$PACK/skills" "$PKG/skills"
for f in LICENSE THIRD-PARTY-NOTICES.md; do [ -f "$PACK/$f" ] && cp "$PACK/$f" "$PKG/$f"; done
mkdir -p "$PKG/workspace"

cat > "$PKG/client.yaml" <<YAML
version: 1
client:
  id: "01M7FNRZTPEQSX9QJXA3NSZW41"
  name: "office-pc"
center:
  ws_url: "wss://8.160.112.188:10083/ws/v1/client"
  api_url: "$CENTER/api/v1"
  tls_verify: false
credentials:
  token: "$TOKEN"
  token_store: "inline"
knowledge:
  node_id: "01M7FNRZTPEQSX9QJXA3NSZW41"
  workspace: "workspace"
  state_dir: "state"
  ignore_file: ".coglinkignore"
logging:
  level: "info"
  file: "logs/client.log"
YAML

cat > "$PKG/try-client.sh" <<'SH'
#!/usr/bin/env bash
cd "$(dirname "$0")"
export HOME="$PWD/home"
mkdir -p "$HOME/.config/coglink"
cp client.yaml "$HOME/.config/coglink/client.yaml"
exec ./bin/coglink-client doctor
SH
cp AGENT-INSTALL.md "$PKG/AGENT-INSTALL.md" 2>/dev/null || true
chmod +x "$PKG/try-client.sh" "$PKG/bin/coglink-client"

tar czf "dist/CogLink-Client-${VERSION}-linux-x86_64.tar.gz" -C "$STAGE" "CogLink-Client-${VERSION}-linux-x86_64"
rm -rf "$STAGE"
echo "== DONE: dist/CogLink-Client-${VERSION}-linux-x86_64.tar.gz"
