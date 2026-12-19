#!/usr/bin/env bash
# 轮次出口检查（runbook-v4 §5 的八条，机械化）
#
# 用法:
#   bash docs/workflow/gate.sh 1 specs/R1-P0P1.md
#   bash docs/workflow/gate.sh 2 specs/R2-P2.md
#   bash docs/workflow/gate.sh 10 specs/R10-P10.md fd86e29   # 第 3 参数=本轮基线
#
# 退出码: 0 = 八条全过；1 = 有未通过项。

set -uo pipefail

n="${1:-}"
spec="${2:-}"
# 基线：默认沿用历史值 f7862a7；若本轮的规格演进过 docs/refactor/（如前置的规格变更），
# 用第 3 个参数或 GATE_BASE 指定本轮真正的基线，否则「主规格未被改动」永远为红。
base="${3:-${GATE_BASE:-f7862a7}}"

if [[ -z "$n" || -z "$spec" ]]; then
  echo "用法: bash docs/workflow/gate.sh <轮次号> <spec 路径>" >&2
  exit 2
fi

root="$(git rev-parse --show-toplevel 2>/dev/null)" || {
  echo "不在 git 仓库里" >&2
  exit 2
}
cd "$root" || exit 2

active_dir=specs
archive_dir=archive/specs-r1-r6

fail=0
ok()   { printf '  \033[32m✓\033[0m %s\n' "$1"; }
bad()  { printf '  \033[31m✗\033[0m %s\n' "$1"; fail=$((fail + 1)); }
warn() { printf '  \033[33m!\033[0m %s\n' "$1"; }

latest() { # latest <glob...> -> 按修改时间取最后一个
  local best="" f
  for f in "$@"; do
    [[ -e "$f" ]] || continue
    if [[ -z "$best" || "$f" -nt "$best" ]]; then best="$f"; fi
  done
  printf '%s' "$best"
}

latest_impl() {
  local dir="$1" f
  local -a reviews=()
  for f in "$dir"/.review-impl-R"$n"-*.md; do
    [[ "$f" == *-tests.md ]] && continue
    [[ -f "$f" ]] && reviews+=("$f")
  done
  latest "${reviews[@]}"
}

echo "== R$n 出口检查 (spec: $spec)"

# 1 签字 + 状态行
if [[ ! -f "$spec" ]]; then
  bad "spec 不存在: $spec"
else
  if grep -qE '^SIGNED:' "$spec"; then
    ok "§2 已签字: $(grep -E '^SIGNED:' "$spec" | tail -1)"
  else
    bad "§2 没有 SIGNED 行（未冻结）"
  fi
  if grep -qE '待签' "$spec"; then
    warn "文件里仍有「待签」字样，签字后应改成「已签」"
  fi
fi

# 2 主规格未被改动
if [[ -z "$(git diff --name-only "$base" -- docs/refactor/ 2>/dev/null)" ]]; then
  ok "docs/refactor/ 自 $base 起未被改动"
else
  bad "docs/refactor/ 被改过：$(git diff --name-only "$base" -- docs/refactor/ | tr '\n' ' ')"
fi

# 3 规格评审
rev="$(latest "$active_dir"/.review-R"$n".md "$active_dir"/R"$n".review*.md)"
if [[ -z "$rev" ]]; then
  rev="$(latest "$archive_dir"/.review-R"$n".md "$archive_dir"/R"$n".review*.md)"
fi
if [[ -z "$rev" ]]; then
  bad "没有规格评审问题单（$active_dir 或 $archive_dir 中的 R$n 评审）"
elif grep -qE '结论(：|:)?[[:space:]]*(可开工|通过)' "$rev"; then
  ok "规格评审可开工: $rev"
elif grep -qE '^SIGNED:' "$spec" 2>/dev/null; then
  # 评审退回但人已签字：签字是终裁，降级为告警
  warn "规格评审结论是退回，但 §2 已由人签字覆盖: $rev"
else
  bad "规格评审未通过: $rev → $(grep -E '结论(：|:)' "$rev" | tail -1)"
fi

# 4 代码审核（最后一轮必须修 0）
impl_last="$(latest_impl "$active_dir")"
if [[ -z "$impl_last" ]]; then
  impl_last="$(latest_impl "$archive_dir")"
fi
if [[ -z "$impl_last" ]]; then
  bad "没有代码审核问题单（$active_dir 或 $archive_dir 中的 R$n 审核）"
else
  # 取文件里所有「必须修 N」的最大值；用 grep -q 会对正文里任何一句「必须修…0」误判
  mfix=$(grep -oE '必须修[[:space:]]*[0-9]+' "$impl_last" | grep -oE '[0-9]+' | sort -n | tail -1)
  if [[ "${mfix:-1}" -eq 0 ]]; then
    ok "代码审核必须修 0: $impl_last"
  else
    bad "代码审核仍有必须修 ${mfix:-?} 条: $impl_last"
  fi
fi

# 5 空测试抽查
t="$active_dir/.review-impl-R$n-tests.md"
if [[ ! -f "$t" ]]; then
  t="$archive_dir/.review-impl-R$n-tests.md"
fi
if [[ ! -f "$t" ]]; then
  bad "没有空测试抽查（$active_dir 或 $archive_dir 中的 R$n 抽查）"
elif grep -qE '空测试[^0-9]*[1-9]|改坏仍绿|未定位' "$t"; then
  bad "空测试抽查有问题: $t"
else
  ok "空测试抽查通过: $t"
fi

# 6 验收报告
report=".test-report-R$n"
tr_="$(latest "$active_dir/$report.md" "$active_dir/${report}b.md" "$active_dir/${report}c.md")"
if [[ -z "$tr_" ]]; then
  tr_="$(latest "$archive_dir/$report.md" "$archive_dir/${report}b.md" "$archive_dir/${report}c.md")"
fi
if [[ -z "$tr_" ]]; then
  bad "没有验收报告（$active_dir 或 $archive_dir 中的 R$n 报告）"
else
  # 兼容两种写法：「失败 0 / 未验证 0」与表格「| 失败 | 0 |」
  if grep -qE '失败[[:space:]|]*0([^0-9]|$)' "$tr_"; then
    ok "验收失败 0: $tr_"
  else
    bad "验收仍有失败: $tr_ → $(grep -E '失败' "$tr_" | head -1)"
  fi
  grep -qE '结论(：|:)?[[:space:]]*可交付' "$tr_" \
    && ok "验收结论可交付" \
    || bad "验收结论不是「可交付」: $tr_"
fi

# 7 三份交付文档
d=0
for f in docs/delivery/R"$n"-*.md; do [[ -e "$f" ]] && d=$((d + 1)); done
if (( d >= 3 )); then
  ok "交付文档 $d 份"
else
  bad "交付文档只有 $d / 3 份（docs/delivery/R$n-*.md）"
fi

# 8 IMPLEMENTATION-NOTES
if [[ -s IMPLEMENTATION-NOTES.md ]]; then
  ok "IMPLEMENTATION-NOTES.md 存在"
else
  bad "IMPLEMENTATION-NOTES.md 缺失或为空"
fi

echo
if (( fail == 0 )); then
  echo "== 八条全过，可以开 R$((n + 1)) 的 P1"
  exit 0
fi
echo "== $fail 条未过。少一条就开下一轮 = 流程从这里开始腐化。"
exit 1
