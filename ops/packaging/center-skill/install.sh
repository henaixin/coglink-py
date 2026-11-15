#!/usr/bin/env bash
# 把本 Skill 装进指定 Agent 的 skills 目录（默认 ~/.claude/skills）。
# 用法：./install.sh [目标目录]
set -eu
TARGET="${1:-$HOME/.claude/skills}"
SRC="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$TARGET"
rm -rf "$TARGET/coglink-center-admin"
cp -r "$SRC" "$TARGET/coglink-center-admin"
chmod +x "$TARGET/coglink-center-admin/scripts/admin.sh"
echo "已安装到：$TARGET/coglink-center-admin"
echo "下一步：cd $TARGET/coglink-center-admin && bash scripts/admin.sh ping"
