# CRIP flow 模板目录

这里放**模板**，不是运行时配置。Agent 读模板 → 用本次数据替换 `${params.x}` →
把 `steps` 内联进 `ljb_call(action="crip_call", args={"op":"flow", ...})`。

编写规则见 [`../references/flows.md`](../references/flows.md)。

## 索引

| name | 用途 | 风险 | 前置条件 | 配套 |
|---|---|---|---|---|
| `camera-add` | 新增点位 + 回读列表（配置前置段） | R2 | 分组 id、stream_url 已查重 | 仅新点位；接着跑 `camera-job-configure` |
| `camera-job-configure` | 建任务 → 绑算法 → 回读（配置段，点位已存在） | R2 | 已拿到 camera_id、引擎有空槽 | 接着跑 `job-enable` |
| `job-enable` | 启动任务 + 回读（启用段） | R2 | 已 check 且 `is_ready=true`，allocations 已抄出 | 跑在 `camera-job-configure` 之后 |
| `threshold-adjust` | 读阈值 → 写 `caisa_v4` → 回读 | R2 | 已拿到 combination_id、已按日志聚合算出新 `threshold_v4`、已留回滚值 | 日志读取在 Agent 侧只读完成 |
| `_template` | 骨架，不进索引 | — | — | 复制后改名 |

> `camera-job-configure` 的 `${step1.data.job_id}` 以 `{data:{job_id}}` 回包为准；
> 首次用前先只读确认建任务回包形状，顶层就改成 `${step1.job_id}`。
> `threshold-adjust` 不读日志：日志的 `degree=1/2`、分页与聚合由 Agent 只读完成（见 playbook 场景七）。

### 关于“配置并启用”为什么是三段

当前 `op=flow` 不支持：`${stepN...}` 出现在 path/query、把响应里的对象数组原样注入下一步 body、
在链路中间插入 Agent 计算，也没有条件分支。因此拆成可组合的三段：

1. `camera-add`（仅新点位）：新增点位 + 回读列表，拿到 camera_id；
2. `camera-job-configure`：建任务 + 绑算法 + 回读，拿到 job_id；
3. Agent 只读 `GET /vam/stream/job/check/{job_id}`，抄出 `video_allocations`；
4. `job-enable`：run + 回读。

不要为了“合成一个 flow”去改写引擎或新增工具；这是当前能力边界。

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
