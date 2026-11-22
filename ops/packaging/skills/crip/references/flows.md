# CRIP `op=flow` 编写与接入指南（Agent 用）

> 读者：要新增 / 整合 CRIP 多步链路的 Agent。
> 先读 `SKILL.md`、`references/fields.md`、`references/playbooks.md`。
> 模板目录与索引见 `../flows/README.md`；静态校验用 `tools/validate_flows.py`。
> 本文只讲 **flow 的结构、约束、写法、放哪里、怎么验收**，不重复接口字段。

## 0. 先记住三句话

1. **`op=flow` 是“按固定顺序执行 N 个 HTTP 步骤”的数据，不是工作流引擎。**
   没有循环、没有分支、没有并行、没有自动回滚。
2. **模板槽位 `${params.x}` 由 Agent 解析；运行时只认 `${stepN...}`。**
   把 `${params...}` 原样发给客户端，平台会收到这串字面量。
3. **写链路先取 plan、念影响面、拿 `confirm_token` 再执行；失败即停，不回滚。**

---

## 1. 能力边界

| 能做 | 不能做 |
|---|---|
| 最多 **8 步**，严格顺序执行 | 循环 / 按运行时数量展开 |
| 每步一次 HTTP（GET/POST/PUT/PATCH/DELETE） | 分支、条件跳过、并行 |
| 步骤间用 `${stepN...}` 取前序响应 | 在 path / query 里用占位符（只支持 body） |
| 整链一次 plan + 一个 `confirm_token` | 每步单独确认 / 每步单独 target |
| 失败即停并回传已完成步骤 | 自动回滚、自动重试写步骤 |
| 整链同端执行（edge 或 client） | 一个 flow 里跨两台机器 |
| 复用现有 `crip_call` / 错误码 | 新增 MCP 工具 / WS 消息 / 错误码 |

**风险档位取整链最高**：任一步是 R1/R2，整链按 **R2** 处理；只有全 R0 才免确认。
`risk` 字段只能把步骤风险**调高**，不能调低。

---

## 2. 运行契约

### 2.1 入参

`ljb_call(action="crip_call", args={...})` 的 `args` 形状：

```json
{
  "op": "flow",
  "base_url": "http://172.19.11.152:8081",
  "username": "operator",
  "password": "***",
  "target": "edge",
  "steps": [
    {"method": "GET",  "path": "/vam/stream/job/combination/configs",
     "query": {"job_id": "job-1", "page_size": "200"}},
    {"method": "POST", "path": "/vam/stream/job/combination/caisa_v4/configs",
     "body": {"job_id": "job-1", "fields": ["threshold_v4"], "threshold_v4": "..."}},
    {"method": "GET",  "path": "/vam/stream/job/combination/configs",
     "query": {"job_id": "job-1", "page_size": "200"}}
  ]
}
```

- `target` 是**整链**执行位置，不是每步字段；flow 内部步骤不允许写 `target`。
- `query` 的键和值**都必须是字符串**（数字也要写成 `"200"`）。
- `path` 必须是相对路径（以 `/` 开头），不能是绝对 URL、不能含 `..`。
- 用户名/密码只在最外层，**不允许**出现在任何 step 的 body/query 里。

### 2.2 两阶段确认（R2 flow 必须）

第一次调用（不带 `confirm_token`）**不发业务请求**，只返回：

```json
{"outcome":"succeeded","data":{
  "confirmation_required": true,
  "risk_level": "R2",
  "plan": {"step_count": 3, "impact": ["共 3 步，按顺序执行，任一步失败即停"],
            "steps": [{"index":0,"method":"GET","path":"...","risk":"R0","impact":[...]}]},
  "confirm_token": "…",
  "rollback_hint": "flow 失败即停、不自动回滚：已完成的步骤需人工复核…"
}}
```

Agent 必须：
1. 把 `plan.steps[].impact` 和 `rollback_hint` **念给用户**；
2. 用户明确确认后，带 `confirmed: true` + **同一个** `confirm_token` 再调一次；
3. 任一 step 的 method/path/body/query 变了（包括顺序），token 立即失效，必须重新取 plan。

token 5 分钟过期、一次性；与参数不符 / 过期 / 重复使用分别回「确认无效 / 确认已过期 / 确认已使用」。

### 2.3 占位符（只支持 body）

