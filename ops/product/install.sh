#!/usr/bin/env bash
# CogLink Client installer / upgrader.
#
# Usage:
#   bash ./install.sh [--skills-dir <path>] [--mcp-target <name>]
#                     [--force-config] [--no-skills] [--no-mcp]
#
# The installer does not guess where an agent keeps its Skills or its MCP
# config. It installs the binary, the config and the state, runs a self-check
# and prints an "AGENT ACTION REQUIRED" block with the exact package paths.
# Copying Skills and merging the MCP entry is the agent's job.
#
# Steps:
#   1. read ~/.coglink-client/install.json -> fresh | uptodate | upgrade
#   2. install bin/coglink-client -> ~/.local/lib/coglink-client/coglink-client
#      (upgrade keeps the previous binary as coglink-client.bak; if a
#       coglink-client process is running the replacement is skipped)
#   3. install client.yaml -> ~/.config/coglink/client.yaml
#      (an existing config is kept unless --force-config is given)
#   4. create ~/.coglink-client/workspace and ~/.coglink-client/logs
#   5. write ~/.coglink-client/install.json
#   6. run `coglink-client doctor` with the new binary as a self-check
#   7. print the summary plus the AGENT ACTION REQUIRED block
#
# Explicit overrides (humans and CI only; both are OFF by default):
#   --skills-dir <path>  copy the package Skills into <path>
#   --mcp-target <name>  write the coglink MCP entry for that agent client
#
# Exit code: 0 on success; non-zero on failure (raw error goes to stderr).
# ASCII only.

set -eu

PKG_VERSION="__PKG_VERSION__"
PKG_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

die() {
    echo "install: $*" >&2
    exit 1
}

usage() {
    cat <<'EOF'
CogLink Client installer (Linux/macOS)

  bash ./install.sh [--skills-dir <path>] [--mcp-target <name>]
                    [--force-config] [--no-skills] [--no-mcp]

  --skills-dir <path>  copy the package Skills into <path> (off by default)
  --mcp-target <name>  write the coglink MCP entry for <name> (off by default)
  --workspace <path>   absolute workspace path written into client.yaml
  --force-config       overwrite an existing ~/.config/coglink/client.yaml
  --no-skills          never copy Skills (default anyway)
  --no-mcp             never write any MCP config (default anyway)
  -h, --help           show this help

By default nothing is copied into an agent directory. The summary lists the
package paths for the Skills and the MCP entry, and the agent installs them
following its own directory conventions. The same version re-run reports
mode=uptodate; a newer package reports mode=upgrade and keeps the previous
binary as .bak.
EOF
}

SKILLS_DIR=""
MCP_TARGET=""
WORKSPACE=""
FORCE_CONFIG=0
SKILLS_ENABLE=1
MCP_ENABLE=1
while [ $# -gt 0 ]; do
    case "$1" in
        --skills-dir)
            [ $# -ge 2 ] || die "--skills-dir needs a path"
            SKILLS_DIR=$2
            shift
            ;;
        --skills-dir=*) SKILLS_DIR=${1#*=} ;;
        --mcp-target)
            [ $# -ge 2 ] || die "--mcp-target needs a name"
            MCP_TARGET=$2
            shift
            ;;
        --mcp-target=*) MCP_TARGET=${1#*=} ;;
        --workspace)
            [ $# -ge 2 ] || die "--workspace needs a path"
            WORKSPACE=$2
            shift
            ;;
        --workspace=*) WORKSPACE=${1#*=} ;;
        --force-config) FORCE_CONFIG=1 ;;
        --no-skills) SKILLS_ENABLE=0 ;;
        --no-mcp) MCP_ENABLE=0 ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "install: unknown argument: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
    shift
done

[ -n "${HOME:-}" ] || die "HOME is not set"
[ -f "$PKG_DIR/bin/coglink-client" ] || die "package is incomplete: bin/coglink-client is missing"
[ -f "$PKG_DIR/client.yaml" ] || die "package is incomplete: client.yaml is missing"

