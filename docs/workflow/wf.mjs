#!/usr/bin/env node
/**
 * wf — CogLink 六轮流程的编排器（runbook-v4 的机械部分）
 *
 * 它不做判断，只做四件事：
 *   1. 算出现在该走哪一步（不用你翻文档）
 *   2. 从 runbook-v4.md 里抽提示词，自动填好 <n>/<SPEC>/<起点>/本轮专项
 *   3. 跑 gate.sh 的八条出口检查
 *   4. 把判断席位吐出来的 ===FILE: ...=== 块落盘
 *
 * 用法：
 *   node docs/workflow/wf.mjs status              # 现在在哪 + 八条过没过
 *   node docs/workflow/wf.mjs prompt P6           # 打印可直接粘贴的提示词
 *   node docs/workflow/wf.mjs gate                # 只跑出口检查
 *   node docs/workflow/wf.mjs save < out.txt      # 存 ===FILE=== 块（可多个）
 *   node docs/workflow/wf.mjs seat pi P7          # 有 CLI 时直接调外部席位
 *   node docs/workflow/wf.mjs list                # 列出全部提示词编号
 *
 * 无第三方依赖。Node >= 18。
 */
import { readFileSync, writeFileSync, existsSync, readdirSync, mkdirSync, statSync } from "node:fs";
import { execFileSync, spawnSync } from "node:child_process";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(HERE, "../..");
const RUNBOOK = join(HERE, "runbook-v4.md");
const CONFIG = join(HERE, "wf.config.json");
const BASE_SPEC = "f7862a7";

const c = {
  dim: (s) => `\x1b[2m${s}\x1b[0m`,
  b: (s) => `\x1b[1m${s}\x1b[0m`,
  ok: (s) => `\x1b[32m✓\x1b[0m ${s}`,
  no: (s) => `\x1b[31m✗\x1b[0m ${s}`,
  warn: (s) => `\x1b[33m!\x1b[0m ${s}`,
};

const die = (msg) => {
  console.error(msg);
  process.exit(1);
};
const sh = (cmd, args, opts = {}) =>
  execFileSync(cmd, args, { cwd: ROOT, encoding: "utf8", stdio: ["ignore", "pipe", "pipe"], ...opts });
const trySh = (cmd, args, opts = {}) => {
  try {
    return sh(cmd, args, opts);
  } catch {
    return "";
  }
};

/* ---------------- runbook 解析 ---------------- */

function parseRunbook() {
  const text = readFileSync(RUNBOOK, "utf8");
  const lines = text.split("\n");

  // 提示词块：### P<id> · 标题 ... 紧跟的 ``` 块（P9 有三块）
  const blocks = new Map(); // id -> { title, blocks: string[] }
  for (let i = 0; i < lines.length; i++) {
    const m = /^### (P\d+(?:\.5)?) · (.+)$/.exec(lines[i]);
    if (!m) continue;
    const id = m[1];
    const entry = { title: m[2].trim(), blocks: [] };
    let j = i + 1;
    while (j < lines.length && !/^### /.test(lines[j])) {
      if (/^```/.test(lines[j])) {
        const lang = lines[j].slice(3).trim();
        const body = [];
        j++;
        while (j < lines.length && !/^```/.test(lines[j])) body.push(lines[j++]);
        entry.blocks.push({ lang, body: body.join("\n") });
      }
      j++;
    }
    blocks.set(id, entry);
    i = j - 1;
  }

  // 轮次表：## 2 下的 2.1 / 2.2 两张表
  const tables = { scope: {}, special: {} };
  for (const line of lines) {
    const cells = line.trim().replace(/^\||\|$/g, "").split("|").map((s) => s.trim());
    if (cells.length < 3 || !/^R\d+$/.test(cells[0])) continue;
    if (cells.length === 4) tables.scope[cells[0]] = { packages: cells[1], cases: cells[2], boundary: cells[3] };
    else if (cells.length === 3) tables.special[cells[0]] = { p6: cells[1], p7: cells[2] };
  }
  return { blocks, tables };
}

/* ---------------- 轮次定位 ---------------- */

