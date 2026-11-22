# CRIP flow 模板目录

这里放**模板**，不是运行时配置。Agent 读模板 → 用本次数据替换 `${params.x}` →
把 `steps` 内联进 `ljb_call(action="crip_call", args={"op":"flow", ...})`。

编写规则见 [`../references/flows.md`](../references/flows.md)。

## 索引

| name | 用途 | 风险 | 前置条件 | 文件 |
|---|---|---|---|---|
| _（待添加）_ | — | — | — | — |

## 命名与约定

- 文件名 `<name>.json`，`name` 小写 kebab-case 且与文件名一致。
- 骨架/示例用 `_` 前缀（如 `_template.json`），不进索引、不被当作可执行模板。
- 每个模板必须带 `schema: "coglink.crip.flow/v1"`、`params`、`steps`、`verify`、`rollback`。
- 步骤 1–8 步；写步骤前必须有读步骤；最后有回读步骤。
- 模板里 `${params.x}` 是给 Agent 的槽位；运行时只认 `${stepN...}`，且只支持 body。
- 不允许出现密码 / token / Authorization；不允许 step 级 `target`。
- 新增后同步更新本索引、`references/playbooks.md` 对应场景、`SKILL.md` 的入口表。

## 自检

```bash
python tools/validate_flows.py
```

退出码 0 才允许提交；错误信息会指出文件、步骤号和字段。
