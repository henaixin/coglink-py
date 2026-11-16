#!/usr/bin/env bash
# CogLink Client installer / upgrader.
#
# Usage:
#   bash ./install.sh [--skills-dir <path>] [--force-config] [--no-mcp]
#
# Safe to run repeatedly (idempotent). Steps:
#   1. read ~/.coglink-client/install.json -> mode=fresh | uptodate | upgrade
#   2. install bin/coglink-client -> ~/.local/lib/coglink-client/coglink-client
#      (on upgrade the previous binary is kept as coglink-client.bak)
#   3. install client.yaml -> ~/.config/coglink/client.yaml
#      (an existing config is kept unless --force-config is given)
#   4. install every skills/<name>/ -> ~/.claude/skills/<name> (overwrites)
#   5. write ~/.coglink-client/install.json
#   6. run `coglink-client doctor` with the new binary as a self-check
#   7. register MCP entries for every agent client dir that exists (default)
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

  bash ./install.sh [--skills-dir <path>] [--force-config] [--no-mcp]

  --skills-dir <path>  install Skills under <path> (default: ~/.claude/skills)
  --force-config       overwrite an existing ~/.config/coglink/client.yaml
  --no-mcp             do not register the coglink MCP entry automatically
  -h, --help           show this help

MCP registration is on by default: every known agent client directory that
exists is registered with `coglink-client install-mcp --target <name>`.
The same version re-run reports mode=uptodate; a newer package reports
mode=upgrade and keeps the previous binary as .bak.
EOF
}