function listSpecs() {
  const dir = join(ROOT, "specs");
  if (!existsSync(dir)) return [];
  return readdirSync(dir)
    .map((f) => {
      const m = /^R(\d+)-.+\.md$/.exec(f);
      return m && !/\.(review|test|impl)/.test(f) ? { n: Number(m[1]), path: `specs/${f}` } : null;
    })
    .filter(Boolean)
    .sort((a, b) => a.n - b.n);
}

function pickRound(argN) {
  const specs = listSpecs();
  if (argN) {
    const hit = specs.find((s) => s.n === Number(argN));
    if (!hit) die(`没有找到 R${argN} 的规格文件（specs/R${argN}-*.md）`);
    return hit;
  }
  if (!specs.length) die("specs/ 下没有任何轮次规格，先从 P1 开始");
  return specs[specs.length - 1];
}

function baseHash(spec) {
  // 起点 = 规格最后一次变动的那笔提交；若它同时动了代码（规格和实现一起提交），取它的父提交
  const h = trySh("git", ["log", "-1", "--format=%h", "--", spec]).trim();
  if (!h) return BASE_SPEC;
  const touched = trySh("git", ["show", "--name-only", "--format=", h]);
  const code = /^(src\/|tests\/|pyproject\.toml|uv\.lock|migrations\/)/m.test(touched);
  if (!code) return h;
  const parent = trySh("git", ["rev-parse", "--short", `${h}^`]).trim();
  return parent || h;
}

/* ---------------- 状态推导 ---------------- */

function readIf(p) {
  const abs = join(ROOT, p);
  return existsSync(abs) ? readFileSync(abs, "utf8") : null;
}

function newest(paths) {
  if (!paths.length) return null;
  const scored = paths.map((p) => {
    let t = 0;
    try { t = statSync(join(ROOT, p)).mtimeMs; } catch {}
    return { p, t };
  });
  scored.sort((a, b) => a.t - b.t);
  return scored[scored.length - 1].p;
}

function derive({ n, path }) {
  const spec = readIf(path) ?? "";
  const dir = join(ROOT, "specs");
  const files = existsSync(dir) ? readdirSync(dir) : [];
  const review = newest(
    files
      .filter((f) => new RegExp(`^(\\.review-R${n}\\.md|R${n}\\.review(\\.[0-9]+)?\\.md)$`).test(f))
      .map((f) => `specs/${f}`),
  );
  const reviews = review ? [review] : [];
  const impls = files
    .filter((f) => new RegExp(`^\\.review-impl-R${n}-[0-9]+\\.md$`).test(f))
    .map((f) => `specs/${f}`);
  const implLast = newest(impls);
  const tests = existsSync(join(ROOT, `specs/.review-impl-R${n}-tests.md`)) ? `specs/.review-impl-R${n}-tests.md` : null;
  const reports = files
    .filter((f) => new RegExp(`^\\.test-report-R${n}[bc]?\\.md$`).test(f))
    .map((f) => `specs/${f}`);
  const reportLast = newest(reports);
  const delivery = existsSync(join(ROOT, "docs/delivery"))
    ? readdirSync(join(ROOT, "docs/delivery")).filter((f) => new RegExp(`^R${n}-.*\\.md$`).test(f))
    : [];

  return { spec, review, reviews, impls, implLast, tests, reportLast, reports, delivery };
}

/** 审核单里「必须修 N 条」的最大 N；正文提到「必须修」但没数字时按 1 计（保守） */
function mustFix(text) {
  const nums = [...text.matchAll(/必须修[^0-9]{0,6}([0-9]+)/g)].map((m) => Number(m[1]));
  return nums.length ? Math.max(...nums) : text.includes("必须修") ? 1 : 0;
}

