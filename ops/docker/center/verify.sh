#!/usr/bin/env bash
# 补丁自检脚本：在解压后的补丁目录内执行 `bash verify.sh`
# 可选参数：完整安装日志与单行测试令牌文件，用于检查实际安装输出。
set -uo pipefail
if [ "$#" -ne 0 ] && [ "$#" -ne 2 ]; then
  printf '用法：%s [安装日志 测试令牌文件]\n' "$0" >&2
  exit 2
fi
install_log="${1:-}"
test_token_file="${2:-}"
if [ "$#" -eq 2 ]; then
  install_log="$(realpath -- "$install_log")" || exit 2
  test_token_file="$(realpath -- "$test_token_file")" || exit 2
fi
cd "$(dirname "$0")"
fail=0
ok()   { printf '  [OK]   %s\n' "$1"; }
bad()  { printf '  [FAIL] %s\n' "$1"; fail=$((fail+1)); }
chk()  { if eval "$2" >/dev/null 2>&1; then ok "$1"; else bad "$1"; fi; }
nochk(){ if eval "$2" >/dev/null 2>&1; then bad "$1"; else ok "$1"; fi; }

echo "== 文件存在性 =="
chk "install.sh 存在且非空"           '[ -s install.sh ]'
chk "center.yaml.example 存在且非空"  '[ -s center.yaml.example ]'
chk "gen-secrets.sh 存在且非空"        '[ -s gen-secrets.sh ]'
chk "gen-center-info.sh 存在且非空"    '[ -s gen-center-info.sh ]'
chk "install.sh 可执行"               '[ -x install.sh ]'
chk "gen-secrets.sh 可执行"            '[ -x gen-secrets.sh ]'
chk "gen-center-info.sh 可执行"        '[ -x gen-center-info.sh ]'

echo "== 脚本语法 =="
chk "bash -n install.sh"          "bash -n install.sh"
chk "bash -n gen-secrets.sh"      "bash -n gen-secrets.sh"
chk "bash -n gen-center-info.sh"  "bash -n gen-center-info.sh"

echo "== install.sh 关键逻辑 =="
chk "含 compose 探测（docker compose / docker-compose）" "grep -q 'docker compose' install.sh && grep -q 'docker-compose' install.sh"
chk "含路径规范化（/var/lib/coglink → /data）"          "grep -q 'var/lib/coglink' install.sh"
chk "检查未替换的凭据"                                "grep -q -- '--check' install.sh"
nochk "安装器不签发或注入凭据"                         "grep -qE 'create-admin|gen-secrets.sh|ADMIN_TOKEN_FILE' install.sh"
chk "含端口解析 compose_host_port"                      "grep -q 'compose_host_port' install.sh"
chk "含 chmod 600"                                     "grep -q 'chmod 600' install.sh"
chk "超时会 exit 1（非假成功）"                        "grep -qE 'exit 1' install.sh"
chk "拒绝 compose v1"                                  "grep -q 'version v1' install.sh"
chk "compose 以数组+函数封装（不受 alias 影响）"      "grep -q 'COMPOSE=(' install.sh && grep -q 'dc()' install.sh"
chk "center-info 走 gen-center-info.sh"               "grep -q 'gen-center-info.sh' install.sh"
chk "升级时 --verify 保留已有 center-info"            "grep -q -- '--verify' install.sh"
chk "先校验 SHA256SUMS 再 docker load"                "awk '/sha256sum -c SHA256SUMS/{s=NR} /docker load/{l=NR} END{exit !(s && l && s<l)}' install.sh"
chk "manifest 校验在 docker load 前"                  "awk '/manifest.json schema/{m=NR} /docker load/{l=NR} END{exit !(m && l && m<l)}' install.sh"
chk "非 https 跳过 center-info（不阻塞基础安装）"      "grep -q '跳过 center-info.yaml 生成' install.sh"
chk "非 https 且已有 center-info 时显式失败"          "grep -q '不是 https' install.sh"
nochk "install.sh 不打印 client_token"                "grep -qE 'client_token[[:space:]]*:' install.sh"
nochk "install.sh 不打印 edge_token"                  "grep -qE 'edge_token[[:space:]]*:' install.sh"
nochk "install.sh 不打印 edge_enroll_token 字段"      "grep -qE 'edge_enroll_token[[:space:]]*:' install.sh"
if [ "$#" -eq 2 ]; then
  if [ ! -s "$install_log" ] || [ ! -r "$test_token_file" ] \
     || [ "$(awk 'END { print NR }' "$test_token_file")" != 1 ] \
     || ! grep -qxE 'edge_enroll-[0-9a-f]{32}' "$test_token_file"; then
    bad "需提供完整的非空安装日志与单行测试令牌文件"
  else
    grep -Fq -f "$test_token_file" -- "$install_log"
    if [ "$?" -eq 1 ]; then
      ok "完整安装日志不含配置的 edge 登记令牌"
    else
      bad "完整安装日志包含登记令牌或无法读取"
    fi
  fi
