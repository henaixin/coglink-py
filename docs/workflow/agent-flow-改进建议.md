# agent-flow 插件改进建议（2026-12-05）

> 来源：CogLink 1.4.2.1 → 1.4.2.4 发版过程，共 **30+ 次 `flow_run` 派发**。
> **核心结论：真正因为代码写错而失败的次数为 0**，全部失败来自工具层。
> 按 P0 → P1 → P2 顺序处理。

---

## 🔴 P0：严重影响可用性

### 1. 审批卡创建失败后静默卡死

**现象**

任务状态进入 `awaiting_approval`，但任务 JSON 里 `approvals: []` 是空的，
DSH 界面上没有任何审批卡片或按钮可点。任务永久卡住，只能 `flow_cancel` 重派。

**实测记录（同一天内出现 6 次）**

```json
"status": "awaiting_approval",
"approvals": [],
"last_error": null
```

**另一种变体**（至少报错了，但用户无从修复）：

```json
"approvals": [{"gate": "secret_operation", "decision": "pending"}],
"last_error": "人工审批不可用：ask_user_question was aborted before the user answered；已创建 pending 审批记录，请修复 user-questions 后重试。"
```

**建议**

1. 审批记录创建失败时**明确报错并退出**，不要停在 `awaiting_approval`；
2. 提供降级开关：`task_spec.gates: "warn"` 记录警告但不阻塞；
3. `flow_cancel` 时清理 pending 的 approval 记录。

---

### 2. `skip_gates` 参数未生效

两种传参位置都试过，均报错：

```
Error: unknown task_spec field: skip_gates      ← 放在 task_spec 里
Error: unknown argument: skip_gates             ← 放在 flow_run 顶层
```

**建议**

- 确认 `skip_gates` 是否真的已实现、正确的传参位置在哪；
- 若已实现，在工具 schema 描述里写清楚。

---

### 3. 写任务强制要求工作区干净，缺少原子化的"先提交再派工"

**现象**

```
last_error: "checkout changed after baseline/review; refusing to dispatch the writer"
```

工作区有**任何**未提交改动（哪怕与任务无关）就拒绝派发。`allow_dirty: true` 不能绕过。

**今天卡了 4 次**。其中一次是为了提交「创建 project.json」这个任务本身——
要用写任务提交改动，但改动让工作区不干净，写任务又被拒，形成死锁。

**建议**

1. `flow_run` 增加 `auto_commit_dirty: true`：派发前自动 commit/stash 现有改动；
2. 或在报错信息里直接给出可执行修复命令：
   ```
   工作区有未提交改动：.gitignore, docs/xxx.md
   修复：git add .gitignore docs/xxx.md && git commit -m "wip"
   ```

---

### 4. `unfinished` 非空即判失败，但"客观环境限制"也是 `unfinished`

**现象**

agent 在回执里如实写：

```json
"unfinished": ["当前环境为 Linux，Windows 原生编译及真机验证仍待验证。"]
```

任务被判 `failed`：

```
invalid evidence: receipt.unfinished is not empty (1 item(s)); resolve them or set verify.acceptUnfinished
```

**今天至少 7 次**因为这类环境限制被判失败。agent 没有错，它只是诚实登记了无法验证的内容。

**建议**

1. 区分「实现未完成」与「环境无法验证」；
2. 提供简化的 `task_spec.accept_unfinished: true`（现在必须写 `verify.acceptUnfinished`）；
3. 在报错信息里直接给出修复片段。

---

## 🟠 P1：频繁踩坑

### 5. 写任务默认提交到 `agent-flow/<task-id>` 分支，不自动合回 master

**现象**

- agent 在 `agent-flow/<task-id>` 分支提交；
- `flow_verify` 在 **master** 上比对，报「baseline 到 HEAD 没有提交改动」；
- 每次都要人工 `git merge`。

**建议**

1. `task_spec.target_branch` 支持指定 `master`；
2. `flow_verify` 增加 `--branch` 参数；
3. 新增 `flow_merge(task_id)` 工具；
4. 若任务已在独立分支提交，`flow_verify` 应自动检测到该分支。

---

### 6. 关键词闸门误判

**误判实例**

| 任务文本内容 | 被误判为 | 实际含义 |
|---|---|---|
| `release-v1.yaml`（文件名） | `production_deploy` | 仓库里的版本清单文件 |
| 「不得删除、移动、修改」 | `destructive_data` | 否定表述，是保护约束 |
| `device.json`（文件名） | `secret_operation` | 数据文件名 |
| 「只在 Windows 构建」 | `architecture` | 构建目标 |

**建议**

1. 关键词**只扫 `goal` 字段**，不扫 `constraints` / `files` / `scope` / `notes`；
2. `constraints` 天然包含「不得删除 X」这类否定表述，必然误判；
3. 关键词收窄为精确短语（如「部署到生产」而非「release」）。

---

## 🟡 P2：体验改进

### 7. `flow_wait` 的 schema 校验

任务运行中时 `branch` / `commit` / `pr` / `verification` 为 `null`，被 DSH schema 拒绝：

```
"value.branch" must be a string;
"value.commit" must be a string;
"value.pr" must be a string;
"value.verification" must be an object
```

修了两轮才通过。**建议**：在 `normalizeStatusOutcome()` 里统一 `?? ""` / `?? {}`。

### 8. 缺少实时日志查看

`flow_status` 只给状态。要看 agent 正在干什么必须去翻
`.agent-flow/state/logs/<task>/.../implement.stdout.log`。

**建议**：`flow_logs(task_id, tail=50)` 直接返回日志尾部。

### 9. 失败后不保留上下文

`flow_cancel` → 重新 `flow_run`，agent 从零开始，之前跑的测试全部白费。

**建议**：`flow_retry(task_id, note="补充要求：...")` 复用同一工作区。

### 10. 评审与实现消耗在纸面规格上

实测某任务经历 12 轮「评审 → 改规格 → 再评审」，**代码零改动**。

评审价值确实存在（指出了「双 serve 互相踢线」「静默覆写凭据」等真实缺陷），
但 12 轮后规格已细到「某个函数读哪个 env 变量」，**纸面推演边际收益极低**。

**建议**

- 设置评审轮次上限（如 2 轮），之后强制进入实现；
- 对 `risk: low` 且 `scope` 很小的任务跳过评审。

---

## 附：成功的任务长什么样

对照今天**成功完成**的几次派发，共同点是：

1. 任务内容已完全确定（如「把这四个版本号从 A 改成 B」）；
2. 在 `goal` 里**逐字给出**要写入的文件内容；
3. `scope` 与 `files` 精确到单个文件；
4. 回执明确要求 `unfinished: []`。

**建议**：`flow_plan` 的简报对高风险任务自动提示
「建议在 goal 中逐字给出代码，而非描述意图」。

---

## 优先级总结

| 优先级 | 项 | 预估收益 |
|---|---|---|
| P0 | 1、2、3、4 | 解决今天 20 次阻塞中的全部 |
| P1 | 5、6 | 解决 12 次判失败 |
| P2 | 7、8、9、10 | 提升日常效率 |

**如果只做一件事：修 P0-1（审批卡静默卡死）。**