function phase({ n, path }, st) {
  const signed = /^SIGNED:/m.test(st.spec);
  if (!st.spec) return { id: "P1", why: "还没有本轮规格" };
  const reviewPass = st.review ? /结论(：|:)?\s*(可开工|通过)/.test(readIf(st.review) ?? "") : false;
  const implOk = st.implLast ? mustFix(readIf(st.implLast) ?? "") === 0 && (readIf(st.implLast) ?? "").includes("必须修") : false;
  const testsOk = st.tests ? !/空测试[^0-9]*[1-9]|改坏仍绿|未定位/.test(readIf(st.tests) ?? "") : false;
  const rep = st.reportLast ? readIf(st.reportLast) ?? "" : "";
  const repOk = /失败\s*0([^0-9]|$)/.test(rep) && /结论(：|:)?\s*可交付/.test(rep);

  if (!signed) return { id: "P2", why: "规格未签字（P2 落定 §5 → P2.5 签字）" };
  if (!st.review) return { id: "P3", why: "还没有规格评审问题单" };
  if (!reviewPass) return { id: "P4", why: "上一份规格评审不是「可开工」" };
  if (!st.implLast) return { id: "P5", why: "还没有代码审核（实现没开始或没提交）" };
  if (!implOk) return { id: "P5", why: "上一轮代码审核还有「必须修」" };
  if (!st.tests) return { id: "P6", why: "还没做空测试抽查（P6 后半段）" };
  if (!testsOk) return { id: "P5", why: "空测试抽查没通过，回实现会话补真测试" };
  if (!st.reportLast) return { id: "P7", why: "还没有盲验收报告" };
  if (!repOk) return { id: "P8", why: "上一份验收不是「可交付」，复验或分流" };
  if (st.delivery.length < 3) return { id: "P9", why: `交付文档只有 ${st.delivery.length}/3` };
  return { id: "DONE", why: `R${n} 出口全过，可以开 R${n + 1} 的 P1` };
}

/* ---------------- 提示词渲染 ---------------- */

function renderPrompt(round, id) {
  const { blocks, tables } = parseRunbook();
  const key = id.toUpperCase().startsWith("P") ? id.toUpperCase() : `P${id.toUpperCase()}`;
  if (!blocks.has(key)) die(`runbook 里没有 ${key}。可用：${[...blocks.keys()].join(" ")}`);
  const scope = tables.scope[`R${round}`];
  const special = tables.special[`R${round}`];
  const spec = pickRound(round);
  const vars = {
    "<n>": String(round),
    "<SPEC>": spec.path,
    "<起点>": baseHash(spec.path),
    "<用例段>": scope?.cases ?? `（§2.1 表里没有 R${round} 的用例段，去 runbook 补）`,
    "<把 §2.2 表里本轮 P6 栏抄进来>": (special?.p6 ?? `（§2.2 表里没有 R${round}）`).replace(/<br>/g, "\n   "),
    "<把 §2.2 表里本轮 P7 栏抄进来>": (special?.p7 ?? `（§2.2 表里没有 R${round}）`).replace(/<br>/g, "\n   "),
  };
  const fill = (s) => {
    let out = s;
    for (const [k, v] of Object.entries(vars)) out = out.split(k).join(v);
    return out;
  };
  const e = blocks.get(key);
  const parts = e.blocks.map((b) => fill(b.body));
  return { title: e.title, parts, lang: e.blocks[0]?.lang ?? "" };
}

/* ---------------- 子命令 ---------------- */

function cmdList() {
  const { blocks } = parseRunbook();
  console.log(c.b("提示词编号") + c.dim("（runbook-v4.md 里的 ### 小节）"));
  for (const [id, e] of blocks) console.log(`  ${id.padEnd(5)} ${c.dim(e.title)}`);
}

function cmdStatus(roundArg) {
  const spec = pickRound(roundArg);
  const st = derive(spec);
  const ph = phase(spec, st);

  console.log(c.b(`R${spec.n}`) + `  ${spec.path}  ${c.dim(`起 ${baseHash(spec.path)}`)}`);
  const mark = (b) => (b ? c.ok("有") : c.no("无"));
  console.log(`  签字 ${mark(/^SIGNED:/m.test(st.spec))}  规格评审 ${mark(!!st.review)}  代码审核 ${mark(!!st.implLast)}  空测试 ${mark(!!st.tests)}  验收 ${mark(!!st.reportLast)}  交付 ${c.dim(`${st.delivery.length}/3`)}`);
  console.log();
  console.log(c.b(`下一步：${ph.id}`) + `  ${ph.why}`);
  if (ph.id !== "DONE") console.log(c.dim(`  粘这段：node docs/workflow/wf.mjs prompt ${ph.id}`));
  console.log();
  cmdGate(spec.n, spec.path, true);
}

