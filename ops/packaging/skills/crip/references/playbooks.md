# CRIP 操作 playbook

> 路径与字段一律查 `fields.md`，本文只写**顺序与判读**。
> 档位：R1 带 `confirmed=true`；R2 先 `plan` → 念 `impact` → 用户确认 → `confirm_token`。

## 场景一：配摄像头

### 新增（R1）

1. 读分组 `GET /usm/camera/group` → 取**整数** `id`。
2. 读列表 `GET /usm/camera/list?current=1&page_size=200` → 按 `stream_url` 查重。
   已存在就停，别硬加（409 `210032010` 只能先删再建）。
3. 写 `POST /usm/camera/add`，`group_ids` 用整数 id；`camera_types` 别写成 `camera_type`。
4. 回读列表确认 `camera_id`（UUID）与分组落位。落"未分组"通常是 `group_ids` 传错了键名。

### 删除（R2）

取 plan → 确认 `camera_ids` 是 **UUID 字符串** → 执行 → 回读列表确认消失。

### 修改

**本版本没有可用的修改接口**（`PUT /usm/camera/change` 500）。
要改只能 R2 删除 + 重新新增；执行前必须告诉用户"这是删了重建，`camera_id` 会变"。

---

## 场景二：建流任务并启用（R2，四步，每步回读）

整链是 **建 → 绑 → check → run**，不是图片任务接口。

| 步 | 动作 | 档 | 回读什么 |
|---|---|---|---|
| ① | `GET /vam/stream/jobs?current=1&page_size=50` | R0 | 现有任务命名与字段，避免重名 |
| ② | `POST /vam/stream/jobs` | R2 | 新 `job_id`；枚举必须是字符串 |
| ③ | `POST /vam/stream/job/combinations` | R1 | `add_combinations` 是否落在该 job 上 |
| ④ | `GET /vam/stream/job/check/{job_id}` | R0 | `is_ready=true`，并记下 `combination_id` / `engine_name` / `machine_id` / `node_name` |
| ⑤ | `POST /vam/stream/job/run` | R2 | 必须带 `demo_allocations: []`；`video_allocations` 抄第④步返回 |
| ⑥ | `GET /vam/stream/jobs` | R0 | `state=run` |

停止：`POST /vam/stream/job/stop/{job_id}`，job_id 走 path，body 留空。

失败判读（**先分环境、再分参数**）：

- 500 且 `/vam/node/engines` 为空 / `nodes_with_engines.engines=[]` → **环境无引擎**，
  不是参数问题。换机器或让现场起引擎，别反复改 body。
- 400 提示 `demo_allocations` 类型不符 → 补 `[]`。
- 500 且枚举传了整数/空串 → 改字符串枚举。
- 405 → 路由不存在（如 `/{id}` 的 PUT），换集合级接口。
- `is_ready=false` → 不要强行 run，先看 check 里的缺失项。

> `op=flow` 可用时，②③④⑤ 可一次取 plan、念一次 `impact`、一个 token 顺序执行；
> 链路 fail-fast、不回滚，执行前仍须把每一步的影响讲清楚。不可用时人工逐步串，每步单独取 token。

---

## 场景三：装算法包（R2，两次调用）

1. T1：`op=upload` 分片 + 合并，返回 `plan`（含 `impact`）。
2. 念 `impact`（覆盖哪些算法、是否需要停任务），等用户确认。
3. T2：带 `confirm_token`，**原样回传 `merge_result`**，执行 `save`。
4. 回读算法列表确认版本号变化；需要时 stop + run 任务让引擎重新加载。

`merge_result` 不原样回传会被拒；不要自己重算或裁剪。

---

## 场景四：调引擎阈值（R1，有"假成功"陷阱）

> 多组合/多算法批量调阈值时，先把每个组合的参数与规则固化成 flow 模板
> （`flows/_template.json`，说明见 `references/flows.md`），再按组合取 plan 执行；
> 不要用一个 flow 循环改 N 个组合（flow 不支持循环，最多 8 步）。

1. 读 `GET /vam/stream/job/combination/configs?job_id=&page_size=200`
   → 定位目标 `algorithm_id`，解析 `threshold_v4`（二次编码 JSON 字符串）。
2. 写 `POST /vam/stream/job/combination/**caisa_v4**/configs`
   body 必带 `fields: ["threshold_v4"]`，不列就静默忽略；**定位用复数**
   `algorithm_ids: [id]` + `combination_ids: [uuid]`。传单数 `algorithm_id` 实测被忽略：
   200 但把该 job 下所有组合写成同一份阈值（2026-11-23 B 实测，已恢复）。
