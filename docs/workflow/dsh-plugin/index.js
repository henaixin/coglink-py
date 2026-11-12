/**
 * DSH 插件 · CogLink 流程编排器
 *
 * 把 docs/workflow/wf.mjs 的能力暴露成一个模型可见工具，这样在对话里就能：
 *   查当前该走哪一步 / 取填好的提示词 / 跑出口检查 / 落盘判断席位的产出。
 *
 * 它本身不做判断，也不碰产品代码——只是把 runbook-v4 的机械部分自动化。
 */
import { spawnSync } from "node:child_process";
import { defineTool } from "@deepseek-ai/dsh-tools";

export const name = "coglink-wf";
export const inject = ["tools"];

const DEFAULT_WORKSPACE = "/home/corerain/env/DevForge/products/coglink-py";

function run(workspace, args, input) {
  const r = spawnSync(process.execPath, [`${workspace}/docs/workflow/wf.mjs`, ...args], {
    cwd: workspace,
    encoding: "utf8",
    input,
    timeout: 180_000,
    maxBuffer: 32 * 1024 * 1024,
  });
  if (r.error) return `执行失败：${r.error.message}`;
  const out = `${r.stdout ?? ""}${r.stderr ?? ""}`.trimEnd();
  if (r.status !== 0) return `退出码 ${r.status}\n${out}`;
  return out;
}

export function apply(ctx, config) {
  const workspace = config?.workspace ?? DEFAULT_WORKSPACE;

  ctx.tools.register(
    defineTool({
      name: "coglink_wf",
      description:
        "CogLink 六轮流程的编排器（角色 × 适配器，不绑定具体工具）。" +
        "action=status 查当前该走哪一步与八条出口；action=roles 看每个角色现在由谁执行；" +
        "action=run 按 wf.config.json 把该角色的提示词发给执行者（cli/http/人工交接），并收集 ===FILE=== 产出；" +
        "action=prompt 只打印填好的提示词；action=gate 只跑出口检查；" +
        "action=save 把外部工具的输出块落盘；action=list 列出提示词编号。" +
        "它不写产品代码、不改 specs 正文、不替人签字。",
      parameters: {
        action: {
          type: "string",
          enum: ["status", "roles", "run", "prompt", "gate", "list", "save"],
          required: true,
          description: "要做的动作。",
        },
        role: {
          type: "string",
          enum: ["spec", "spec_review", "implement", "code_review", "accept", "docs"],
          description: "action=run 时的角色。角色到工具的映射在 docs/workflow/wf.config.json。",
        },
        prompt_id: {
          type: "string",
          description: 'action=prompt/save 时的提示词编号，如 "P6"、"P9"。',
        },
        round: {
          type: "integer",
          description: "轮次号，如 1 表示 R1。省略时取 specs/ 下最大的轮次。",
        },
        content: {
          type: "string",
          description: "action=save 时，判断席位输出的完整文本（含 ===FILE: 路径=== ... ===END===）。",
        },
      },
      async execute(args) {
        const ws = workspace;
        const round = args.round === undefined ? [] : [String(args.round)];
        switch (args.action) {
          case "status":
            return run(ws, ["status", ...round]);
          case "gate":
            return run(ws, ["gate", ...round]);
          case "list":
            return run(ws, ["list"]);
          case "roles":
            return run(ws, ["roles"]);
          case "run": {
            if (!args.role) return "缺少 role（spec / spec_review / implement / code_review / accept / docs）";
            const r = run(ws, ["run", args.role, ...round]);
            return r;
          }
          case "prompt": {
            if (!args.prompt_id) return "缺少 prompt_id（先用 action=list 看编号）";
            return run(ws, ["prompt", args.prompt_id, ...round]);
          }
          case "save": {
            if (!args.content) return "缺少 content（判断席位的完整输出）";
            return run(ws, ["save"], args.content);
          }
          default:
            return `未知 action：${args.action}`;
        }
      },
    }),
  );
}
