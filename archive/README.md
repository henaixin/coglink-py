# 历史归档

| 原路径 | 归档位置 | 归档原因 | 现役替代入口 |
|---|---|---|---|
| `specs/.*`（42 个已跟踪的过程文件） | [specs-r1-r6/](specs-r1-r6/) | 保留早期轮次的决策菜单、调研证据和验收报告。 | [每轮规格](../specs/)与[交付文档](../docs/delivery/) |
| `specs/R26-macos-arm64.md` | [specs-r1-r6/](specs-r1-r6/) | R26 macOS 适配已终止，规格作为决策记录保存。 | 无。平台状态见[项目状态](../docs/workflow/项目状态.md)。 |
| `docs/workflow/dsh-plugin/`（4 个文件） | [workflow-dsh-plugin/](workflow-dsh-plugin/) | 旧 DSH 插件已退出工作流，配置含历史环境路径。 | [工作流编排器](../docs/workflow/wf.mjs) |
| `docs/workflow/runbook.md`、`docs/workflow/agent-prompts.md` | [workflow-legacy/](workflow-legacy/) | v3 台本和 v2 提示词已于 2026-11-12 标记作废。 | [v4 台本](../docs/workflow/runbook-v4.md) |
| 根目录的 `tc-crip-003-client-checks.py`、`tc-crip-003-results-1.3.2-rebuilt.json`、`tc-crip-003-results-1.3.3.json` | [tc-crip-003/](tc-crip-003/) | 保存 R18 一次性手工回归脚本与两版结果。 | [`tests/unit/test_crip_*.py`](../tests/unit/) |
| `ops/systemd/.gitkeep` | [ops-systemd/](ops-systemd/) | 历史空目录占位。 | 无对应 systemd 单元。 |
