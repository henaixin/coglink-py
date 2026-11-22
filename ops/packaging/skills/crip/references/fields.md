# CRIP 字段与端点（单一事实源 · 实测版）

> **本文件是路径与字段的唯一出处。** 其它文件不许复制接口明细，只引用本章号。
> 只收录**实测通过**的路径；没实测的进第五章"未验证"，禁止用于写。
> 与外部 openAPI 文档冲突时以本目录为准。
>
> **每条实测都标注 [实例 + 日期]。** 实测环境：
> - **A** = 172.19.11.152:8081（CRIP 3.15.5，**无引擎**，仅作点位/回调宿主）
> - **B** = 172.19.12.82:8081（CRIP 3.15.5，**有引擎** CAISA:0 / CAISA:1）
> - 日期统一 2026-11-22。
>
> **每实例可能不同**：路由数、引擎、算法包版本都可能不一样。写之前先 `crip_scan`
> 或先做一次只读确认，别把 A 的结论直接搬到 B。

---

## 一、摄像头 usm

| 用途 | 方法与路径 | 关键参数 | 实测 |
|---|---|---|---|
| 分组 | `GET /usm/camera/group` | — | A 2026-11-22：返回整数 `id`（如 6）+ UUID `group_id` |
| 列表 | `GET /usm/camera/list` | `current`、`page_size` | A/B 2026-11-22 ✅；**`GET /usm/camera` 一律 500** |
| 新增 | `POST /usm/camera/add` | `camera_name`、`name`、`stream_url`、`group_ids`、`camera_types`、`source_id` | A/B 2026-11-22 ✅ |
| 删除 | `DELETE /usm/camera/deletes` | `camera_ids`：**UUID 字符串数组** | A 2026-11-22 ✅（R2） |
| 修改 | `PUT /usm/camera/change` | — | A 2026-11-22 ❌ **500，本版本不可用** |

> 前缀说明：`/usm/camera/list` 与 `/usm/v1/camera/list` 两种前缀实测均可用，以现场为准；本文示例用无 `/v1` 形式。

要点：

- `group_ids` 必须是**整数分组 id**（来自 `GET /usm/camera/group` 的 `id`）。
  传 UUID 字符串 → 500；传 `groups` → 被**静默忽略**，相机落到"未分组"。
- `camera_ids` 相反，必须是 **UUID 字符串**（列表里的 `camera_id`），不是整数 id。
- 同一 `stream_url` 重复新增 → **409 / `210032010` 重复流地址**，只能先 R2 删除再新增。
- `camera_type` 这个字段名不存在，实测是 `camera_types`。
- 因为修改接口 500，**摄像头配置事实不可逆**：新增前先 `GET /usm/camera/list` 查重。

---

## 二、流任务 vam

| 用途 | 方法与路径 | 关键参数 | 实测 |
|---|---|---|---|
| 列表 | `GET /vam/stream/jobs` | `current`、`page_size`（`pageNum` 被忽略） | B 2026-11-22 ✅ |
| 创建 | `POST /vam/stream/jobs` | 见下方枚举 | B 2026-11-22 ✅ |
| 绑组合 | `POST /vam/stream/job/combinations` | `add_combinations: [{camera_id, algorithm_id}]` | B 2026-11-22 ✅（R1） |
| 就绪检查 | `GET /vam/stream/job/check/{job_id}` | path 参数；返回 `is_ready` + 引擎分配建议 | B 2026-11-22 ✅ |
| 启动 | `POST /vam/stream/job/run` | `job_id`、**`demo_allocations: []`**、`video_allocations[]` | B 2026-11-22 ✅（R2 档） |
| 停止 | `POST /vam/stream/job/stop/{job_id}` | **job_id 走 path**，body 留空 | B 2026-11-22 ✅ |
| 修改 | `PUT /vam/stream/jobs` | 集合级；`/{id}` 的 PUT 是 **405** | B 2026-11-22 ✅ |

### 创建 body 的枚举（必须字符串）

```json
{
  "name": "<name>",            // 实测字段是 name；写 job_name 会 400/500（2026-11-22 B 实测）
  "type": "video_analysis",
  "work_time_type": "everyday",
  "video_file_group_type": "auto",
  "callback": false
}
```

- `type` / `work_time_type` / `video_file_group_type` / `callback` 全部**按字符串枚举**传；
  传整数或空串 → 500。
- `video_file_group_type` 取 `"auto"` 或 `"manual"`；`callback` 传 `false`（服务端可能强制覆盖，
  回读不一致属正常，不算失败）。

### 启动 body（最小可用，实测通过）

先 `GET /vam/stream/job/check/{job_id}`，把返回里的
`combination_id` / `engine_name` / `machine_id` / `node_name` **原样抄进** `video_allocations`：

```json
{
  "job_id": "<job_id>",
  "demo_allocations": [],
  "linkage_allocations": [],
  "video_allocations": [
    {
      "algorithm_id": 7,
      "camera_id": "<uuid>",
      "combination_id": "<取自 check>",
      "engine_name": "<取自 check>",
      "machine_id": "<取自 check>",
      "node_name": "<取自 check>"
    }
  ]
}
```

缺 `demo_allocations: []` 必失败；`video_allocations` 自己编的值会 500。

### 停止

`POST /vam/stream/job/stop/{job_id}`，job_id 在 path。
**带 body 的 `/vam/stream/job/stop` 是 404**，别混。

---

## 三、告警回调（两套，配错等于没配）

