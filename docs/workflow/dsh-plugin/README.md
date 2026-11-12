# dsh-plugin-coglink-wf

## 这是什么

一个**流程编排器**，不是 agent，也不调用任何模型。

它只管这四件事：

1. **状态机** —— 从磁盘上的产物（spec、问题单、验收报告）推出「现在该走哪一步」
2. **提示词渲染** —— 从 `docs/workflow/runbook-v4.md` 里抽提示词，填好 `<n>`/`<SPEC>`/`<起点>`，并把本轮专项抄进去
3. **适配器分发** —— 把这段提示词发给「这个角色的执行者」，拿回输出
4. **产出落盘 + 门禁** —— 认 `===FILE: ...===` 块写文件，跑八条出口检查

它不写产品代码、不改 `specs/` 正文、不替人签字、不判断「可交付」。

## 为什么是「角色 × 适配器」

流程有六个座位，但**谁坐哪个座位是配置，不是代码**：

| 角色 | 干什么 | 换工具的代价 |
|---|---|---|
| `spec` | 起草轮次规格 | 改一行 `wf.config.json` |
| `spec_review` | 规格评审 | 同上 |
| `implement` | 实现 | 同上 |
| `code_review` | 代码审核 + 空测试抽查 | 同上 |
| `accept` | 盲验收 | 同上 |
| `docs` | 三份交付文档 | 同上 |

今天用 Pi，明天换 Claude Code / Codex / opencode / 另一个 DSH 会话，都只改配置：

```json
{
  "roles": {
    "accept": { "adapter": "cli",  "cmd": ["pi", "-p"] },
    "spec":   { "adapter": "http", "url": "http://127.0.0.1:9999/run" },
    "implement": { "adapter": "human" }
  }
}
```

三种适配器：

| adapter | 怎么工作 | 什么时候用 |
|---|---|---|
| `cli` | `spawn` 命令，提示词走 argv 或 stdin，收 stdout | 工具有非交互模式 |
| `http` | `POST {role, round, prompt}`，收 `text/content/output` 或纯文本 | 工具有本地端口 |
| `human` | 把提示词写成 `specs/.handoff-<role>-R<n>.md`，你粘完再用 `save` 回收 | GUI 工具、没有接口 |

`cli` 加了 `"stdin": true` 就把提示词从标准输入喂进去（有的 CLI 不吃超长 argv）。

## 直接用（不装插件）

```bash
cd /home/corerain/env/DevForge/products/coglink-py

node docs/workflow/wf.mjs status 1      # 现在在哪 + 八条出口
node docs/workflow/wf.mjs roles         # 每个角色现在由谁执行
node docs/workflow/wf.mjs run accept 1  # 按配置分发；没配就是写交接稿
node docs/workflow/wf.mjs prompt P6 1   # 只看提示词
node docs/workflow/wf.mjs save < out.txt # 落盘外部工具的输出块
```

## 装成 DSH 插件

装完多一个工具 `coglink_wf`，在对话里就能直接：

| action | 参数 | 作用 |
|---|---|---|
| `status` | `round?` | 当前步骤 + 出口 |
| `roles` | — | 角色到工具的映射 |
| `run` | `role`, `round?` | 按配置分发并收货 |
| `prompt` | `prompt_id`, `round?` | 只打印提示词 |
| `gate` | `round?` | 只跑检查 |
| `save` | `content` | 落盘输出块 |
| `list` | — | 提示词编号 |

安装（会改全局 profile，需要审批，可回滚）：

```bash
export DSH_HOME=/home/corerain/software/deepseek-dsh/dsh-home
cd "$DSH_HOME/profiles/web"
cp package.json package.json.bak-$(date +%Y%m%d-%H%M%S)
pnpm add file:/home/corerain/env/DevForge/products/coglink-py/docs/workflow/dsh-plugin
# 再把 "dsh-plugin-coglink-wf" 追加到 package.json 的 dsh.profile.bundles
# 重启 dsh web
```

回滚：`mv package.json.bak-* package.json && pnpm install`，起不来就 `dsh rescue --from-default-profile web`。

**还没在真实 profile 里加载过**——只做了语法校验和端到端适配器测试（用假 CLI 验证了「渲染 → 分发 → 收货 → 落盘」整条链）。第一次装请确认 `dsh web` 能起来、工具列表里有 `coglink_wf`。
