#!/bin/sh
# CogLink 安装器（P5-PKG-07）——edge / client 共用同一份脚本。
#
# 契约来源：`docs/refactor/12-交付包与发布.md` §4.4 / §4.5 / §4.7。
# 原则：零交互、离线自足、幂等；不读取也不打印任何凭据。
#
# 用法：
#   ./install.sh --check                只检查环境，不落盘
#   ./install.sh [--no-service] [--prefix DIR]
#   ./install.sh --verify [--prefix DIR] 校验包内文件与 checksums.txt
#
# 默认前缀：root → /opt/coglink-<kind>；非 root → ~/.local/lib/coglink-<kind>。

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
MODE=install
NO_SERVICE=0
PREFIX=""
CHANGED=0
WARN_JSON=""

usage() {
    cat <<'EOF'
CogLink 安装器

  --check            只检查环境并输出 JSON，不修改任何文件
  --verify           校验包内文件与 checksums.txt
  --no-service       只安装文件，不写 systemd 单元
  --prefix <dir>     安装根目录（root 默认 /opt/coglink-<kind>，
                     非 root 默认 ~/.local/lib/coglink-<kind>）
  -h, --help         显示本帮助
EOF
}

die() {
    echo "install: $*" >&2
    exit 2
}

json_escape() {
    printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'
}

add_warning() {
    _escaped=$(json_escape "$1")
    if [ -z "$WARN_JSON" ]; then
        WARN_JSON="\"$_escaped\""
    else
        WARN_JSON="$WARN_JSON, \"$_escaped\""
    fi
}

md5_of() {
    md5sum -- "$1" | cut -d' ' -f1
}

is_root() {
    [ "$(id -u)" -eq 0 ]
}

can_write() {
    _p=$1
    while [ ! -e "$_p" ]; do
        _parent=$(dirname -- "$_p")
        [ "$_parent" != "$_p" ] || break
        _p=$_parent
    done
    [ -d "$_p" ] && [ -w "$_p" ]
}

json_field() {
    # $1 = 文件，$2 = 顶层字符串键
    sed -n "s/.*\"$2\"[[:space:]]*:[[:space:]]*\"\\([^\"]*\\)\".*/\\1/p" "$1" | head -n 1
}