3. 平台回读：同①，确认值已变。
4. **引擎回读（必做）**：`exec` 宿主机 `curl -s http://127.0.0.1:8123/api/getStatus`，
   看 `g_pushToInferenceTotal` / `g_InferenceFinishTotal` 是否随之变化；
   或 `GET /vam/workflows/nodes/analysis_service_metrics` 看输出 fps。
5. 回读对、引擎不动 → 报"写入成功但引擎未生效"，**不许报成功**。

注意：

- 用非 `caisa_v4` 的 `/configs` 是 100% 假成功。
- 阈值为 0 也不出告警时，先看 `push` 是否为 0；**push=0 是算法没跑，与阈值无关**。
- 同机位换个已知能跑的算法对照（如安全帽 28）：A 有 push、B 为 0 → B 的算法包与引擎不兼容，
  与阈值/解码/流/回调全都无关，让现场重装或升级该算法包。

---

## 场景五：配告警回调推送（R1 配置 + R1 绑定）

**先分清两套**（详见 `fields.md` 第三章）：

| 套 | 端点 | 推什么 | 绑任务 |
|---|---|---|---|
| 事件日志 | `/cb/alarm/event/callback/config` | 事件流水 | 不绑，全局 |
| **结果推送** | `/urp/callback/config` + `/urp/callback/map_job` | 告警结果/图片/视频 | **必须绑** |

客户说"任务跑了但收不到告警" → 先查第二套有没有配、有没有绑。

1. 建结果回调 `POST /urp/callback/config`
   （`name`/`url`/`pic_push_type`/`video_push_type`/`pic_oss_id`/`video_oss_id`/`version`）→ 拿 `callback_id`。
2. 绑任务 `POST /urp/callback/map_job`
   （`job_type:"video"`、`analysis_job_id`、`callback_id`、`interval`、`push_alarm_video_clip`）。
3. 回读 `GET /urp/callback/map_job?analysis_job_id=&job_type=video`
   —— 两个参数都必填；确认 `config.jobs` 含该 job。
4. 顺序：**先建点位 → 再配回调并绑定 → 最后 stop + run 重启任务**。
   先启后绑可能不生效。
5. 验证推送：
   - 接收端用 `exec` / `ssh_exec` 起临时 HTTP 服务（如 8099）落 `push.log`；
   - `POST /cb/alarm/event/callback/config/test` 返回 `{"code":1,"msg":"not send request"}`
     **不代表没推**，A 2026-11-22 实测同刻接收端已收到包；
   - 结论只看**接收端日志**，不看返回码；
   - 跨段可达先用 `tcp_probe` 验一次（如 12.82 → 11.152:8099）。

---

## 场景六：按《AI视频分析算法配置确认表》批量配置并启用

适用：客户给一张确认表（列：点位名称、IP/账号/密码、品牌、通道号、算法列），
算法列有 `1` 表示该点位启用该算法。**表是输入，不是一个 flow 的 body**。

> 表里的摄像头账号/密码只用于构造 `stream_url`，**不要写进 flow 模板、不要回显、不要写日志**。
> 优先用平台代理流或现场确认的 RTSP 模板；不要猜 RTSP 路径。若确认表只给 IP/账号，
> 先向现场确认取流 URL 规则，否则停。

### 6.1 表头 → 算法 id

| 表头 | 算法 id |
|---|---|
| 21火焰 | 21 |
| 20烟雾 | 20 |
| 120打电话 | 120 |
| 94工作帽 | 94 |
| 107口罩 | 107 |
| 135静电球 | 135 |
| 163挂网 | 163 |
| 9抽烟 | 9 |

一格里是 `1` → 该点位启用该算法；空白 → 不启用。

### 6.2 每轮前置（只读，先做）

1. `GET /usm/camera/group` → 取整数 `id`（不是 UUID）。
2. `GET /usm/camera/list?current=1&page_size=200` → 按 `stream_url` 查重；已存在则记下 `camera_id`，不要重复新增。
3. `GET /vam/node/nodes_with_engines` → 至少一个 CAISA 已用路数 < 16；没有引擎就停，别建任务。
4. `GET /vam/stream/jobs?current=1&page_size=50` → 任务名查重，建议 `AI-<点位>-<日期>`。

### 6.3 每个点位（按表逐行，一行一轮）