- 写法：`${step1.data.job_id}`、`${step2.data.combination_id}`。
- `N` 从 **1** 开始；只能引用**前序**步骤（`${step1...}` 不能出现在第 1 步）。
- 解析源是前序步骤的**完整响应 body**，所以通常要带 `data.` 前缀。
- 对象/数组会被序列化成 JSON 字符串再填入。
- **path / query 不支持占位符**。需要“上一步返回的 id 放进下一步 path”时，flow 做不到，改用多次 `op=call`。

### 2.4 返回

成功：

```json
{"outcome":"succeeded","data":{
  "op":"flow","risk_level":"R2","succeeded":true,
  "completed_steps":[{"index":0,"method":"GET","path":"/...","status_code":200}],
  "executed_steps":[{"index":0,"method":"GET","path":"/...","query":{},"body":{}}]
}}
```

失败（fail-fast）：

```json
{"outcome":"failed","error":{
  "code":"E_…",
  "message":"flow 第 2 步失败（HTTP 400），后续步骤未执行",
  "details":{
    "succeeded":false,
    "completed_steps":[...],
    "failed_step":{"index":1,"method":"POST","path":"/...","code":"E_…","message":"HTTP 400"},
    "executed_steps":[...],
    "rollback_hint":"..."
  }
}}
```

`executed_steps` 是实际下发的参数（已脱敏），用于审计；**不会**把密码/token 写进去。

---

## 3. 写一个 flow 的步骤

1. **查字段**：路径、method、必填字段、枚举，一律以 `references/fields.md` 为准。不要从记忆里拼，不要写 `/v1`。
2. **定档位**：R0 只读 / R1 可逆写 / R2 不可逆。写操作先想清楚“失败后怎么人工收拾”。
3. **先放读步骤**：写之前必须有一读取当前值/定位 id 的步骤（“写前必读”），否则不要写。
4. **写步骤最小化**：只放必要字段；body 里不出现密码/token；能一次写一个对象就不要批量扩大影响面。
5. **最后放回读步骤**：同一条读接口再查一次，证明值已变；引擎参数另加引擎侧验证（见 `SKILL.md` 铁律 2）。
6. **自检**：跑第 4 节的清单；能只读就先跑只读版。
7. **取 plan 干跑**：即使不执行，也先看 `plan.steps[].impact` 是否符合预期，再决定是否让用户确认。

### 反例（直接判不合格）

- 写操作前没有读步骤，或读的是另一个 job/algorithm 的 id。
- 把“按 N 个点位循环写”塞进一个 flow（flow 不能循环；一个组合一个 flow，或用 `op=batch`）。
- 在 path/query 里写 `${step1.data.id}`（运行时不解析）。
- 把 `${params.job_id}` 原样发给客户端（模板槽位没解析）。
- 把 `password` / `token` 放进 `steps`。
- 把 `verified=true`（库回读）当成引擎生效。
- flow 失败后自动重试写步骤（可能重复创建对象）。

---

## 4. 模板文件格式（放进仓库时用）

flow 文件是**给人看 + 给 Agent 填参**的模板，不是运行时直接加载的配置。
Agent 读取模板 → 用本次数据替换 `${params.x}` → 把 `steps` 内联进 `crip_call op=flow`。

```json
{
  "schema": "coglink.crip.flow/v1",
  "name": "threshold-adjust-from-labels",
  "title": "按报警标注调整阈值",
  "description": "读当前阈值 → 写 v4 阈值 → 回读；不改任务结构。",
  "risk": "R2",
  "preconditions": ["已确认目标 job_id / algorithm_id / combination_id", "已确认误报/正报字段"],
  "params": {
    "job_id": {"type": "string", "required": true, "description": "目标流任务 id"},
    "algorithm_id": {"type": "integer", "required": true},
    "combination_id": {"type": "string", "required": true},
    "threshold_v4": {"type": "string", "required": true, "description": "已确认的新阈值 JSON"}
  },
  "steps": [
    {"method": "GET", "path": "/vam/stream/job/combination/configs",
     "query": {"job_id": "${params.job_id}", "page_size": "200"}},
    {"method": "POST", "path": "/vam/stream/job/combination/caisa_v4/configs",
     "body": {"job_id": "${params.job_id}",
              "algorithm_ids": ["${params.algorithm_id}"],
              "combination_ids": ["${params.combination_id}"],
              "fields": ["threshold_v4"], "threshold_v4": "${params.threshold_v4}"}},
    {"method": "GET", "path": "/vam/stream/job/combination/configs",
     "query": {"job_id": "${params.job_id}", "page_size": "200"}}
  ],
  "verify": ["回读 threshold_v4 已变", "引擎侧计数/输出 fps 有变化，或明确标“待重启生效”"],
  "rollback": "写回原 threshold_v4；失败即停，已写步骤人工复核"
}
```