while [ $# -gt 0 ]; do
    case "$1" in
        --check) MODE=check ;;
        --verify) MODE=verify ;;
        --no-service) NO_SERVICE=1 ;;
        --prefix)
            [ $# -ge 2 ] || die "--prefix 需要一个目录参数"
            PREFIX=$2
            shift
            ;;
        --prefix=*) PREFIX=${1#*=} ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "install: 未知参数：$1" >&2
            usage >&2
            exit 2
            ;;
    esac
    shift
done

INSTALL_JSON="$SCRIPT_DIR/install.json"
MANIFEST_JSON="$SCRIPT_DIR/manifest.json"
CHECKSUMS="$SCRIPT_DIR/checksums.txt"

[ -f "$INSTALL_JSON" ] || die "包不完整：缺少 install.json"
[ -f "$CHECKSUMS" ] || die "包不完整：缺少 checksums.txt"

KIND=$(json_field "$INSTALL_JSON" kind)
VERSION=$(json_field "$INSTALL_JSON" version)
[ -n "$KIND" ] || die "install.json 缺少 kind"
[ -n "$VERSION" ] || die "install.json 缺少 version"

BIN_NAME="coglink-$KIND"
BIN_REL="bin/$BIN_NAME"
CONFIG_SAMPLE_REL="config/$KIND.example.yaml"
ARCH=$(uname -m 2>/dev/null || echo unknown)

resolve_paths() {
    if [ "$KIND" = "edge" ]; then
        SERVICE_NAME="coglink-edge.service"
        if is_root; then
            CONFIG_DIR="/etc/coglink-edge"
            STATE_DIR="/var/lib/coglink-edge"
        else
            CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/coglink-edge"
            STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/coglink-edge"
        fi
        CONFIG="$CONFIG_DIR/edge.yaml"
    else
        SERVICE_NAME=""
        CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/coglink"
        STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/coglink"
        CONFIG="$CONFIG_DIR/client.yaml"
    fi
}

default_prefix() {
    if [ -n "$PREFIX" ]; then
        return 0
    fi
    if is_root; then
        PREFIX="/opt/coglink-$KIND"
    else
        PREFIX="$HOME/.local/lib/coglink-$KIND"
    fi
}

# 逐文件校验；失败时点名第一个/所有不匹配文件。只读。
verify_root() {
    _root=$1
    _sums="$_root/checksums.txt"
    if [ ! -f "$_sums" ]; then
        echo "verify: FAILED 缺少 $_sums" >&2
        return 1
    fi
    _failed=0
    _checked=0
    while IFS= read -r _line || [ -n "$_line" ]; do
        [ -n "$_line" ] || continue
        case "$_line" in
            *"  "*) ;;
            *)
                echo "verify: FAILED 校验行格式不对：$_line" >&2
                _failed=$((_failed + 1))
                continue
                ;;
        esac
        _expected=${_line%%  *}
        _path=${_line#*  }
        _target="$_root/$_path"
        _checked=$((_checked + 1))
        if [ ! -f "$_target" ]; then
            echo "verify: MISSING $_path" >&2
            _failed=$((_failed + 1))
            continue
        fi
        _actual=$(md5_of "$_target")
        if [ "$_actual" != "$_expected" ]; then
            echo "verify: mismatch $_path (expected $_expected, got $_actual)" >&2
            _failed=$((_failed + 1))
        fi
    done < "$_sums"
    if [ "$_failed" -ne 0 ]; then
        echo "verify: FAILED ($_failed file(s))" >&2
        return 1
    fi
    echo "verify: OK ($_checked files)"
    return 0
}

copy_file() {
    _src=$1
    _dst=$2
    _mode=$3
    if [ -f "$_dst" ] && [ "$(md5_of "$_src")" = "$(md5_of "$_dst")" ]; then
        chmod "$_mode" "$_dst"
        return 0
    fi
    mkdir -p "$(dirname -- "$_dst")"
    cp -- "$_src" "$_dst.tmp.$$"
    chmod "$_mode" "$_dst.tmp.$$"
    mv -- "$_dst.tmp.$$" "$_dst"
    CHANGED=1
}

print_check() {
    default_prefix
    resolve_paths

    _package_ok=0
    if [ -f "$BIN_REL_FILE" ] && [ -f "$CONFIG_SAMPLE_FILE" ] && [ -f "$MANIFEST_JSON" ]; then
        _package_ok=1
    fi
    if [ "$_package_ok" -eq 1 ]; then
        if ! verify_root "$SCRIPT_DIR" >/dev/null 2>&1; then
            _package_ok=0
        fi
    fi

    _prefix_ok=0
    if can_write "$PREFIX"; then
        _prefix_ok=1
    fi

    _config_ok=0
    if [ -f "$CONFIG" ] || can_write "$CONFIG_DIR"; then
        _config_ok=1
    fi

    _existing=0
    if [ -f "$PREFIX/manifest.json" ]; then
        _existing=1
    fi

    _writable=""
    for _candidate in "/opt/coglink-$KIND" "$HOME/.local/lib/coglink-$KIND"; do
        if can_write "$_candidate"; then
            _escaped=$(json_escape "$_candidate")
            if [ -z "$_writable" ]; then
                _writable="\"$_escaped\""
            else
                _writable="$_writable, \"$_escaped\""
            fi
        fi
    done

    _ready=true
    if [ "$_package_ok" -eq 0 ] || [ "$_prefix_ok" -eq 0 ] || [ "$_config_ok" -eq 0 ]; then
        _ready=false
    fi

    printf '{\n'
    printf '  "pack": "coglink-%s",\n' "$KIND"
    printf '  "version": "%s",\n' "$VERSION"
    printf '  "ready": %s,\n' "$_ready"
    printf '  "platform": {"os": "linux", "arch": "%s"},\n' "$(json_escape "$ARCH")"
    printf '  "prefix": "%s",\n' "$(json_escape "$PREFIX")"
    printf '  "config": "%s",\n' "$(json_escape "$CONFIG")"
    printf '  "state_dir": "%s",\n' "$(json_escape "$STATE_DIR")"
    printf '  "writable_prefixes": [%s],\n' "$_writable"
    printf '  "existing_install": %s,\n' "$([ "$_existing" -eq 1 ] && echo true || echo false)"
    printf '  "checks": [\n'
    printf '    {"id": "package_integrity", "ok": %s},\n' "$([ "$_package_ok" -eq 1 ] && echo true || echo false)"
    printf '    {"id": "prefix_writable", "ok": %s},\n' "$([ "$_prefix_ok" -eq 1 ] && echo true || echo false)"
    printf '    {"id": "config_writable", "ok": %s},\n' "$([ "$_config_ok" -eq 1 ] && echo true || echo false)"
    printf '    {"id": "systemd", "ok": %s}\n' "$([ -n "$SERVICE_NAME" ] && command -v systemctl >/dev/null 2>&1 && echo true || echo false)"
    printf '  ],\n'
    printf '  "next_action": %s\n' "$([ "$_ready" = false ] && echo '"rerun_as_root"' || echo null)"
    printf '}\n'
}

