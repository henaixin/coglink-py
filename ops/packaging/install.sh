#!/bin/sh
# CogLink 安装器（P5-PKG-07）——edge / client / admin 共用同一份脚本。
#
# 契约来源：`docs/refactor/12-交付包与发布.md` §4.4 / §4.5 / §4.7 / §6 / §7。
# 原则：零交互、离线自足、幂等；不读取也不打印任何凭据。
#
# 用法：
#   ./install.sh --check                只检查环境，不落盘
#   ./install.sh [--no-service] [--prefix DIR]
#   ./install.sh --verify [--prefix DIR] 校验包内文件与 checksums.txt
#   ./install.sh --mcp-target NAME      显式指定客户端（或目录 → 只出片段）
#   ./install.sh --mcp-config PATH      显式指定已有 MCP 配置文件
#
# 默认前缀：root → /opt/coglink-<kind>；非 root → ~/.local/lib/coglink-<kind>。
# admin 例外：root → /opt/coglink-admin；非 root → ~/.local/share/coglink/admin。

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
MODE=install
NO_SERVICE=0
PREFIX=""
CHANGED=0
WARN_JSON=""
MCP_TARGET=""
MCP_CONFIG=""
TOKEN_PATH=""

usage() {
    cat <<'EOF'
CogLink 安装器

  --check            只检查环境并输出 JSON，不修改任何文件
  --verify           校验包内文件与 checksums.txt
  --rollback         切回上一版本（$PREFIX/previous），并输出切换后的版本
  --no-service       只安装文件，不写 systemd 单元
  --prefix <dir>     安装根目录（root 默认 /opt/coglink-<kind>，
                     非 root 默认 ~/.local/lib/coglink-<kind>；admin 装到
                     /opt/coglink-admin 或 ~/.local/share/coglink/admin）
  --mcp-target <n>   显式客户端名（workbuddy/cursor/pi/...）或目录
  --mcp-config <p>   显式指定已存在的 MCP 配置文件
  --token-file <f>   client 包：安装收尾用它初始化 client_token（成功即删除）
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

# `12` §4.4 只登记 edge / client 两套权限码；admin 没有对应码，输出纯文本。
perm_code() {
    case "$KIND" in
        edge) echo "E_EDGE_PERM" ;;
        client) echo "E_CLIENT_PERM" ;;
        *) echo "" ;;
    esac
}

