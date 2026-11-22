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
   body 必带 `fields: ["threshold_v4"]`，不列就静默忽略。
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