SKILLS_DIR=""
FORCE_CONFIG=0
MCP_ENABLE=1
while [ $# -gt 0 ]; do
    case "$1" in
        --skills-dir)
            [ $# -ge 2 ] || die "--skills-dir needs a path"
            SKILLS_DIR=$2
            shift
            ;;
        --skills-dir=*) SKILLS_DIR=${1#*=} ;;
        --force-config) FORCE_CONFIG=1 ;;
        --mcp) MCP_ENABLE=1 ;;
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
[ -n "$SKILLS_DIR" ] || SKILLS_DIR="$HOME/.claude/skills"
case "$SKILLS_DIR" in
    /*) ;;
    *) SKILLS_DIR="$PWD/$SKILLS_DIR" ;;
esac

# Snapshot the agent client dirs BEFORE this installer creates
# ~/.claude/skills; otherwise that new directory would look like a client.
HAVE_WORKBUDDY=0; [ -d "$HOME/.workbuddy" ] && HAVE_WORKBUDDY=1
HAVE_PI=0; [ -d "$HOME/.pi/agent" ] && HAVE_PI=1
HAVE_CURSOR=0; [ -d "$HOME/.cursor" ] && HAVE_CURSOR=1
HAVE_CLAUDE=0; [ -d "$HOME/.claude" ] && HAVE_CLAUDE=1
HAVE_TRAE=0
if [ -n "${APPDATA:-}" ] && [ -d "$APPDATA/Trae/User" ]; then HAVE_TRAE=1; fi
if [ -d "$HOME/.trae" ]; then HAVE_TRAE=1; fi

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

# ---- 2. install the binary (keep the old one as .bak on upgrade only)
mkdir -p "$LIB_DIR" || die "cannot create $LIB_DIR"
if [ "$MODE" = upgrade ] && [ -f "$BIN" ]; then
    cp -p "$BIN" "$BIN.bak" || die "cannot back up $BIN"
fi
cp "$PKG_DIR/bin/coglink-client" "$BIN" || die "cannot install $BIN"
chmod 0755 "$BIN" || die "cannot chmod $BIN"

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

# ---- 4. install the Skills, one directory per Skill (docs are stateless: overwrite)
SKILL_COUNT=0
SKILLS_JSON=""
if [ -d "$PKG_DIR/skills" ]; then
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
fi

# ---- 5. record the install state
json_escape() {
    printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'
}
mkdir -p "$STATE_DIR" || die "cannot create $STATE_DIR"
STAMP=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
cat > "$STATE" <<JSON
{
  "version": "$(json_escape "$PKG_VERSION")",
  "installed_at": "$STAMP",
  "binary": "$(json_escape "$BIN")",
  "config": "$(json_escape "$CONFIG")",
  "skills_dir": "$(json_escape "$SKILLS_DIR")",
  "skills": [$SKILLS_JSON]
}
JSON

# ---- 5b. working dirs the client expects to exist
# `kb_reindex` refuses to run when the configured workspace is missing.
mkdir -p "$STATE_DIR/workspace" "$STATE_DIR/logs"

# ---- 6. self-check with the freshly installed binary
# Run inside the state dir so the relative state_dir/workspace from client.yaml
# land in one stable place instead of the unpack directory.
cd "$STATE_DIR" || die "cannot enter $STATE_DIR"
DOCTOR_RC=0
DOCTOR_OUT=$("$BIN" doctor --config "$CONFIG" 2>&1) || DOCTOR_RC=$?
if [ "$DOCTOR_RC" -ne 0 ]; then
    printf '%s\n' "$DOCTOR_OUT" >&2
    echo "install: self-check failed (coglink-client doctor exited $DOCTOR_RC)" >&2
    echo "install: status FAILED; binary/config/Skills are in place, fix the error above and rerun" >&2
    exit "$DOCTOR_RC"
fi
LAST_LINE=$(printf '%s\n' "$DOCTOR_OUT" | sed -n '$p')
TOOLS_LINE=$(printf '%s\n' "$DOCTOR_OUT" | sed -n 's/^  MCP /MCP /p' | head -n 1)
# doctor appends the tool-name list in a full-width parenthesis; keep the count only.
FULLWIDTH_PAREN=$(printf '\xef\xbc\x88')
TOOLS_LINE=${TOOLS_LINE%%"$FULLWIDTH_PAREN"*}
if [ -n "$TOOLS_LINE" ]; then
    SELF_CHECK="$TOOLS_LINE / $LAST_LINE"
else
    SELF_CHECK=$LAST_LINE
fi

# ---- 7. register the MCP entry with every agent client we can detect
# Each client's own config file must already exist: `install-mcp` never creates
# user-level client directories (MCPI-004). A failed target never aborts the
# install; it is reported on the `mcp` summary line and the install still exits 0.
MCP_NOTE=""
MCP_OK=0
MCP_AGENT=""
MCP_ITEMS=""
if [ "$MCP_ENABLE" -eq 1 ]; then
    register_mcp() {
        _label=$1
        _target=$2
        _result_dir="$STATE_DIR/.mcp-result.$$"
        rm -rf "$_result_dir"
        mkdir -p "$_result_dir" || return 0
        _rc=0
        "$BIN" install-mcp --prefix "$LIB_DIR" --binary "$BIN" \
            --config "$CONFIG" --home "$HOME" --target "$_target" \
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
            if [ -z "$MCP_ITEMS" ]; then
                MCP_ITEMS=$_label
            else
                MCP_ITEMS="$MCP_ITEMS, $_label"
            fi
            [ -n "$MCP_AGENT" ] || MCP_AGENT=$_label
            MCP_OK=$((MCP_OK + 1))
        else
            [ -n "$_status" ] || _status="exit $_rc"
            [ -n "$_reason" ] || _reason=$_status
            if [ -z "$MCP_ITEMS" ]; then
                MCP_ITEMS="$_label FAILED ($_reason)"
            else
                MCP_ITEMS="$MCP_ITEMS, $_label FAILED ($_reason)"
            fi
        fi
        return 0
    }

    # Ordered by preference: workbuddy first, so `next` names it when present.
    if [ "$HAVE_WORKBUDDY" -eq 1 ]; then register_mcp workbuddy workbuddy; fi
    if [ "$HAVE_PI" -eq 1 ]; then register_mcp pi pi; fi
    if [ "$HAVE_CURSOR" -eq 1 ]; then register_mcp cursor cursor; fi
    if [ "$HAVE_CLAUDE" -eq 1 ]; then register_mcp claude claude-code; fi
    if [ "$HAVE_TRAE" -eq 1 ]; then register_mcp trae trae-work; fi

    if [ -n "$MCP_ITEMS" ]; then
        MCP_NOTE=$MCP_ITEMS
    else
        MCP_NOTE="skipped (no agent config dir found)"
    fi
else
    MCP_NOTE="disabled (--no-mcp)"
fi

MCP_TOOL_COUNT=$(printf '%s\n' "$TOOLS_LINE" | grep -o '[0-9][0-9]*' | head -n 1)
[ -n "$MCP_TOOL_COUNT" ] || MCP_TOOL_COUNT=17
case "$MCP_AGENT" in
    workbuddy) MCP_AGENT_NAME="WorkBuddy" ;;
    pi) MCP_AGENT_NAME="Pi" ;;
    cursor) MCP_AGENT_NAME="Cursor" ;;
    claude) MCP_AGENT_NAME="Claude Code" ;;
    trae) MCP_AGENT_NAME="Trae" ;;
    *) MCP_AGENT_NAME="" ;;
esac
if [ "$MCP_OK" -gt 0 ]; then
    MCP_NEXT="restart $MCP_AGENT_NAME (or reload its MCP servers) to pick up the $MCP_TOOL_COUNT tools"
else
    MCP_NEXT="run  coglink-client install-mcp --target <your-agent>  then restart it"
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
printf '  %-12s: %s\n' "skills" "$SKILL_COUNT -> $(show_path "$SKILLS_DIR")"
printf '  %-12s: %s\n' "mcp" "$MCP_NOTE"
printf '  %-12s: %s\n' "self-check" "$SELF_CHECK"
printf '  %-12s: %s\n' "status" "OK"
printf '  %-12s: %s\n' "next" "$MCP_NEXT"
exit 0