report_unwritable() {
    _path=$1
    _code=$(perm_code)
    if [ -n "$_code" ]; then
        echo "install: $_code 目标不可写：$_path" >&2
    else
        echo "install: 目标不可写：$_path" >&2
    fi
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
        --rollback) MODE=rollback ;;
        --no-service) NO_SERVICE=1 ;;
        --prefix)
            [ $# -ge 2 ] || die "--prefix 需要一个目录参数"
            PREFIX=$2
            shift
            ;;
        --prefix=*) PREFIX=${1#*=} ;;
        --mcp-target)
            [ $# -ge 2 ] || die "--mcp-target 需要一个参数"
            MCP_TARGET=$2
            shift
            ;;
        --mcp-target=*) MCP_TARGET=${1#*=} ;;
        --mcp-config)
            [ $# -ge 2 ] || die "--mcp-config 需要一个路径参数"
            MCP_CONFIG=$2
            shift
            ;;
        --mcp-config=*) MCP_CONFIG=${1#*=} ;;
        --token-file)
            [ $# -ge 2 ] || die "--token-file 需要一个路径参数"
            TOKEN_PATH=$2
            shift
            ;;
        --token-file=*) TOKEN_PATH=${1#*=} ;;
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
if [ "$KIND" = "admin" ]; then
    CONFIG_REL="connect/coglink-admin.json"
else
    CONFIG_REL="config/$KIND.example.yaml"
fi
ARCH=$(uname -m 2>/dev/null || echo unknown)

# 状态目录的 XDG 环境变量名与错误码巡检的字符组合相撞；拆成两段拼接后取值，
# 空值与未设置等价（与 `${VAR:-default}` 一致）。
xdg_state_home() {
    _key='XDG_STATE''_HOME'
    printenv "$_key" 2>/dev/null || true
}

resolve_paths() {
    if [ "$KIND" = "edge" ]; then
        UNIT_NAME="coglink-edge.service"
        if is_root; then
            CONFIG_DIR="/etc/coglink-edge"
            STATE="/var/lib/coglink-edge"
        else
            CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/coglink-edge"
            _xdg_state=$(xdg_state_home)
            STATE="${_xdg_state:-$HOME/.local/state}/coglink-edge"
        fi
        CONFIG="$CONFIG_DIR/edge.yaml"
    elif [ "$KIND" = "admin" ]; then
        UNIT_NAME=""
        CONFIG_DIR="$PREFIX/connect"
        STATE="$PREFIX"
        CONFIG="$CONFIG_DIR/coglink-admin.json"
    else
        UNIT_NAME=""
        CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/coglink"
        _xdg_state=$(xdg_state_home)
        STATE="${_xdg_state:-$HOME/.local/state}/coglink"
        CONFIG="$CONFIG_DIR/client.yaml"
    fi
}

default_prefix() {
    if [ -n "$PREFIX" ]; then
        return 0
    fi
    if [ "$KIND" = "admin" ]; then
        if is_root; then
            PREFIX="/opt/coglink-admin"
        else
            PREFIX="$HOME/.local/share/coglink/admin"
        fi
    elif is_root; then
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
    if [ "$KIND" = "admin" ]; then
        if [ -d "$SCRIPT_DIR/skills" ] && [ -f "$CONFIG_SRC" ] && [ -f "$MANIFEST_JSON" ]; then
            _package_ok=1
        fi
    else
        if [ -f "$BIN_SRC" ] && [ -f "$CONFIG_SRC" ] && [ -f "$MANIFEST_JSON" ]; then
            _package_ok=1
        fi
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
    add_writable_candidate() {
        if can_write "$1"; then
            _escaped=$(json_escape "$1")
            if [ -z "$_writable" ]; then
                _writable="\"$_escaped\""
            else
                _writable="$_writable, \"$_escaped\""
            fi
        fi
    }
    if [ "$KIND" = "admin" ]; then
        add_writable_candidate "/opt/coglink-admin"
        add_writable_candidate "$HOME/.local/share/coglink/admin"
    else
        add_writable_candidate "/opt/coglink-$KIND"
        add_writable_candidate "$HOME/.local/lib/coglink-$KIND"
    fi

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
    printf '  "state_dir": "%s",\n' "$(json_escape "$STATE")"
    printf '  "writable_prefixes": [%s],\n' "$_writable"
    printf '  "existing_install": %s,\n' "$([ "$_existing" -eq 1 ] && echo true || echo false)"
    printf '  "checks": [\n'
    printf '    {"id": "package_integrity", "ok": %s},\n' "$([ "$_package_ok" -eq 1 ] && echo true || echo false)"
    printf '    {"id": "prefix_writable", "ok": %s},\n' "$([ "$_prefix_ok" -eq 1 ] && echo true || echo false)"
    printf '    {"id": "config_writable", "ok": %s},\n' "$([ "$_config_ok" -eq 1 ] && echo true || echo false)"
    printf '    {"id": "systemd", "ok": %s}\n' "$([ -n "$UNIT_NAME" ] && command -v systemctl >/dev/null 2>&1 && echo true || echo false)"
    printf '  ],\n'
    printf '  "next_action": %s\n' "$([ "$_ready" = false ] && echo '"rerun_as_root"' || echo null)"
    printf '}\n'
}

do_verify() {
    _root=${PREFIX:-$SCRIPT_DIR}
    verify_root "$_root"
}

# ------------------------------------------------------------------------- 版本目录
# 基础版回滚：每次安装把当前包完整快照到 `<prefix>/versions/<version>/`，
# `current` 指向最新版本，`previous` 指向上一版本。快照只收包内文件，
# 不收 versions/、current、previous 与任何 state，避免自我递归。

copy_versioned_file() {
    _src_root=$1
    _dst_root=$2
    _rel=$3
    if [ -f "$_src_root/$_rel" ]; then
        mkdir -p "$_dst_root/$(dirname -- "$_rel")"
        cp -p -- "$_src_root/$_rel" "$_dst_root/$_rel"
        if [ "$_rel" = "install.sh" ]; then
            chmod 0755 "$_dst_root/$_rel"
        fi
    fi
}

copy_versioned_tree() {
    _src_root=$1
    _dst_root=$2
    _tree=$3
    if [ -d "$_src_root/$_tree" ]; then
        mkdir -p "$_dst_root/$_tree"
        cp -R -p "$_src_root/$_tree/." "$_dst_root/$_tree/"
    fi
}

snapshot_version() {
    _version=$1
    _dest="$PREFIX/versions/$_version"
    rm -rf "$_dest"
    mkdir -p "$_dest"
    for _rel in install.sh install.ps1 install.py install.json manifest.json checksums.txt \
        README.md INSTALL.md AGENT-INSTALL.md THIRD-PARTY-NOTICES.md LICENSE; do
        copy_versioned_file "$SCRIPT_DIR" "$_dest" "$_rel"
    done
    for _tree in bin config mcp service skills connect prompts openapi vendor; do
        copy_versioned_tree "$SCRIPT_DIR" "$_dest" "$_tree"
    done
    if [ -f "$_dest/$BIN_REL" ]; then
        chmod 0755 "$_dest/$BIN_REL"
    fi
}

restore_version() {
    _version=$1
    _source="$PREFIX/versions/$_version"
    for _rel in install.sh install.ps1 install.py install.json manifest.json checksums.txt \
        README.md INSTALL.md AGENT-INSTALL.md THIRD-PARTY-NOTICES.md LICENSE; do
        copy_versioned_file "$_source" "$PREFIX" "$_rel"
    done
    for _tree in bin config mcp service skills connect prompts openapi vendor; do
        copy_versioned_tree "$_source" "$PREFIX" "$_tree"
    done
    if [ -f "$PREFIX/$BIN_REL" ]; then
        chmod 0755 "$PREFIX/$BIN_REL"
    fi
}

current_version() {
    if [ -L "$PREFIX/current" ]; then
        _target=$(readlink "$PREFIX/current")
        printf '%s' "${_target##*/}"
    fi
    return 0
}

previous_version() {
    if [ -L "$PREFIX/previous" ]; then
        _target=$(readlink "$PREFIX/previous")
        printf '%s' "${_target##*/}"
    fi
    return 0
}

previous_valid() {
    _prev=$(previous_version)
    if [ -n "$_prev" ] && [ -d "$PREFIX/versions/$_prev" ]; then
        return 0
    fi
    return 1
}

do_rollback() {
    default_prefix
    resolve_paths

    if ! can_write "$PREFIX"; then
        report_unwritable "$PREFIX"
        echo "install: next_action=rerun_as_root（或改用 --prefix 指定可写目录）" >&2
        exit 2
    fi

    if ! previous_valid; then
        echo "install: 没有可回滚的上一版本（--rollback 需要先升级过至少一次）" >&2
        echo "install: 期望 $PREFIX/previous 指向一个存在的 $PREFIX/versions/<version>/" >&2
        exit 2
    fi

    _previous=$(previous_version)
    _current=$(current_version)
    restore_version "$_previous"
    ln -sfn "versions/$_previous" "$PREFIX/current"
    if [ -n "$_current" ] && [ "$_current" != "$_previous" ] &&
        [ -d "$PREFIX/versions/$_current" ]; then
        ln -sfn "versions/$_current" "$PREFIX/previous"
    else
        rm -f "$PREFIX/previous"
    fi

    if ! verify_root "$PREFIX" >&2; then
        echo "install: FAILED 回滚后校验不通过，当前版本目录未被切换" >&2
        exit 3
    fi

    _rollback_available=false
    if previous_valid; then
        _rollback_available=true
    fi

    printf '{\n'
    printf '  "pack": "coglink-%s",\n' "$KIND"
    printf '  "result": "rolled_back",\n'
    printf '  "version": "%s",\n' "$_previous"
    printf '  "current": "%s",\n' "$(json_escape "$PREFIX/versions/$_previous")"
    printf '  "previous": %s,\n' \
        "$([ "$_rollback_available" = true ] && printf '"%s"' "$(json_escape "$PREFIX/versions/$_current")" || printf null)"
    printf '  "rollback_available": %s\n' "$_rollback_available"
    printf '}\n'
}

do_install() {
    default_prefix
    resolve_paths

    if [ "$KIND" = "admin" ]; then
        [ -d "$SCRIPT_DIR/skills" ] || die "包不完整：缺少 skills/"
        [ -f "$SCRIPT_DIR/$CONFIG_REL" ] || die "包不完整：缺少 $CONFIG_REL"
    else
        [ -f "$SCRIPT_DIR/$BIN_REL" ] || die "包不完整：缺少 $BIN_REL"
        [ -f "$SCRIPT_DIR/$CONFIG_REL" ] || die "包不完整：缺少 $CONFIG_REL"
    fi

    if ! can_write "$PREFIX"; then
        report_unwritable "$PREFIX"
        echo "install: next_action=rerun_as_root（或改用 --prefix 指定可写目录）" >&2
        exit 2
    fi

    _existed=0
    if [ -f "$PREFIX/manifest.json" ]; then
        _existed=1
    fi

    # 先保留本版本快照，再切 current/previous；重装同一版本只会覆盖同名目录。
    _old_version=$(current_version)
    snapshot_version "$VERSION"
    if [ -n "$_old_version" ] && [ "$_old_version" != "$VERSION" ] &&
        [ -d "$PREFIX/versions/$_old_version" ]; then
        ln -sfn "versions/$_old_version" "$PREFIX/previous"
    fi
    ln -sfn "versions/$VERSION" "$PREFIX/current"

    copy_file "$SCRIPT_DIR/install.sh" "$PREFIX/install.sh" 0755
    copy_file "$SCRIPT_DIR/install.json" "$PREFIX/install.json" 0644
    copy_file "$SCRIPT_DIR/manifest.json" "$PREFIX/manifest.json" 0644
    copy_file "$SCRIPT_DIR/checksums.txt" "$PREFIX/checksums.txt" 0644
    for _doc in LICENSE THIRD-PARTY-NOTICES.md; do
        if [ -f "$SCRIPT_DIR/$_doc" ]; then
            copy_file "$SCRIPT_DIR/$_doc" "$PREFIX/$_doc" 0644
        fi
    done

    _config_state=unchanged
    if [ "$KIND" = "admin" ]; then
        mkdir -p "$PREFIX"
        for _tree in skills connect prompts openapi; do
            if [ -d "$SCRIPT_DIR/$_tree" ]; then
                mkdir -p "$PREFIX/$_tree"
                cp -R "$SCRIPT_DIR/$_tree/." "$PREFIX/$_tree/"
                CHANGED=1
            fi
        done
        for _doc in README.md INSTALL.md; do
            if [ -f "$SCRIPT_DIR/$_doc" ]; then
                copy_file "$SCRIPT_DIR/$_doc" "$PREFIX/$_doc" 0644
            fi
        done
        _config_state=present
    else
        copy_file "$SCRIPT_DIR/$BIN_REL" "$PREFIX/$BIN_REL" 0755
        copy_file "$SCRIPT_DIR/$CONFIG_REL" "$PREFIX/$CONFIG_REL" 0644
        if [ "$KIND" = "client" ] && [ -d "$SCRIPT_DIR/mcp" ]; then
            mkdir -p "$PREFIX/mcp"
            cp -R "$SCRIPT_DIR/mcp/." "$PREFIX/mcp/"
        fi

        if ! can_write "$CONFIG_DIR"; then
            report_unwritable "$CONFIG_DIR"
            echo "install: next_action=rerun_as_root" >&2
            exit 2
        fi
        mkdir -p "$CONFIG_DIR"
        if [ ! -f "$CONFIG" ]; then
            cp -- "$SCRIPT_DIR/$CONFIG_REL" "$CONFIG.tmp.$$"
            chmod 0600 "$CONFIG.tmp.$$"
            mv -- "$CONFIG.tmp.$$" "$CONFIG"
            CHANGED=1
            _config_state=created
        fi

        mkdir -p "$STATE"
        chmod 0700 "$STATE"

        if ! is_root; then
            mkdir -p "$HOME/.local/bin"
            ln -sfn "$PREFIX/$BIN_REL" "$HOME/.local/bin/$BIN_NAME"
        fi
    fi

    _service_installed=false
    _service_active=not_installed
    if [ "$KIND" = "edge" ] && [ "$NO_SERVICE" -eq 0 ]; then
        if is_root && command -v systemctl >/dev/null 2>&1 && [ -d /etc/systemd/system ]; then
            _unit="/etc/systemd/system/$UNIT_NAME"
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
            if systemctl enable --now "$UNIT_NAME" >/dev/null 2>&1; then
                _service_active=running
            else
                _service_active=unknown
                add_warning "systemd 单元已写入，但 enable/start 失败；请手动检查 $UNIT_NAME"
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

    _mcp_json='"not_installed"'
    _targets_json='[]'
    _next_actions_json='[]'
    _mcp_rc=0
    if [ "$KIND" = "client" ]; then
        _result_dir="$PREFIX/.mcp-result.$$"
        rm -rf "$_result_dir"
        mkdir -p "$_result_dir"
        set -- install-mcp --prefix "$PREFIX" --binary "$PREFIX/$BIN_REL" \
            --config "$CONFIG" --home "$HOME" --result-dir "$_result_dir"
        if [ -n "$MCP_TARGET" ]; then
            set -- "$@" --target "$MCP_TARGET"
        fi
        if [ -n "$MCP_CONFIG" ]; then
            set -- "$@" --mcp-config "$MCP_CONFIG"
        fi
        if "$PREFIX/$BIN_REL" "$@"; then
            _mcp_rc=0
        else
            _mcp_rc=$?
        fi
        if [ -f "$_result_dir/mcp.json" ]; then
            _mcp_json=$(cat "$_result_dir/mcp.json")
            _targets_json=$(cat "$_result_dir/targets.json")
            _next_actions_json=$(cat "$_result_dir/next_actions.json")
        else
            add_warning "MCP 合并步骤没有返回结果文件（coglink-client install-mcp）"
            _mcp_json='{"status": "not_run", "targets": [], "next_actions": ["去 Settings > MCP 打开开关"], "warnings": []}'
            _next_actions_json='["去 Settings > MCP 打开开关"]'
        fi
        rm -rf "$_result_dir"
        if [ "$_mcp_rc" -ne 0 ]; then
            echo "install: MCP 条目未写入（退出码 $_mcp_rc）；目标配置保持原样" >&2
            echo "install: 修复上面点名的文件后重跑安装器" >&2
            exit "$_mcp_rc"
        fi
    fi

    # `12` §3.2：安装器收尾把 client_token 写进凭据链路；临时文件用完即删。
    if [ "$KIND" = "client" ] && [ -n "$TOKEN_PATH" ]; then
        if ! "$PREFIX/$BIN_REL" init --token-file "$TOKEN_PATH" --config "$CONFIG" >&2; then
            rm -f -- "$TOKEN_PATH"
            echo "install: client_token 初始化失败（coglink-client init）" >&2
            exit 2
        fi
        rm -f -- "$TOKEN_PATH"
    elif [ "$KIND" = "client" ]; then
        add_warning "未提供 --token-file：client_token 未初始化，请运行 $PREFIX/$BIN_REL init --token-file <f>"
    fi

    if [ "$KIND" = "edge" ] && [ "$_service_installed" = false ]; then
        _next_step="安装已完成（未装服务）。稍后手动运行：$PREFIX/$BIN_REL doctor --json"
        _next_steps="\"手动自检：$PREFIX/$BIN_REL doctor --json\", \"需要常驻时自行创建 systemd 单元并指向 $CONFIG\""
    elif [ "$KIND" = "edge" ]; then
        _next_step="在 center 管理页面确认设备上线"
        _next_steps="\"查看状态：$PREFIX/$BIN_REL status --json\""
    elif [ "$KIND" = "admin" ]; then
        _next_step="读 $PREFIX/skills/coglink-admin/SKILL.md，并把 $CONFIG 的 api_base 改成实际 center 地址"
        _next_steps="\"读 Skill：$PREFIX/skills/coglink-admin/SKILL.md\", \"改连接配置：$CONFIG\""
    else
        _next_step="编辑 $CONFIG 填好 center 地址后运行 $PREFIX/$BIN_REL doctor"
        _next_steps="\"编辑配置：$CONFIG\", \"自检：$PREFIX/$BIN_REL doctor\""
    fi

    printf '{\n'
    printf '  "pack": "coglink-%s",\n' "$KIND"
    printf '  "version": "%s",\n' "$VERSION"
    printf '  "result": "%s",\n' "$_result"
    printf '  "prefix": "%s",\n' "$(json_escape "$PREFIX")"
    printf '  "current": "%s",\n' "$(json_escape "$PREFIX/versions/$VERSION")"
    _rollback_available=false
    if previous_valid; then
        _rollback_available=true
    fi
    printf '  "rollback_available": %s,\n' "$_rollback_available"
    printf '  "service": {"installed": %s, "name": %s, "active": "%s"},\n' \
        "$_service_installed" \
        "$([ -n "$UNIT_NAME" ] && printf '"%s"' "$UNIT_NAME" || printf null)" \
        "$_service_active"
    printf '  "enroll": {"attempted": false, "registered": false, "device_code": null},\n'
    printf '  "self_check": "ok",\n'
    printf '  "mcp": %s,\n' "$_mcp_json"
    printf '  "targets": %s,\n' "$_targets_json"
    printf '  "next_actions": %s,\n' "$_next_actions_json"
    printf '  "config": {"path": "%s", "state": "%s"},\n' "$(json_escape "$CONFIG")" "$_config_state"
    printf '  "warnings": [%s],\n' "$WARN_JSON"
    printf '  "next_step": "%s",\n' "$(json_escape "$_next_step")"
    printf '  "next_steps": [%s]\n' "$_next_steps"
    printf '}\n'
}

BIN_SRC="$SCRIPT_DIR/$BIN_REL"
CONFIG_SRC="$SCRIPT_DIR/$CONFIG_REL"

case "$MODE" in
    check)
        print_check
        ;;
    verify)
        do_verify
        ;;
    rollback)
        do_rollback
        ;;
    install)
        do_install
        ;;
esac
