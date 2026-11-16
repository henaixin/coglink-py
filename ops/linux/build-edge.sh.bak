#!/usr/bin/env bash
# CogLink Edge - Linux build & package (one command -> one archive)
# Usage: bash build-edge.sh [--skip-build]
# ASCII only.
set -eu
cd "$(dirname "$0")"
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


TOKEN="$(cat enroll-token.txt 2>/dev/null | tr -d '[:space:]')"
[ -n "$TOKEN" ] || { echo "enroll-token.txt missing or empty"; exit 1; }

export COGLINK_BUILD_PLATFORM="linux-x86_64"
export COGLINK_EDGE_TOKEN="$TOKEN"
if [ -n "$SKIP" ] && [ -f dist/coglink-edge ]; then
  echo "== [3/4] --skip-build: reusing dist/coglink-edge"
  "${RUN[@]}" tools/build.py --only edge --assemble-only
else
  echo "== [3/4] Building coglink-edge (PyInstaller onefile, 3-6 min)"
  "${RUN[@]}" tools/build.py --only edge
fi

echo "== [4/4] Packaging"
STAGE="dist/pkg-edge-linux"
rm -rf "$STAGE"; mkdir -p "$STAGE/CogLink-Edge-${VERSION}-linux-x86_64/bin"
PKG="$STAGE/CogLink-Edge-${VERSION}-linux-x86_64"
cp dist/coglink-edge "$PKG/bin/coglink-edge"
[ -f packs/coglink-edge-${VERSION}-linux-x86_64/LICENSE ] && cp packs/coglink-edge-${VERSION}-linux-x86_64/LICENSE "$PKG/LICENSE" || true

cat > "$PKG/edge.yaml" <<YAML
version: 1
agent:
  name: "edge-linux"
  state_dir: "./state"
center:
  ws_url: "wss://8.160.112.188:10083/ws/v1/edge"
  enroll_url: "$CENTER"
  tls_verify: false
logging:
  level: "info"
  dir: "./logs"
YAML

cat > "$PKG/start.sh" <<'SH'
#!/usr/bin/env bash
set -u
cd "$(dirname "$0")"
chmod +x ./bin/coglink-edge 2>/dev/null
echo "=== Registering this device ==="
./bin/coglink-edge enroll --config edge.yaml || { echo "enroll failed"; exit 1; }
echo
echo "=== Running. KEEP THIS WINDOW OPEN ==="
exec ./bin/coglink-edge run --config edge.yaml
SH
chmod +x "$PKG/start.sh" "$PKG/bin/coglink-edge"

tar czf "dist/CogLink-Edge-${VERSION}-linux-x86_64.tar.gz" -C "$STAGE" "CogLink-Edge-${VERSION}-linux-x86_64"
rm -rf "$STAGE"
echo "== DONE: dist/CogLink-Edge-${VERSION}-linux-x86_64.tar.gz"