function cmdGate(n, specPath, quietFail = false) {
  const spec = specPath ? { n, path: specPath } : pickRound(n);
  try {
    const out = sh("bash", ["docs/workflow/gate.sh", String(spec.n), spec.path]);
    if (quietFail) {
      console.log(out.trimEnd());
      return true;
    }
    console.log(out.trimEnd());
    return true;
  } catch (err) {
    const out = `${err.stdout ?? ""}${err.stderr ?? ""}`.trimEnd();
    if (out) console.log(out);
    else console.error(c.no("gate.sh 执行失败"));
    return false;
  }
}

function cmdPrompt(roundArg, id) {
  const spec = pickRound(roundArg);
  const { title, parts, lang } = renderPrompt(spec.n, id);
  const body = parts.join("\n\n");
  const file = join(ROOT, `specs/.prompt-${id}.txt`);
  mkdirSync(dirname(file), { recursive: true });
  writeFileSync(file, body + "\n");
  console.error(c.dim(`# ${id} ${title}`));
  console.error(c.dim(`# 已存一份：specs/.prompt-${id}.txt，直接复制下面整段`));
  console.log(lang === "bash" ? body : "```\n" + body + "\n```");
}

function cmdSave() {
  const input = readFileSync(0, "utf8");
  const re = /===FILE:\s*(\S+?)\s*===([\s\S]*?)===END===/g;
  let m;
  let n = 0;
  while ((m = re.exec(input)) !== null) {
    const path = m[1].trim();
    const body = m[2].replace(/^\n/, "");
    if (!/^(specs|docs)\//.test(path) || path.includes("..")) {
      console.error(c.no(`拒绝写入非 specs/ 或 docs/ 路径：${path}`));
      process.exitCode = 1;
      continue;
    }
    mkdirSync(dirname(join(ROOT, path)), { recursive: true });
    writeFileSync(join(ROOT, path), body);
    const lines = body.split("\n").length;
    console.log(c.ok(`${path}  ${lines} 行`));
    if (lines < 3) console.error(c.warn("只有不到 3 行，多半是粘漏了"));
    n++;
  }
  if (!n) {
    console.error(c.no("没找到 ===FILE: 路径=== ... ===END=== 块"));
    process.exitCode = 1;
  }
}

/* ---------------- 角色 × 适配器 ---------------- */

function loadConfig() {
  if (!existsSync(CONFIG)) return { roles: {} };
  try {
    return JSON.parse(readFileSync(CONFIG, "utf8"));
  } catch (e) {
    die(`wf.config.json 不是合法 JSON：${e.message}`);
  }
}

/**
 * 角色是流程的「座位」，适配器是「谁坐这个座位」。
 * 换工具只改 wf.config.json，不改这里，也不改提示词。
 */
const ROLES = {
  spec: { label: "起草规格", prompts: ["P1"], after: "它会给 §5 决策菜单，你裁定后走 P2" },
  spec_review: { label: "规格评审", prompts: ["P3"], after: "结论「可开工」才能进实现；退回走 P4" },
  implement: { label: "实现", prompts: ["P5"], after: "先看计划再回「开始」；做完进 code_review" },
  code_review: { label: "代码审核 + 空测试抽查", prompts: ["P6"], after: "必须修 0 且无「改坏仍绿」才进 accept" },
  accept: { label: "盲验收", prompts: ["P7"], after: "只喂 §2；失败按 runbook §7 分流" },
  docs: { label: "交付文档", prompts: ["P9a", "P9b", "P9c"], after: "三份都写进 docs/delivery/" },
};

