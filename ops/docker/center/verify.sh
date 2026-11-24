#!/usr/bin/env bash
# 补丁自检脚本：在解压后的补丁目录内执行 `bash verify.sh`
set -uo pipefail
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
chk "install.sh 可执行"               '[ -x install.sh ]'
chk "gen-secrets.sh 可执行"            '[ -x gen-secrets.sh ]'

echo "== 脚本语法 =="
chk "bash -n install.sh"      "bash -n install.sh"
chk "bash -n gen-secrets.sh"  "bash -n gen-secrets.sh"

echo "== install.sh 关键逻辑 =="
chk "含 compose 探测（docker compose / docker-compose）" "grep -q 'docker compose' install.sh && grep -q 'docker-compose' install.sh"
chk "含路径规范化（/var/lib/coglink → /data）"          "grep -q 'var/lib/coglink' install.sh"
chk "凭据生成走 gen-secrets.sh（不在 install.sh 里手拼）" "grep -q 'gen-secrets.sh' install.sh"
chk "容器在跑则跳过生成"                                 "grep -q 'container_running' install.sh"
chk "轮换需显式 ROTATE_CREDENTIALS"                      "grep -q 'ROTATE_CREDENTIALS' install.sh"
chk "含端口解析 compose_host_port"                      "grep -q 'compose_host_port' install.sh"
chk "含 chmod 600"                                     "grep -q 'chmod 600' install.sh"
chk "超时会 exit 1（非假成功）"                        "grep -qE 'exit 1' install.sh"
chk "拒绝 compose v1"                                  "grep -q 'version v1' install.sh"
chk "compose 以数组+函数封装（不受 alias 影响）"      "grep -q 'COMPOSE=(' install.sh && grep -q 'dc()' install.sh"
chk "uninstall 兼容 docker compose / docker-compose" "grep -q 'docker compose' uninstall.sh && grep -q 'docker-compose' uninstall.sh"

echo "== center.yaml.example 路径 =="
nochk "无 /var/lib/coglink 裸机路径"  "grep -q '/var/lib/coglink' center.yaml.example"
nochk "无 /etc/coglink 裸机路径"      "grep -q '/etc/coglink' center.yaml.example"
nochk "无 /var/log/coglink 裸机路径"  "grep -q '/var/log/coglink' center.yaml.example"
chk   "secret_key_file 指向 /data/secret_key" "grep -q 'secret_key_file:.*\"/data/secret_key\"' center.yaml.example"
chk   "logging.dir 指向 /data/logs"           "grep -q 'dir:.*\"/data/logs\"' center.yaml.example"
chk   "tokens 段有 edge_enroll"               "grep -q 'edge_enroll:' center.yaml.example"
chk   "tokens.client 有注释占位说明"          "grep -q '# client:' center.yaml.example"
chk   "tokens.client_id 有注释说明"           "grep -q '# client_id:' center.yaml.example"
nochk "无空串 client: \"\"（会被校验拒绝）"    "grep -qE '^\\s*client:\\s*\"\"' center.yaml.example"

echo "== 校验和 =="
if command -v sha256sum >/dev/null 2>&1; then
  sha256sum install.sh center.yaml.example | sed 's/^/  /'
fi

echo
if [ "$fail" -eq 0 ]; then echo "全部检查通过"; else echo "存在 $fail 项失败，请检查"; fi
exit $((fail > 0))