do_verify() {
    _root=${PREFIX:-$SCRIPT_DIR}
    verify_root "$_root"
}

do_install() {
    default_prefix
    resolve_paths

    [ -f "$SCRIPT_DIR/$BIN_REL" ] || die "包不完整：缺少 $BIN_REL"
    [ -f "$SCRIPT_DIR/$CONFIG_SAMPLE_REL" ] || die "包不完整：缺少 $CONFIG_SAMPLE_REL"

    if ! can_write "$PREFIX"; then
        echo "install: E_PERM 目标目录不可写：$PREFIX" >&2
        echo "install: next_action=rerun_as_root（或改用 --prefix 指定可写目录）" >&2
        exit 2
    fi

    _existed=0
    if [ -f "$PREFIX/manifest.json" ]; then
        _existed=1
    fi

    copy_file "$SCRIPT_DIR/install.sh" "$PREFIX/install.sh" 0755
    copy_file "$SCRIPT_DIR/install.json" "$PREFIX/install.json" 0644
    copy_file "$SCRIPT_DIR/manifest.json" "$PREFIX/manifest.json" 0644
    copy_file "$SCRIPT_DIR/checksums.txt" "$PREFIX/checksums.txt" 0644
    copy_file "$SCRIPT_DIR/$BIN_REL" "$PREFIX/$BIN_REL" 0755
    copy_file "$SCRIPT_DIR/$CONFIG_SAMPLE_REL" "$PREFIX/$CONFIG_SAMPLE_REL" 0644

    if ! can_write "$CONFIG_DIR"; then
        echo "install: E_PERM 配置目录不可写：$CONFIG_DIR" >&2
        echo "install: next_action=rerun_as_root" >&2
        exit 2
    fi
    mkdir -p "$CONFIG_DIR"
    if [ ! -f "$CONFIG" ]; then
        cp -- "$SCRIPT_DIR/$CONFIG_SAMPLE_REL" "$CONFIG.tmp.$$"
        chmod 0600 "$CONFIG.tmp.$$"
        mv -- "$CONFIG.tmp.$$" "$CONFIG"
        CHANGED=1
        _config_state=created
    else
        _config_state=unchanged
    fi

    mkdir -p "$STATE_DIR"
    chmod 0700 "$STATE_DIR"

    if ! is_root; then
        mkdir -p "$HOME/.local/bin"
        ln -sfn "$PREFIX/$BIN_REL" "$HOME/.local/bin/$BIN_NAME"
    fi

    _service_installed=false
    _service_active=not_installed
    if [ "$KIND" = "edge" ] && [ "$NO_SERVICE" -eq 0 ]; then
        if is_root && command -v systemctl >/dev/null 2>&1 && [ -d /etc/systemd/system ]; then
            _unit="/etc/systemd/system/$SERVICE_NAME"
            {
                printf '[Unit]\n'
                printf 'Description=CogLink edge agent\n'
                printf 'After=network-online.target\n\n'
                printf '[Service]\n'
                printf 'ExecStart=%s/%s run --config %s\n' "$PREFIX" "$BIN_REL" "$CONFIG"
                printf 'Restart=always\n'
                printf 'RestartSec=5\n\n'
                printf '[Install]\n'
                printf 'WantedBy=multi-user.target\n'
            } > "$_unit"
            systemctl daemon-reload >/dev/null 2>&1 || true
            if systemctl enable --now "$SERVICE_NAME" >/dev/null 2>&1; then
                _service_active=running
            else
                _service_active=unknown
                add_warning "systemd 单元已写入，但 enable/start 失败；请手动检查 $SERVICE_NAME"
            fi
            _service_installed=true
        else
            add_warning "未安装服务（无 root 或无 systemd）：文件已就绪，稍后手动启动"
        fi
    elif [ "$KIND" = "edge" ]; then
        add_warning "--no-service：未写 systemd 单元，文件与配置已安装"
    fi

    if ! verify_root "$PREFIX" >&2; then
        echo "install: FAILED 安装后校验不通过，已停止；请按上面的文件路径排查" >&2
        exit 3
    fi

    _result=installed
    if [ "$_existed" -eq 1 ]; then
        if [ "$CHANGED" -eq 1 ]; then
            _result=repaired
        else
            _result=unchanged
        fi
    fi

    if [ "$KIND" = "edge" ] && [ "$_service_installed" = false ]; then
        _next_step="安装已完成（未装服务）。稍后手动运行：$PREFIX/$BIN_REL doctor --json"
        _next_steps="\"手动自检：$PREFIX/$BIN_REL doctor --json\", \"需要常驻时自行创建 systemd 单元并指向 $CONFIG\""
    elif [ "$KIND" = "edge" ]; then
        _next_step="在 center 管理页面确认设备上线"
        _next_steps="\"查看状态：$PREFIX/$BIN_REL status --json\""
    else
        _next_step="编辑 $CONFIG 填好 center 地址后运行 $PREFIX/$BIN_REL doctor"
        _next_steps="\"编辑配置：$CONFIG\", \"自检：$PREFIX/$BIN_REL doctor\""
    fi

    printf '{\n'
    printf '  "pack": "coglink-%s",\n' "$KIND"
    printf '  "version": "%s",\n' "$VERSION"
    printf '  "result": "%s",\n' "$_result"
    printf '  "prefix": "%s",\n' "$(json_escape "$PREFIX")"
    printf '  "current": "%s",\n' "$(json_escape "$PREFIX")"
    printf '  "rollback_available": false,\n'
    printf '  "service": {"installed": %s, "name": %s, "active": "%s"},\n' \
        "$_service_installed" \
        "$([ -n "$SERVICE_NAME" ] && printf '"%s"' "$SERVICE_NAME" || printf null)" \
        "$_service_active"
    printf '  "enroll": {"attempted": false, "registered": false, "device_code": null},\n'
    printf '  "self_check": "ok",\n'
    printf '  "mcp": "not_installed",\n'
    printf '  "config": {"path": "%s", "state": "%s"},\n' "$(json_escape "$CONFIG")" "$_config_state"
    printf '  "warnings": [%s],\n' "$WARN_JSON"
    printf '  "next_step": "%s",\n' "$(json_escape "$_next_step")"
    printf '  "next_steps": [%s]\n' "$_next_steps"
    printf '}\n'
}

BIN_REL_FILE="$SCRIPT_DIR/$BIN_REL"
CONFIG_SAMPLE_FILE="$SCRIPT_DIR/$CONFIG_SAMPLE_REL"

case "$MODE" in
    check)
        print_check
        ;;
    verify)
        do_verify
        ;;
    install)
        do_install
        ;;
esac
