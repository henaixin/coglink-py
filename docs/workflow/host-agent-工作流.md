# host_agent 开发与修复工作流（标准）

> 适用：**新模块开发、功能修补、Bug 修复**。
> 目标：**脱离任何一次会话，只看项目也能继续开发**——所有状态、决策、进度都在仓库里。
> 与 `runbook-v4.md` 的关系：那份管"大轮次（R1~Rn）+ 三席位"，本文管**日常变更**，两者可叠加。

---

## 一、角色

| 角色 | 谁 | 只做什么 |
|---|---|---|
| 规划者 / 审查者 | 主会话（DSH） | 读代码与文档、写规格、拆分任务、**审查**产出、跑验收、写记录 |
| 实现者 | `host_agent cli=workbuddy` | 按精确指令改代码与测试，**不做设计决策** |
| 验收者 | `host_agent cli=pi` | 用编译产物跑真实链路（MCP 工具、edge 连接） |

铁律：**定标准的人不做施工**。主会话不直接大改实现；实现者不自行扩大范围。

---

## 二、七个阶段（每一步都留痕）

| # | 阶段 | 谁 | 产物 |
|---|---|---|---|
| 0 | **接手** | 主会话 | 读 `AGENTS.md` → `docs/workflow/项目状态.md` → 相关 `specs/` |
| 1 | **定位** | 主会话 | 复现问题、找到最小改动面、列出受影响文件与测试 |
| 2 | **立规格** | 主会话 | 追加到 `specs/R<n>-<范围>.md`：现象 / 期望 / 验收判据 / 不改什么 |
| 3 | **委派实现** | workbuddy | 代码 + 测试（红→绿）；**只允许改指令里列出的文件** |
| 4 | **审查** | 主会话 | 逐条对照规格；跑 `ruff` / `mypy` / 受影响测试 |
| 5 | **验收** | pi / 宿主 | 按 `docs/delivery/测试流程.md` 跑真实链路 |
| 6 | **记录** | 主会话 | 更新 `项目状态.md`、必要时更新 `12` / 交付手册、提交 |

---

## 三、委派提示词模板（直接复制）

### 3.1 实现类（workbuddy）

```text
P5 · <轮次/主题>：<一句话目标>。**最多 6 次工具调用。**

背景（不要重新设计）：
- 现象：<可复现的命令 + 观察到的输出>
- 期望：<明确结果>
- 只允许改：<文件1>、<文件2>、<测试文件>
- 禁止：改 specs/、git add -A、重打交付包、动其它模块

要求：
1. 先跑一次现有测试作为基线（贴红/绿结果）
2. 改完再跑，贴红→绿证据
3. `ruff check` / `mypy src` 必须过
4. 只 `git add` 上面列出的文件，commit message：`<type>(<scope>): <一句话>`

【汇报】根因 / 改法 / 红→绿 / commit hash。最多 6 次工具调用。
```

### 3.2 审查类（新会话，不看实现过程）

```text
你只做代码审查，不改代码。读 <specs/Rn-…> 与以下 diff：<git show 摘要>。
逐条列出：① 是否满足验收判据 ② 越界改动 ③ 潜在副作用 ④ 缺失的测试。
输出：必须修 N 条 / 建议 M 条，每条给文件:行号。
```

### 3.3 验收类（pi）

```text
这是 CogLink client 编译产物：<zip 绝对路径>。
按包内 AGENT-INSTALL.md 安装到你自己，然后执行：
1) coglink-client doctor → 结论必须 ok
2) 调用 <工具名>，报告关键字段
不要修改项目源码，不要问问题。
```

---

## 四、批次纪律（防跑飞）

| 规则 | 原因 |
|---|---|
| 每次委派 **≤ 6 次工具调用** | 超过就容易乱改范围 |
| 指令里**写死文件名与测试名** | 避免"顺手重构" |
| 要求**红→绿证据**，不接受"已完成" | 历史上出现过虚假汇报 |
| 禁止 `git add -A` | 仓库里有大量未跟踪的文档/日志 |
| 实现者不碰 `specs/` 与交付目录 | 规格与发布是主会话职责 |

---

## 五、验证命令（每次必跑的最小集）

```bash
.venv/bin/ruff check .
.venv/bin/mypy src
.venv/bin/python -m pytest tests/unit -q --ignore=tests/unit/test_edge_gui_style.py
# 涉及打包/交付时再加：
.venv/bin/python tools/build.py --assemble-only
.venv/bin/python tools/verify_pack.py
```

GUI 相关测试在容器里跑不了（缺 libGL），到宿主机跑：
```bash
ssh 宿主 "cd <repo> && QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/unit/test_edge_gui_style.py -q"
```

---

## 六、会话断了怎么继续（关键）

**不依赖聊天记录**，按顺序读三样东西即可：

| 顺序 | 文件 | 得到什么 |
|---|---|---|
| 1 | `AGENTS.md` | 项目是什么、怎么跑测试、有哪些铁律 |
| 2 | `docs/workflow/项目状态.md` | 当前版本、在做的事、下一步、未决决策 |
| 3 | `specs/R<n>-<范围>.md` | 当前轮次的验收判据 |

若三者冲突：**以 `项目状态.md` 的"下一步"为准**，并在完成后回写。

---

## 七、失败处理

| 情况 | 动作 |
|---|---|
| 实现者连跑 2 次仍失败 | 停下来自己定位，不要反复给它同一指令 |
| 审查发现越界 | 回滚越界部分（`git checkout -- <file>`），重新委派 |
| 验收不通过 | 记入 `项目状态.md` 的"阻塞"，修复后再验收；**未通过不发版** |
| 需求变更 | 先改规格，再改代码；规格与代码不一致时以规格为准 |

---

## 八、交付与发版（摘要）

完整流程见 `docs/delivery/交付与部署手册.md`；验证见 `docs/delivery/测试流程.md`。

```bash
# 出包 → 部署 → 验证
python3 tools/make_build_kit.py --kind client --version <v> --token <t> --center-url <url>
python3 tools/make_build_kit.py --kind edge   --version <v> --token <t> --center-url <url>
bash tools/deploy_center.sh <v>
```