1. 点位是新的 → 用 `flows/camera-add.json` 新增点位；跑完 `GET /usm/camera/list` 拿到
   该点位的 `camera_id`（UUID）。点位已存在 → 跳过本步，直接用列表里的 `camera_id`。
2. 组装 `add_combinations`：`[{"camera_id":"<camera_id>","algorithm_id":21}, ...]`，
   算法 id 来自 6.1；**一个点位一个任务**，失败只影响这一个点位。
3. 用 `flows/camera-job-configure.json` 建任务 + 绑算法 + 回读。
   模板第 2 步的 `job_id` 取自 `${step1.data.job_id}`；首次用前先只读确认建任务回包形状，
   若 `job_id` 在顶层，把它改成 `${step1.job_id}`。不要凭记忆写死。
4. 从 `GET /vam/stream/jobs` 找到新任务的 `job_id`（不要从记忆里拿）。
5. 只读 `GET /vam/stream/job/check/{job_id}`：`is_ready` 必须为 true；把
   `video_allocations` 里的 `combination_id/camera_id/engine_name/machine_id/node_name/algorithm_id`
   **原样**抄成 run 的数组，不要自己拼。
6. 用 `flows/job-enable.json` 执行 run + 回读；再按 `SKILL.md` 铁律 2 看引擎计数/输出 fps。
7. 每个点位都记录：`camera_id`、`job_id`、算法 id、check 的 `is_ready`、run 后 `state`。

> flow 最多 8 步、不能循环。21 行就是 21 轮，不要把所有点位塞进一个 flow；
> 也不要把“新增点位/建任务/check/run”硬合成一条链——check 需要 path 里的 `job_id`，
> run 需要 check 的 allocations，当前 `op=flow` 跨不过去。

---

## 场景七：按算法日志的正报/误报调整阈值

> 日志读取、分页、聚合、阈值计算都在 **Agent 只读侧**完成；`flows/threshold-adjust.json`
> 只负责最后确定的“读 → 写 → 回读”。

### 7.1 读日志（只读，先确认字段）

官方 3.14 文档给的是 `POST /cb/v1/log/search`；本部署是否带 `/v1` 需先做一次只读确认
（`fields.md` 只收录实测路径，未收录的先只读验证）。请求体关键字段：

```json
{
  "start_date": "2026-11-01 00:00:00",
  "end_date": "2026-11-22 23:59:59",
  "degree": 1,
  "current": 1,
  "page_size": 200,
  "log_type": "video"
}
```

- `degree`：**1 = 正确报警，2 = 错误报警**（0 = 未归档）。用 1 和 2 各拉一遍。
- `archived` 是“是否已归档”，不是正/误报；不要把 `archived` 当标签用。
- 分页：`current` 递增到 `total` 覆盖完；不要只取第一页就下结论。
- 返回里按 `camera_uuid` / `analysis_job_uuid` / `algorithm_id` 聚合；字段名以真实回包为准。

### 7.2 算新阈值（确定性规则，不许模型即兴）

先定最小样本量，再定方向与步长，示例（可按客户策略改，但必须写清楚）：

| 条件 | 动作 |
|---|---|
| 样本 < 50 | 不改，标“样本不足” |
| 误报率 > 30% | 阈值 +0.05，上限 0.95 |
| 误报率 < 5% 且正报率 > 80% | 阈值 −0.02，下限 0.30 |
| 其他 | 不改 |

- 先解析当前 `threshold_v4`（二次编码 JSON 字符串），只改目标子字段，**其他键原样保留**。
- 一次写回作用于该算法下**全部摄像头组合**；按 `algorithm_id` 一次一个，不要批量混写。
- 生成对照表给用户确认：点位/算法/原值/新值/依据/样本数；确认后再执行。

### 7.3 写入与验证

1. `GET /vam/stream/job/combination/configs?job_id=&page_size=200` 读当前值并留回滚值。
2. `flows/threshold-adjust.json`：`algorithm_id` + `combination_id` + 新 `threshold_v4` 字符串（写回按组合精确定位）。
3. 回读同一接口，确认值变且其他键未丢。
4. **引擎二次验证**：`GET /vam/workflows/nodes/analysis_service_metrics` 看输出 fps，或
   `exec` 宿主机 `curl -s http://127.0.0.1:8123/api/getStatus` 看 `g_pushToInferenceTotal` /
   `g_InferenceFinishTotal` 是否变化。
5. 引擎不动 → 报“写入成功但引擎未生效”；需要时 stop + run 让引擎重载，再验证一次。