约定：

- `name` 小写 kebab-case，与文件名一致。
- `risk` 写整链最高档；R2 必须能说清 `rollback`。
- `params` 只放“本次会变”的值；固定常量直接写进 steps。
- `steps` 里的 `${params.x}` 是**模板槽位**；运行时占位符只写 `${stepN...}`。
- 文件名：`<name>.json`；骨架/示例用 `_` 前缀，不被索引。

---

## 5. 怎么接入项目

### 5.1 只是 flow 数据 / JSON（推荐，不改核心代码）

1. 放到：`ops/packaging/skills/crip/flows/<name>.json`
2. 在 `flows/README.md` 的索引表加一行（名称、用途、风险、前置条件）。
3. 在 `references/playbooks.md` 对应场景里加一句“可用 `flows/<name>.json`”。
4. 在 `SKILL.md` 的「写操作与 playbook」表里挂上入口。
5. 跑自检：`python tools/validate_flows.py`（结构/上限/占位符/敏感键）。
6. 重新产出编译包（skill 随 `ops/packaging/skills` 进包）：
   `tools/make_build_kit.py --kind client --version <v> ...`
7. 只提交上述文件；不要 `git add -A`。

### 5.2 是 Python 生成器 / 校验器 / 汇总脚本

- 放在 `tools/flow_templates/<name>.py`（仓库维护者/Agent 侧运行），**不要**放进 client/edge 运行时。
- 输入：本次参数（job_id、时间范围、点位等）；输出：可直接内联的 `steps` JSON + 一份对照表。
- 脚本本身不碰平台；取数仍走 `crip_call`（只读），写仍走 `op=flow`。
- 加单测：给定输入 → 输出步骤数 ≤8、占位符合法、无 `${params...}` 残留。

### 5.3 要求“客户端/edge 运行时自动加载命名 flow”

这属于**核心能力变更**，不是加一个文件：

- 可能触碰 `crip_call` 的 action 契约、模板分发（edge 上也要有文件）、版本兼容；
- 17 个 MCP 工具、46 个错误码、WS 消息类型都是冻结的；
- 必须先立 `specs/` 规格、写清楚失败语义与验收断言，再动代码；
- **不要让 Agent 为了“能跑”就新增工具、错误码或 WS 消息。**

默认建议：**flow 模板只在 Agent 侧解析，运行时仍传内联 `steps`**。这样 edge 不需要同步模板文件，也不会出现“客户端有模板、edge 没有”的版本错配。

### 5.4 交接给 Agent 的最小材料

把下面几项一起给，Agent 才能安全整合：

1. flow 文件 / Python 代码 / 现有脚本；
2. 目标接口的 method + path + 必填字段（最好附一次真实只读回包）；
3. 参数来源与计算规则（例如误报率怎么算、阈值怎么定、上下限）；
4. 成功判据：回读哪个字段、引擎侧看哪个指标；
5. 失败回滚：写错了怎么恢复；
6. 执行端：`target=edge` 还是 `client`；
7. 是否允许先只读干跑、是否需要真实凭据。

---

## 6. 自检清单（提交前逐条打勾）

- [ ] 步骤数 1–8，严格顺序，无循环/分支。
- [ ] 每步有 `method` + `path`；path 以 `/` 开头、无 `..`、无 `://`。
- [ ] `query` 键值全是字符串。
- [ ] 写步骤前有读步骤；最后有回读步骤。
- [ ] `${stepN...}` 只出现在 body，且 N < 当前步序号（1 基）。
- [ ] 发给客户端的 `steps` 里**没有** `${params...}` 残留。
- [ ] 没有密码/token/Authorization 出现在 steps。
- [ ] 整链风险已按最高档标注；R2 已写清 `impact` 与 `rollback`。
- [ ] 引擎参数有二次验证，或明确写“待重启生效”。
- [ ] 失败即停的善后步骤已写进 playbook。

---

## 7. 一句话

**接口顺序是知识，写进模板；本次参数是数据，交给 Agent 填。**
能只读探索的，让 Agent 自由查；一旦要写，按模板、取 plan、念影响面、再执行。