STATE_DIR="$HOME/.coglink-client"
STATE="$STATE_DIR/install.json"
LIB_DIR="$HOME/.local/lib/coglink-client"
BIN="$LIB_DIR/coglink-client"
CONFIG_DIR="$HOME/.config/coglink"
CONFIG="$CONFIG_DIR/client.yaml"
if [ -n "$SKILLS_DIR" ]; then
    case "$SKILLS_DIR" in
        /*) ;;
        *) SKILLS_DIR="$PWD/$SKILLS_DIR" ;;
    esac
fi

# ---- 1. read the previous install state
OLD_VERSION=""
if [ -f "$STATE" ]; then
    OLD_VERSION=$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$STATE" | head -n 1)
fi
if [ -z "$OLD_VERSION" ]; then
    MODE=fresh
    MODE_TEXT="fresh"
elif [ "$OLD_VERSION" = "$PKG_VERSION" ]; then
    MODE=uptodate
    MODE_TEXT="uptodate"
else
    MODE=upgrade
    MODE_TEXT="upgrade ($OLD_VERSION -> $PKG_VERSION)"
fi

# ---- 2. install the binary, unless the old one is still running
# Replacing a running executable fails on Windows and leaves a half-written
# file on some Unix systems. Skipping the replacement keeps the install
# usable; asking the agent to exit is the safest upgrade path.
count_running() {
    if command -v pgrep >/dev/null 2>&1; then
        pgrep -u "$(id -u)" -x coglink-client 2>/dev/null | wc -l | tr -d ' '
        return 0
    fi
    ps -u "$(id -u)" -o comm= 2>/dev/null | awk '$1 == "coglink-client" { n++ } END { print n + 0 }'
}

mkdir -p "$LIB_DIR" || die "cannot create $LIB_DIR"
RUNNING=$(count_running)
BIN_REPLACED=1
if [ "${RUNNING:-0}" -gt 0 ]; then
    BIN_REPLACED=0
    echo "WARNING: coglink-client is running ($RUNNING processes); asking the agent to exit is the safest upgrade path"
else
    if [ "$MODE" = upgrade ] && [ -f "$BIN" ]; then
        cp -p "$BIN" "$BIN.bak" || die "cannot back up $BIN"
    fi
    cp "$PKG_DIR/bin/coglink-client" "$BIN" || die "cannot install $BIN"
    chmod 0755 "$BIN" || die "cannot chmod $BIN"
fi

# ---- 3. install the config (never clobber an existing one by default)
mkdir -p "$CONFIG_DIR" || die "cannot create $CONFIG_DIR"
if [ -f "$CONFIG" ] && [ "$FORCE_CONFIG" -eq 0 ]; then
    CONFIG_NOTE="kept existing"
else
    if [ -f "$CONFIG" ]; then
        CONFIG_NOTE="overwritten"
    else
        CONFIG_NOTE="installed"
    fi
    cp "$PKG_DIR/client.yaml" "$CONFIG" || die "cannot install $CONFIG"
    chmod 0600 "$CONFIG" || die "cannot chmod $CONFIG"
fi

# ---- 4. working dirs the client expects to exist
# The workspace path is stored as an ABSOLUTE path in client.yaml so that the
# runtime never has to guess: it reads the value and uses it as-is.
if [ -z "$WORKSPACE" ]; then
    WORKSPACE="${COGLINK_WORKSPACE:-$STATE_DIR/workspace}"
    WORKSPACE_SOURCE="default"
else
    WORKSPACE_SOURCE="explicit"
fi
mkdir -p "$WORKSPACE" "$STATE_DIR/logs" || die "cannot create $WORKSPACE"
if [ -f "$CONFIG" ]; then
    _tmp="$CONFIG.tmp.$$"
    # Replace the existing `workspace:` line under knowledge: with the absolute path.
    awk -v ws="$WORKSPACE" '
        /^[[:space:]]*workspace:[[:space:]]/ { print "  workspace: \"" ws "\""; next }
        { print }
    ' "$CONFIG" > "$_tmp" && mv "$_tmp" "$CONFIG" && chmod 0600 "$CONFIG" \
        || { rm -f "$_tmp"; die "cannot pin workspace path in $CONFIG"; }
fi

# ---- 5. Skills: only when the caller explicitly asked for a directory
SKILLS_INSTALLED=0
SKILL_COUNT=0
SKILLS_JSON=""
if [ -n "$SKILLS_DIR" ] && [ "$SKILLS_ENABLE" -eq 1 ] && [ -d "$PKG_DIR/skills" ]; then
    mkdir -p "$SKILLS_DIR" || die "cannot create $SKILLS_DIR"
    for src in "$PKG_DIR"/skills/*; do
        [ -d "$src" ] || continue
        name=$(basename -- "$src")
        [ -n "$name" ] || continue
        dest="$SKILLS_DIR/$name"
        rm -rf "$dest" || die "cannot replace $dest"
        cp -R "$src" "$dest" || die "cannot install $dest"
        if [ -f "$src/SKILL.md" ]; then
            SKILL_COUNT=$((SKILL_COUNT + 1))
            if [ -z "$SKILLS_JSON" ]; then
                SKILLS_JSON="\"$name\""
            else
                SKILLS_JSON="$SKILLS_JSON, \"$name\""
            fi
        fi
    done
    SKILLS_INSTALLED=1
fi

# ---- 6. MCP: only when the caller explicitly named a target
MCP_CONFIGURED=0
MCP_ATTEMPTED=0
MCP_NOTE=""
if [ -n "$MCP_TARGET" ] && [ "$MCP_ENABLE" -eq 1 ]; then
    MCP_ATTEMPTED=1
    _result_dir="$STATE_DIR/.mcp-result.$$"
    rm -rf "$_result_dir"
    mkdir -p "$_result_dir" || die "cannot create $_result_dir"
    _rc=0
    "$BIN" install-mcp --prefix "$LIB_DIR" --binary "$BIN" \
        --config "$CONFIG" --home "$HOME" --target "$MCP_TARGET" \
        --result-dir "$_result_dir" >/dev/null 2>&1 || _rc=$?
    _status=""
    _reason=""
    if [ -f "$_result_dir/mcp.json" ]; then
        _status=$(sed -n 's/.*"status"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' \
            "$_result_dir/mcp.json" | head -n 1)
        _reason=$(sed -n 's/.*"reason"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' \
            "$_result_dir/mcp.json" | head -n 1)
    fi
    rm -rf "$_result_dir"
    if [ "$_rc" -eq 0 ] && [ "$_status" = "configured" ]; then
        MCP_CONFIGURED=1
        MCP_NOTE="$MCP_TARGET configured"
    else
        [ -n "$_status" ] || _status="exit $_rc"
        [ -n "$_reason" ] || _reason=$_status
        MCP_NOTE="$MCP_TARGET FAILED ($_reason)"
    fi
fi

# ---- 7. record the install state
json_escape() {
    printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'
}
mkdir -p "$STATE_DIR" || die "cannot create $STATE_DIR"
STAMP=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
if [ "$SKILLS_INSTALLED" -eq 1 ]; then
    SKILLS_STATE=",
  \"skills_dir\": \"$(json_escape "$SKILLS_DIR")\",
  \"skills\": [$SKILLS_JSON]"
else
    SKILLS_STATE=""
fi
cat > "$STATE" <<JSON
{
  "version": "$(json_escape "$PKG_VERSION")",
  "installed_at": "$STAMP",
  "binary": "$(json_escape "$BIN")",
  "config": "$(json_escape "$CONFIG")",
  "binary_replaced": $([ "$BIN_REPLACED" -eq 1 ] && echo true || echo false)$SKILLS_STATE
}
JSON

# ---- 8. self-check with the installed binary
# Run inside the state dir so the relative state_dir/workspace from client.yaml
# land in one stable place instead of the unpack directory.
TOOL_COUNT=17
if [ -x "$BIN" ]; then
    cd "$STATE_DIR" || die "cannot enter $STATE_DIR"
    DOCTOR_RC=0
    DOCTOR_OUT=$("$BIN" doctor --config "$CONFIG" 2>&1) || DOCTOR_RC=$?
    if [ "$DOCTOR_RC" -ne 0 ]; then
        printf '%s\n' "$DOCTOR_OUT" >&2
        echo "install: self-check failed (coglink-client doctor exited $DOCTOR_RC)" >&2
        echo "install: status FAILED; binary/config are in place, fix the error above and rerun" >&2
        exit "$DOCTOR_RC"
    fi
    LAST_LINE=$(printf '%s\n' "$DOCTOR_OUT" | sed -n '$p')
    TOOLS_LINE=$(printf '%s\n' "$DOCTOR_OUT" | sed -n 's/^  MCP /MCP /p' | head -n 1)
    # doctor appends the tool-name list in a full-width parenthesis; keep the count only.
    FULLWIDTH_PAREN=$(printf '\xef\xbc\x88')
    TOOLS_LINE=${TOOLS_LINE%%"$FULLWIDTH_PAREN"*}
    if [ -n "$TOOLS_LINE" ]; then
        SELF_CHECK="$TOOLS_LINE / $LAST_LINE"
        _count=$(printf '%s\n' "$TOOLS_LINE" | grep -o '[0-9][0-9]*' | head -n 1)
        [ -n "$_count" ] || _count=17
        TOOL_COUNT=$_count
    else
        SELF_CHECK=$LAST_LINE
    fi
else
    SELF_CHECK="skipped (binary not replaced)"
fi

# ---- 9. summary
STATUS="OK"
if [ "$BIN_REPLACED" -eq 0 ]; then
    STATUS="PARTIAL (binary not replaced)"
fi

show_path() {
    case "$1" in
        "$HOME"/*) printf '~%s' "${1#"$HOME"}" ;;
        "$HOME") printf '~' ;;
        *) printf '%s' "$1" ;;
    esac
}

printf 'CogLink Client %s\n' "$PKG_VERSION"
printf '  %-12s: %s\n' "mode" "$MODE_TEXT"
printf '  %-12s: %s\n' "binary" "$(show_path "$BIN")"
printf '  %-12s: %s\n' "config" "$(show_path "$CONFIG") ($CONFIG_NOTE)"
if [ "$SKILLS_INSTALLED" -eq 1 ]; then
    printf '  %-12s: %s\n' "skills" "$SKILL_COUNT -> $(show_path "$SKILLS_DIR")"
fi
if [ "$MCP_ATTEMPTED" -eq 1 ]; then
    printf '  %-12s: %s\n' "mcp" "$MCP_NOTE"
fi
printf '  %-12s: %s\n' "state" "$(show_path "$STATE")"
printf '  %-12s: %s\n' "self-check" "$SELF_CHECK"
printf '  %-12s: %s\n' "status" "$STATUS"

# Enumerate what the agent still has to place. The installer never copies
# into an agent directory unless asked, so this block is the hand-off.
SKILL_FOLDERS=0
SHARED_DOCS=0
SKILL_NAMES=""
if [ -d "$PKG_DIR/skills" ]; then
    for src in "$PKG_DIR"/skills/*; do
        [ -d "$src" ] || continue
        name=$(basename -- "$src")
        if [ -f "$src/SKILL.md" ]; then
            SKILL_FOLDERS=$((SKILL_FOLDERS + 1))
            SKILL_NAMES="$SKILL_NAMES $name"
        elif [ "$name" = "_shared" ]; then
            SHARED_DOCS=1
        fi
    done
fi

printf '\n'
printf '  AGENT ACTION REQUIRED\n'
if [ "$WORKSPACE_SOURCE" = "default" ]; then
    printf '  0) workspace defaulted to %s\n' "$WORKSPACE"
    printf '     rerun with --workspace <absolute path> to choose another location\n'
fi

_step=0
if [ "$SKILLS_INSTALLED" -eq 0 ] && [ "$SKILL_FOLDERS" -gt 0 ]; then
    _step=$((_step + 1))
    printf '  %d) copy these %d skill folders into YOUR skills directory:\n' "$_step" "$SKILL_FOLDERS"
    for name in $SKILL_NAMES; do
        printf '       %s/skills/%s\n' "$PKG_DIR" "$name"
    done
    if [ "$SHARED_DOCS" -eq 1 ]; then
        printf '     (+ _shared, if your loader reads shared docs)\n'
    fi
fi
if [ "$MCP_CONFIGURED" -eq 0 ] && [ -f "$PKG_DIR/mcp/coglink.mcp.json" ]; then
    _step=$((_step + 1))
    printf '  %d) merge this entry into YOUR MCP config:\n' "$_step"
    printf '       %s/mcp/coglink.mcp.json\n' "$PKG_DIR"
    printf '     command:\n'
    printf '       %s mcp\n' "$BIN"
fi
_step=$((_step + 1))
printf '  %d) restart the agent so the %s tools and the skills load\n' "$_step" "$TOOL_COUNT"
exit 0
