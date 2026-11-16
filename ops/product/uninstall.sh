#!/usr/bin/env bash
# CogLink Client uninstaller.
#
# Usage:
#   bash ./uninstall.sh [--purge]
#
# Steps:
#   1. remove ~/.local/lib/coglink-client (binary + install dir)
#   2. remove ~/.coglink-client (install.json + client state)
#   3. keep ~/.config/coglink/client.yaml unless --purge is given
#   4. print every path it removed or kept
#
# --purge also deletes the config so a later install reports mode=fresh again.
# Exit code: 0 on success; non-zero on failure (raw error goes to stderr).
# ASCII only.

set -eu

PURGE=0
for arg in "$@"; do
    case "$arg" in
        --purge) PURGE=1 ;;
        -h|--help)
            cat <<'EOF'
CogLink Client uninstaller (Linux/macOS)

  bash ./uninstall.sh [--purge]

  --purge   also delete ~/.config/coglink/client.yaml
  -h, --help
EOF
            exit 0
            ;;
        *)
            echo "uninstall: unknown argument: $arg" >&2
            exit 2
            ;;
    esac
done

[ -n "${HOME:-}" ] || { echo "uninstall: HOME is not set" >&2; exit 1; }

LIB_DIR="$HOME/.local/lib/coglink-client"
STATE_DIR="$HOME/.coglink-client"
CONFIG_DIR="$HOME/.config/coglink"
CONFIG="$CONFIG_DIR/client.yaml"

say() {
    printf '  %-8s: %s\n' "$1" "$2"
}

printf 'CogLink Client uninstall (purge=%s)\n' "$PURGE"

if [ -d "$LIB_DIR" ]; then
    rm -rf "$LIB_DIR"
    say removed "install dir $LIB_DIR"
else
    say removed "install dir $LIB_DIR (not found)"
fi

if [ -d "$STATE_DIR" ]; then
    rm -rf "$STATE_DIR"
    say removed "state dir $STATE_DIR (includes install.json)"
else
    say removed "state dir $STATE_DIR (not found)"
fi

if [ "$PURGE" -eq 1 ]; then
    if [ -f "$CONFIG" ]; then
        rm -f "$CONFIG"
        say removed "config $CONFIG"
    else
        say removed "config $CONFIG (not found)"
    fi
    rmdir "$CONFIG_DIR" 2>/dev/null || true
else
    if [ -f "$CONFIG" ]; then
        say kept "config $CONFIG (use --purge to remove)"
    else
        say kept "config $CONFIG (not found)"
    fi
fi

say status OK
exit 0