平台有**两套互不相干**的回调。客户说"任务在跑但收不到告警"，九成是只配了第一套。

| 套 | 端点 | 推什么 | 是否绑任务 |
|---|---|---|---|
| 事件日志 | `POST /cb/alarm/event/callback/config` | 事件流水（与任务无关） | 不绑，全局 |
| **结果推送** | `POST /urp/callback/config` + `POST /urp/callback/map_job` | 告警结果 / 图片 / 视频 | **必须 map_job 绑定** |

### 3.1 事件回调（`/cb/...`）

- 配置：`POST /cb/alarm/event/callback/config` → 返回 callback id（A 2026-11-22：`fd9be6…`）。
- 测试：`POST /cb/alarm/event/callback/config/test`。
  **返回 `{"code":1,"msg":"not send request"}` 不可信**——A 2026-11-22 实测同一时刻接收端已收到
  go-resty POST。判断推送成功只看**接收端日志**。

### 3.2 结果回调（`/urp/...`）

1. 建回调 `POST /urp/callback/config`
   body：`name`、`url`、`pic_push_type`、`video_push_type`、`pic_oss_id`、`video_oss_id`、`version`（**只接受 3**；传 1 被拒，2026-11-22 实测）
   → 拿 `callback_id`（B 2026-11-22：`093a4f…`）。
2. 绑任务 `POST /urp/callback/map_job`
   `{ job_type: "video", analysis_job_id, callback_id, interval, push_alarm_video_clip }`
3. 回读 `GET /urp/callback/map_job?analysis_job_id=&job_type=video`
   —— **两个查询参数都必填**，缺一个 400；看 `config.jobs` 是否已含该 job。

顺序：先建点位 → 再配回调并绑定 → 最后 stop + run 重启任务。
先启任务后绑回调，绑定可能不生效。

---

## 四、算法阈值

| 用途 | 方法与路径 | 关键参数 | 实测 |
|---|---|---|---|
| 读 | `GET /vam/stream/job/combination/configs` | `job_id`、`page_size=200` | B 2026-11-22 ✅ |
| 写（CAISA 4.0 唯一生效） | `POST /vam/stream/job/combination/caisa_v4/configs` | **`fields: ["threshold_v4"]` 必须显式**；用 `algorithm_ids:[…]` + `combination_ids:[…]` 定位 | B 2026-11-22 ✅；**`algorithm_id` 单数会被静默忽略（200 但写全部组合）** |
| 写（只写库） | `POST /vam/stream/job/combination/configs` | — | B 2026-11-22 ⚠️ 200 但引擎不认 |

- `threshold_v4` 在读取结果里是**二次编码的 JSON 字符串**，改前先解析、改后按原编码写回。
- 不列 `fields` → 字段被**静默忽略**（200、无报错、值不变）。
- **写的定位键是复数**：`algorithm_ids: [id]` / `combination_ids: [uuid]`。传单数 `algorithm_id`
  在 3.15.5 实测被忽略：接口 200，但把该 job 下**所有**组合写成同一份 threshold_v4
  （2026-11-23 B 实测，已恢复）。
- `/configs` 的 200 + 回读一致是**假成功**：读和写打同一端点，回读只是刚写进库的值。
- 一次写回作用于该算法下**全部摄像头组合**，写前确认 `algorithm_id`。
- `try_only_decode_idr: true` 会让 inFps 掉到 0.4；改 `false` 时必须把它列进 `fields`。

---

## 五、未验证（禁止用于写）

| 路径 / 事项 | 状态 | 说明 |
|---|---|---|
| `PUT /usm/camera/change` | 500 | 本版本不可用 |
| `GET /vam/stream/job/allocations/list` | 未确证 | 旧文档残留，改用 `check` 返回 |
| `POST /vam/stream/job/stop`（无 path、带 body） | 404 | 只能用 path 形式 |
| `PUT /vam/stream/jobs/{id}` | 405 | 改用集合 `PUT /vam/stream/jobs` |
| `enableStatus`（含 `alarm_event_enable`） | 只有 GET，POST/PUT 405 | 无 API，只能走 UI |
| 算法包与引擎的兼容性 | 未定性 | 只能证明"不推理"，不能证明原因 |

写任何第五章里的路径 = 未授权行为；先只读验证，或明确告诉用户"此项无接口/不可用"。

---

## 七、执行陷阱（2026-11-22 实测补充）

| 陷阱 | 说明 |
|---|---|
| 相机列表默认分页 | `GET /usm/camera/list` 不带参数只回 **10 条**；必须 `current=1&page_size=200`，否则会误判"点位不存在" |
| 建任务字段名 | 是 **`name`**，不是 `job_name`（写错返回 400 `field "name" is not set` 或 500） |
| 轮巡参数被覆盖 | 送 `turn_camera_quantity:2 / turn_interval:1 / auto`，回读变 `8 / 20 / manual`；要指定需另调 `PUT /vam/stream/jobs` |
| `confirm_token` 位置 | 在返回体的 **`data.confirm_token`**，不是顶层；只用于 R2，首次带 `confirmed=true` 只回 plan |
| `stop/{job_id}` 的 body | 必须是 dict，传 `""` 报错；用 `{}` |
| 回调 `version` | 只接受 **3** |
| 推送返回码 | `{"code":1,"msg":"not send request"}` 不可信；以接收端日志为唯一判据 |
| 建任务风险级 | `POST /vam/stream/jobs` 是**写**（R1），不要当只读 POST；已在 1.3.0 修正 |