fi
chk "uninstall 兼容 docker compose / docker-compose" "grep -q 'docker compose' uninstall.sh && grep -q 'docker-compose' uninstall.sh"

echo "== center.yaml.example 路径 =="
nochk "无 /var/lib/coglink 裸机路径"  "grep -q '/var/lib/coglink' center.yaml.example"
nochk "无 /etc/coglink 裸机路径"      "grep -q '/etc/coglink' center.yaml.example"
nochk "无 /var/log/coglink 裸机路径"  "grep -q '/var/log/coglink' center.yaml.example"
chk   "secret_key_file 指向 /data/secret_key" "grep -q 'secret_key_file:.*\"/data/secret_key\"' center.yaml.example"
chk   "logging.dir 指向 /data/logs"           "grep -q 'dir:.*\"/data/logs\"' center.yaml.example"
chk   "tokens.edge_enroll 是全零占位符"      "grep -qE 'edge_enroll:.*edge_enroll-0{32}' center.yaml.example"
chk   "tokens.admin 是全零占位符"            "grep -qE 'admin:.*admin-0{32}' center.yaml.example"
chk   "模板设置默认账号和密码"               "grep -q 'username:.*admin' center.yaml.example && grep -q 'password:.*coglink' center.yaml.example"
nochk "模板不预设 client token"               "grep -qE '^[[:space:]]+client:' center.yaml.example"

echo "== center-info 生成 =="
check_center_info() (
  set -e
  tmp="$(mktemp -d)"
  trap 'rm -rf "$tmp"' EXIT
  cat > "$tmp/center.yaml" <<'EOF'
server:
  public_url: https://center.example
tokens:
  client_id: verify-client
EOF
  printf '%s\n' '-----BEGIN CERTIFICATE-----' fixture '-----END CERTIFICATE-----' > "$tmp/ca.crt"
  args=(--center-yaml "$tmp/center.yaml" --ca-file "$tmp/ca.crt" --version 1.0.0 --out "$tmp/data/center-info.yaml")
  bash gen-center-info.sh "${args[@]}" || exit 1
  grep -A1 '^tokens:$' "$tmp/data/center-info.yaml" | grep -Fxq '  client_id: "verify-client"' || exit 1
  if grep -qE '^[[:space:]]+(edge_enroll|edge_enroll_token|client_token|admin_token)[[:space:]]*:' "$tmp/data/center-info.yaml"; then
    exit 1
  fi
  bash gen-center-info.sh "${args[@]}" --verify
)
chk "只凭站点身份、HTTPS 地址与 CA 生成并校验 center-info" check_center_info

echo "== 校验和 =="
if command -v sha256sum >/dev/null 2>&1; then
  sha256sum install.sh center.yaml.example gen-secrets.sh gen-center-info.sh | sed 's/^/  /'
fi

echo
if [ "$fail" -eq 0 ]; then echo "全部检查通过"; else echo "存在 $fail 项失败，请检查"; fi
exit $((fail > 0))
