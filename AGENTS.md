# AGENTS.md · CogLink 项目入口

> 任何 Agent（DSH / WorkBuddy / pi / 其它）进入本仓库，**先读这一页**。
> 这里只写"必须知道的最小集"，细节都在链接里。

## 一、这是什么

CogLink 三层架构：Agent → `coglink-client`（MCP，17 工具冻结）→ center（WS）→ `edge-agent`（动作执行）。
Python 3.12 + uv；测试 `pytest`；打包 PyInstaller onefile。

## 二、接手顺序（脱离会话也能继续）

> 以 [docs/workflow/项目状态.md](docs/workflow/项目状态.md) 为当前事实的唯一来源。

1. **本页**
2. [项目状态](docs/workflow/项目状态.md) —— 当前版本、验收基线与下一步
3. [R23/R24 变更说明](docs/delivery/R23-变更说明.md) —— 1.4.2.1～1.4.2.4 的变更与验收
4. `docs/workflow/未收口登记.md` —— 已确认暂不做的事项，避免误判“已修”
5. `docs/workflow/host-agent-工作流.md` —— 开发/修复的标准流程（含提示词模板）
6. `docs/workflow/架构与Agent导航.md` —— 模块地图、状态机、边界、改哪里
7. `docs/workflow/审计台账.md` —— pre-production 历史台账，当前审计编号与状态见项目状态
8. 当前轮规格 `specs/R<n>-*.md`
9. 需要背景时再读 `docs/refactor/`（只读主规格，**不要改**）
10. `docs/deployment/CI-CD-交付手册.md` —— 双站点 CI/CD 交付 Runbook
11. `docs/delivery/发布命名规范.md` —— GitHub Release 的 site-first tag/标题/私有规则
12. `docs/workflow/项目接管-新Agent.md` —— 1.3.3 历史接管指南
13. `docs/workflow/收口待定项-20261205.md` —— 审核待决事项与人工轮换记录

## 三、硬约束（违反即返工）

| 约束 | 说明 |
|---|---|
| **17 个 MCP 工具冻结** | 不新增/删除工具；能力扩展走 action 参数 |
| **错误码冻结在 46 个** | 不新增码，用 message/hint 区分 |
| **不做新 WS 消息** | 复用现有信封 |
| **配置 `extra=forbid`** | 改配置模型要同步 `center.yaml.example` 与手册 |
| **不改 `docs/refactor/`** | 主规格只读；变更写 `specs/` 与 delivery 文档 |
| **不 `git add -A`** | 仓库有大量未跟踪文档/日志，只 add 你改的文件 |
| **未通过验收不发版** | 验收流程见 `docs/delivery/测试流程.md` |

## 四、常用命令

```bash
.venv/bin/ruff check .                 # 风格
.venv/bin/mypy src                     # 当前有 1 处既有 explicit-any（src/coglink/edge/commands.py:415），不属本轮新增
env -u DISPLAY -u WAYLAND_DISPLAY -u http_proxy .venv/bin/python -m pytest tests/unit -q --ignore=tests/unit/test_edge_gui_style.py
# 并行（pytest-xdist）：4 核 `-n 4`，内存受限的机器不要超过；serial 用例单列串行
uv run --frozen pytest -q -n 4 -m "not serial" tests/unit tests/contract
.venv/bin/python tools/build.py --only edge --only client   # 编译产物
.venv/bin/python tools/make_build_kit.py --kind edge --version <v>   # 编译不碰 token
.venv/bin/python tools/verify_pack.py  # 包校验
bash tools/deploy_center.sh <版本>      # 仅适用于 v1 包；v2 流程见下方手册
```

Center v2 包按 [CI/CD 交付手册 §4「阶段 B」](docs/deployment/CI-CD-交付手册.md#4-阶段-b部署-center-并生成-center-info) 下载、校验与部署。

GUI 测试需宿主机（容器缺 libGL）：`QT_QPA_PLATFORM=offscreen`。

## 五、目录速查

| 路径 | 内容 |
|---|---|
| `src/coglink/{client,edge,center,common,actions}` | 三端与动作实现 |
| `specs/R<n>-*.md` | 每轮规格与验收判据 |
| `docs/refactor/` | 只读主规格（09/12/08 最常查） |
| `docs/deployment/` | 部署、安装、使用文档入口 |
| `docs/delivery/` | 测试流程、包契约、发布规范与历史记录 |
| `docs/delivery/发布命名规范.md` | Release tag、标题、下载命令与私有发布边界 |
| `docs/workflow/` | 本工作流与项目状态 |
| `docs/workflow/架构与Agent导航.md` | 模块/状态机/安全边界/测试入口 |
| `docs/workflow/审计台账.md` | 审计发现、修复证据与延期项 |
| `dist/<版本>/` | 本地产物目录，v2 正式交付资产见站点 Release |
| `packs/` | 装配中间产物（不入库） |

## 六、开工前自检

1. 读 `项目状态.md` 的"下一步"，确认与你手上的任务一致
2. 确认要改的文件清单与测试名（**不要边改边找**）
3. 先跑一次基线测试，记录红/绿
4. 完成后回写 `项目状态.md`