function ingest(input) {
  const re = /===FILE:\s*(\S+?)\s*===([\s\S]*?)===END===/g;
  let m;
  let n = 0;
  while ((m = re.exec(input)) !== null) {
    const path = m[1].trim();
    const body = m[2].replace(/^\n/, "");
    if (!/^(specs|docs)\//.test(path) || path.includes("..")) {
      console.error(c.no(`拒绝写入非 specs/ 或 docs/ 路径：${path}`));
      process.exitCode = 1;
      continue;
    }
    mkdirSync(dirname(join(ROOT, path)), { recursive: true });
    writeFileSync(join(ROOT, path), body);
    const lines = body.split("\n").length;
    console.log(c.ok(`${path}  ${lines} 行`));
    if (lines < 3) console.error(c.warn("只有不到 3 行，多半是粘漏了"));
    n++;
  }
  if (!n) {
    console.error(c.no("没找到 ===FILE: 路径=== ... ===END=== 块"));
    process.exitCode = 1;
  }
  return n;
}

function buildPromptText(round, ids) {
  const spec = pickRound(round);
  return ids
    .map((id) => {
      const { parts } = renderPrompt(spec.n, id);
      return parts.join("\n\n");
    })
    .join("\n\n---\n\n");
}

function writeHandoff(role, round, text) {
  const path = join(ROOT, `specs/.handoff-${role}-R${round}.md`);
  writeFileSync(
    path,
    `<!-- ${role} R${round} 的交接稿。粘到对应工具，把它的输出整段存成文件后：\n     node docs/workflow/wf.mjs save < out.txt -->\n\n` + text + "\n",
  );
  return path;
}

async function dispatch(role, round, text) {
  const cfg = loadConfig().roles?.[role] ?? { adapter: "human" };
  const adapter = cfg.adapter ?? "human";

  if (adapter === "human") {
    const path = writeHandoff(role, round, text);
    console.log(c.b(`角色 ${role} 走人工交接`));
    console.log(`  提示词已写入 ${path}`);
    console.log(c.dim("  把它粘到对应工具，拿回输出后：node docs/workflow/wf.mjs save < out.txt"));
    return;
  }

  if (adapter === "cli") {
    const [cmd, ...fixed] = cfg.cmd ?? [];
    if (!cmd) die(`roles.${role}.cmd 是空的`);
    const probe = spawnSync(cmd, ["--version"], { cwd: ROOT, encoding: "utf8" });
    if (probe.error) {
      console.error(c.no(`找不到命令「${cmd}」（roles.${role}.cmd）`));
      console.error(c.dim(`  退回人工：把 adapter 改成 "human"，或先装好这个命令`));
      process.exitCode = 1;
      return;
    }
    const useStdin = cfg.stdin === true;
    console.log(c.dim(`# ${role} → ${cmd} ${fixed.join(" ")} ${useStdin ? "(stdin)" : "(argv)"}`));
    const r = spawnSync(cmd, useStdin ? fixed : [...fixed, text], {
      cwd: ROOT,
      input: useStdin ? text : undefined,
      encoding: "utf8",
      timeout: cfg.timeoutMs ?? 1800000,
      maxBuffer: 64 * 1024 * 1024,
    });
    const out = `${r.stdout ?? ""}${r.stderr ?? ""}`;
    const raw = join(ROOT, `specs/.raw-${role}-R${round}-${Date.now()}.txt`);
    writeFileSync(raw, out);
    console.log(c.dim(`# 原始输出 ${raw}（${out.split("\n").length} 行）`));
    if (r.status !== 0) {
      console.error(c.no(`退出码 ${r.status ?? r.signal}`));
      console.error(out.slice(-2000));
      process.exitCode = 1;
      return;
    }
    ingest(out);
    return;
  }

  if (adapter === "http") {
    if (!cfg.url) die(`roles.${role}.url 是空的`);
    console.log(c.dim(`# ${role} → POST ${cfg.url}`));
    let res;
    try {
      res = await fetch(cfg.url, {
        method: "POST",
        headers: { "content-type": "application/json", ...(cfg.headers ?? {}) },
        body: JSON.stringify({ role, round, prompt: text }),
        signal: AbortSignal.timeout(cfg.timeoutMs ?? 1800000),
      });
    } catch (e) {
      console.error(c.no(`请求失败：${e.message}`));
      process.exitCode = 1;
      return;
    }
    const body = await res.text();
    const raw = join(ROOT, `specs/.raw-${role}-R${round}-${Date.now()}.txt`);
    writeFileSync(raw, body);
    console.log(c.dim(`# HTTP ${res.status}，原始输出 ${raw}`));
    if (!res.ok) {
      console.error(c.no(`HTTP ${res.status}`));
      process.exitCode = 1;
      return;
    }
    // 有的接口回 JSON：{ text | content | output }
    let payload = body;
    try {
      const j = JSON.parse(body);
      payload = j.text ?? j.content ?? j.output ?? body;
    } catch {
      /* 就是纯文本 */
    }
    ingest(String(payload));
    return;
  }

  die(`未知 adapter「${adapter}」，支持 cli / http / human`);
}

function cmdRoles() {
  const cfg = loadConfig().roles ?? {};
  console.log(c.b("角色") + c.dim("（换工具只改 wf.config.json，不改提示词、不改代码）"));
  for (const [role, meta] of Object.entries(ROLES)) {
    const r = cfg[role] ?? { adapter: "human" };
    const how =
      r.adapter === "cli"
        ? `cli: ${(r.cmd ?? []).join(" ")}${r.stdin ? " (stdin)" : ""}`
        : r.adapter === "http"
          ? `http: ${r.url}`
          : "human（人工交接）";
    const avail =
      r.adapter === "cli" && r.cmd?.[0]
        ? spawnSync(r.cmd[0], ["--version"], { cwd: ROOT }).error
          ? c.no("命令不在本机")
          : c.ok("可用")
        : "";
    console.log(`  ${role.padEnd(12)} ${meta.label.padEnd(18)} ${how} ${avail}`);
    console.log(c.dim(`      提示词 ${meta.prompts.join("/")} · ${meta.after}`));
  }
}

function cmdRun(role, roundArg) {
  const meta = ROLES[role];
  if (!meta) die(`未知角色「${role}」。可用：${Object.keys(ROLES).join(" ")}`);
  const spec = pickRound(roundArg);
  const text = buildPromptText(spec.n, meta.prompts);
  console.log(c.b(`R${spec.n} · ${role} · ${meta.label}`));
  console.log(c.dim(`  ${meta.after}`));
  return dispatch(role, spec.n, text);
}

/* ---------------- main ---------------- */

const [cmd, a1, a2, a3] = process.argv.slice(2);
const num = (v) => (/^\d+$/.test(v ?? "") ? Number(v) : undefined);

await (async () => {
  switch (cmd) {
    case "status":
      cmdStatus(num(a1));
      break;
    case "gate":
      process.exitCode = cmdGate(num(a1), a2) ? 0 : 1;
      break;
    case "prompt":
      cmdPrompt(num(a2), a1);
      break;
    case "list":
      cmdList();
      break;
    case "roles":
      cmdRoles();
      break;
    case "run":
      await cmdRun(a1, num(a2));
      break;
    case "save":
      ingest(readFileSync(0, "utf8"));
      break;
    default:
      console.log(`wf — CogLink 流程编排器（角色 × 适配器）

  node docs/workflow/wf.mjs status [轮次]      现在该走哪一步 + 八条出口
  node docs/workflow/wf.mjs roles              每个角色现在由谁执行
  node docs/workflow/wf.mjs run <角色> [轮次]  按配置把这段提示词发给执行者
  node docs/workflow/wf.mjs prompt <P> [轮次]  只打印填好的提示词，不发送
  node docs/workflow/wf.mjs gate [轮次]        只跑出口检查
  node docs/workflow/wf.mjs save < out.txt     落盘 ===FILE=== 块
  node docs/workflow/wf.mjs list               列出全部提示词编号

角色：${Object.keys(ROLES).join(" / ")}
例：
  node docs/workflow/wf.mjs roles
  node docs/workflow/wf.mjs run code_review 1
`);
  }
})();
