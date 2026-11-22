# CRIP 平台字段字典（W-0 产出）

> 数据来源：① 2026-11-17 全站抓取的接口清单（`apis.csv`，360 条）；② 算法包上传的 `fieldMap`（逆向自算法管理前端，已确证）。
> **置信度只有三级**：`高` = 从代码/抓包里直接读到；`中` = 接口语义可推断但无字段佐证；`待现场确认` = 只知道接口，字段名必须现场核对。
> 写操作若涉及 `待现场确认` 字段，**必须显式带 `acknowledge_unverified=true`**，否则 action 返回 `E_INVALID_PARAMS`。

---

## 一、接口映射表（R1/R2 自动读原值用）

| 对象类型 | 详情/列表接口 | 主键字段 | 写入接口 | 置信度 |
|---|---|---|---|---|
| 算法包（已装） | `GET /am/algorithm/installed/list` | `algorithm_uuid` | `POST /am/algorithm/publish/action`（`{action:"save"}`） | 高 |
| 应用包（已装） | `GET /am/app/installed/list` | `package_uuid` | `PUT /am/application/package/action` | 中 |
| 摄像头 | `GET /usm/camera`、`GET /usm/camera/group` | `camera_id`（待确认） | `POST /usm/camera/add`、`PUT /usm/camera/change`、`DELETE /usm/camera/deletes` | 中 |
| 分析任务（流） | `GET /vam/stream/job/allocations/list` | `job_id`（待确认） | `POST /vam/stream/job/run`、`DELETE /vam/stream/jobs` | 中 |
| 分析任务（图片） | `GET /vam/image/analyze/jobs` | `job_id`（待确认） | `POST /vam/image/analyze/jobs/addAndRun`、`POST /vam/image/analyze/jobs/run`、`POST /vam/image/analyze/jobs/stop` | 中 |
| 算法阈值 | `GET /vam/stream/job/combination/cfg` | `algorithm_id` + `camera_id`（待确认） | 阈值写入接口**未在前端静态代码中定位** | 待现场确认 |

> 表中"待确认"的主键表示：接口能读到数据，但**用哪个字段做唯一标识**需要现场看一次返回体。这与"字段名"是两件事，不要混。

---

## 二、算法包（upload 链路，置信度：高）

算法包上传的元数据映射，来自算法管理前端的 `fieldMap`（逆向确证）：

| 字段 | 类型 | 来源 | 置信度 |
|---|---|---|---|
| `algorithm_id` | string | merge 返回 | 高 |
| `algorithm_uuid` | string | merge 返回 | 高 |
| `publish_uuid` | string | merge 返回 | 高 |
| `name` | string | merge 解析 | 高 |
| `version` | string | merge 解析 | 高 |
| `arch` | string | merge 解析 | 高 |
| `chip_platform` | string | merge 解析 | 高 |

`merge` 返回还包含 `bytes` / `chunks` / `md5` / `skipped` / `merge_status`（T2 摘要的统计来源）。

**写入三步**：分片 `POST /am/algorithm/large_file_upload` → 合并 `POST /am/algorithm/large_file_merge`（或 `/am/algorithm/publish/large_file_merge`）→ 注册 `POST /am/algorithm/publish/action`（`{action:"save"}`，**R2**）。

---

## 三、摄像头（置信度：中）

| 项 | 值 |
|---|---|
| 列表 | `GET /usm/camera` |
| 分组 | `GET /usm/camera/group` |
| 新增 | `POST /usm/camera/add` |
| 修改 | `PUT /usm/camera/change` |
| 删除（批量） | `DELETE /usm/camera/deletes`（**R2**） |
| 导入/导出 | `POST /usm/camera/import`、`POST /usm/camera/export` |

字段级清单（来源：平台前端 bundle 静态代码，括号内为出现次数）：

| 字段 | 类型 | 来源 | 置信度 |
|---|---|---|---|
| `cameraName` / `camera_name` | string | bundle（×223 / ×96） | 高 |
| `group_id` | string | bundle（×98） | 高 |
| `algorithmId` | string | bundle（×128） | 高 |
| `rtsp` | string（URL） | bundle（×13） | 中 |
| `camera_type` | int（枚举） | bundle（×2） | 待现场确认 |

> 新增/修改时**以现场 `GET /usm/camera` 的返回体为准**：上表只证明这些键在前端代码里存在，不证明当前平台版本的必填项与取值域。

---

## 四、分析任务（置信度：中）

| 项 | 值 |
|---|---|
| 流任务分配 | `GET /vam/stream/job/allocations/list`、`POST /vam/stream/job/allocations` |
| 启动 | `POST /vam/stream/job/run`（**R2**：`/job/run` 命中判定表规则 3） |
| 删除 | `DELETE /vam/stream/jobs`（**R2**：DELETE） |
| 图片任务 | `POST /vam/image/analyze/jobs/addAndRun`（**R2**：含 `/run`）、`POST .../run`、`POST .../stop` |
| 任务配置 | `GET /vam/stream/job/combination/cfg`、`GET .../config/camera`、`GET .../config/algorithm` |

字段级清单（来源：前端 bundle）：

| 字段 | 类型 | 来源 | 置信度 |
|---|---|---|---|
| `camera_ids` | array<string> | bundle（×67） | 高 |
| `algorithm_ids` | array<string> | bundle（×60） | 高 |
| `roi` | object（多边形） | bundle（×536） | 高 |
| `schedule` | object | bundle（×328） | 中 |
| `stream_url` | string | bundle（×32） | 中 |
| `job_name` / `jobName` | string | bundle（×11 / ×3） | 中 |

> `roi` 与 `schedule` 的**内部结构**没有静态确证（只知道是对象），写入前必须现场读一次。

---

## 五、算法阈值（置信度：高，接口已实测）

**阈值不是固定字段**：每个任务有「算法 × 摄像头」多条组合，每条各带一份 `threshold_v4`；参数名与数量随算法不同。

| 动作 | 请求 |
|---|---|
| 读当前配置 | `GET /vam/stream/job/combination/configs?job_id=<job_id>&page_size=200` |
| 写回 | `POST /vam/stream/job/combination/configs` |

写回体（`threshold_v4` 是**二次编码的 JSON 字符串**）：

```json
{"job_id": "<job_id>", "fields": ["threshold_v4"],
 "algorithm_ids": [7],
 "threshold_v4": "{\"type\":\"param\",\"name\":\"params\",\"vals\":[...]}"}
```

实测样例（`172.19.11.152:8081`，烟火识别 `algorithm_id=7`，7 个参数）：

| 字段 | 类型 | 来源 | 置信度 |
|---|---|---|---|
| `threshold` | number | bundle（×484） | 高 |
| `iou` | number（0–1） | bundle（×1228） | 高 |
| `degree` | number | bundle（×260）+ `PUT /acm/algorithm/degree` | 高 |
| `confidence` | number（0–1） | bundle（×4） | 待现场确认 |
| `mode_th` | int | `threshold_v4`（实测 2） | 高 |
| `det_th` | float | `threshold_v4`（实测 0.4） | 高 |
| `img_cls_th` | float | `threshold_v4`（实测 0.99） | 高 |
| `min_pixel_th` | int | `threshold_v4`（实测 20） | 高 |
| `iou_th` | float | `threshold_v4`（实测 0.5） | 高 |
| `iou_timeout_th` | int | `threshold_v4`（实测 3600） | 高 |
| `alarm_frames_th` | int | `threshold_v4`（实测 3） | 高 |

> 上表只是**某一次读取的真实值**，不同算法/任务各不相同。改阈值必须**先读当前配置**，不能套用这张表。

### 怎么改（`op=threshold`）

不要用两次 `crip_call`（先读再写）——中间有竞态，而且调用方很难自己拼出合法的 `threshold_v4`。
用 `op=threshold`，它在**一次调用内**完成「读 → 改 → 写 → 回读」：

```
ljb_call(action="crip_call", args={
  "op": "threshold",
  "base_url": "...", "username": "...", "password": "...",
  "job_id": "<job_id>", "algorithm_id": 7,
  "patches": [{"name": "det_th", "vals": [0.5]}],
  "target": "edge", "confirmed": true
})
```

返回 `before`（改前全部参数）、`after`（回读值）、`changed`（改了哪些）、`verified`。

规则：
- `patches` 里出现**当前配置没有的参数名** → 直接拒（不猜、不新增）
- 一次写回作用于该任务下**该算法的全部摄像头组合**
- 回读不一致 → `verified=false`，不回滚

## 六、使用规则（Skill 必须遵守）

1. 写操作前先按第一节的映射表读原值；表里"待确认"的主键，先读列表看清返回结构。
2. 字段置信度为 `待现场确认` 时，**不得直接写**：要么现场核对，要么带 `acknowledge_unverified=true` 并在结果里记录 `unverified_fields`。
3. 上表任何一条与现场实际不符时，**以现场为准**，并把差异补回本文件（不要改代码去迁就猜测）。

---

## 六、实机校正（2026-11-21，172.19.11.152:8081 / 3.14.0 实测）

以下均在真实平台验证过；**与上文冲突时以本节为准**。

### 6.1 摄像头（usm）

| 用途 | 方法与路径 | 关键参数 | 实测 |
|---|---|---|---|
| 分组列表 | `GET /usm/camera/group` | — | 200，返回 `id`、`name`、`group_id`(UUID)、`parent_id` |
| 相机列表 | `GET /usm/camera/list` | `current`、`page_size` | 200；`total=157` |
| 单相机归属 | `GET /usm/camera/get_groups` | `camera_id`(UUID) | 200，返回整数分组 id 数组，如 `[6]` |
| 新增 | `POST /usm/camera/add` | `camera_name`、`name`、`stream_url`、`group_ids`、`camera_types`、`source_id` | 200，返回新 `camera_id` |
| 删除（批量） | `DELETE /usm/camera/deletes` | body `{"camera_ids":["<UUID>"]}` | 200，body=`1` |
| 修改 | `PUT /usm/camera/change` | — | **500（该路由在本版本不可用）** |

要点：

- **`/usm/camera` 与 `/usm/v1/camera` 是两套路由**：`/usm/v1/camera` 的 list 可用，但 `/usm/camera`（无 `/list`）一律 500。
- **`group_ids` 必须传整数分组 id**（如何乃鑫 = `6`），传 UUID 字符串必 500；传 `groups` 会被**静默忽略**，相机落到未分组。
- **`camera_ids` 必须是 UUID 字符串数组**；传整数 `id` 或 `ids` 都 500。
- 列表的 `group_id` 过滤只认整数 id，UUID 会被忽略并返回全量。
- 已存在的流地址无法重复新增：返回 **409 / errorCode `210032010`「重复的流地址」**。

### 6.2 流任务（vam）

| 用途 | 方法与路径 | 关键参数 | 实测 |
|---|---|---|---|
| 任务列表 | `GET /vam/stream/jobs` | `current`、`page_size` | 200，`total=19` |
| 任务对象字段 | — | — | `id, job_id, name, state, work_time_type, work_time, type, turn_camera_quantity, turn_interval, callback, demo_push_enable, demo_video_info, video_file_group_type, video_file_quantity, created_time, updated_time` |
| 分页参数 | — | `current`/`page_size` | `pageNum`/`pageSize` 被忽略并回落 1/20 |

不存在的路由（均返回 **404 / `210014008` 接口路由不存在**）：

- `GET /vam/stream/job/list`
- `GET /vam/v1/stream/jobs`
- `GET /vam/v1/stream/job/allocations/list`
- `GET /vam/stream/jobs/list`

`GET /vam/stream/job/allocations/list` 存在但**空参或常规分页参数下均 500**，不要用它列任务；列任务用 `GET /vam/stream/jobs`。

### 6.3 图片任务（vam）

`GET /vam/image/analyze/jobs` → 200，`total=5`，含运行/停止状态（实测可用）。

### 6.4 crip_call 参数要点

- `op` 必填：`login` / `call` / `threshold` / `batch`（无 `upload` 以外的其它值）。
- 写操作必须 `target`（`edge`/`client`）；R2 需先取 `confirm_token` 再带 token 重发。
- `query` 的值必须是**字符串**（`page_size: "20"`），传数字会被拒。

### 6.5 流任务创建与启用（2026-11-21 二次实测）

**本部署无 `/v1` 段**：`/vam/v1/...` 一律 `210014008`，实际路由是 `/vam/stream/...`。
openAPI 3.14.0 快照里带 `/v1`，与部署不一致，**以实测为准**。

| 用途 | 方法与路径 | 关键参数 | 实测 |
|---|---|---|---|
| 创建任务 | **`POST /vam/stream/jobs`** | `name`、`type`、`work_time_type`、`turn_camera_quantity`、`turn_interval`、`callback`、`video_file_group_type`、`video_file_quantity` | 200，返回 `job_id` |
| 修改任务 | `PUT /vam/stream/jobs` | 同上 + `job_id` | 200 |
| 添加组合 | `POST /vam/stream/job/combinations` | `job_id`、`add_combinations[{camera_id, algorithm_id}]` | 200，返回组合 id |
| 查组合 | `GET /vam/stream/job/combinations` | `job_id` | 200 |
| 就绪检查 | `GET /vam/stream/job/check/{job_id}` | path | 200，`is_ready` |
| 启用 | `POST /vam/stream/job/run` | `job_id`（可带 `video_allocations`/`linkage_allocations`） | **500**（见下） |
| 停止 | `POST /vam/stream/job/stop/{job_id}` | path | 200 |
| 任务状态 | `GET /vam/stream/jobs` | `current`、`page_size` | 200，对象里的 `state`（`stop`/`running`） |

要点：

- **枚举必须是字符串**：`type:"video_analysis"`、`work_time_type:"everyday"`、`video_file_group_type:"auto"|"manual"`、`callback:false`。传整数枚举或空串 `callback` 都 **500**。
- 服务端会覆盖部分入参（实测 `turn_camera_quantity` 落成 8、`turn_interval` 20、`video_file_group_type` 落成 `manual`）。
- `manual` 分组型任务缺少手动分组时，启用前检查报 **`210050021 手动分组为空`**。
- **启用接口实测 500**：`POST /vam/stream/job/run` 带 R2 confirm_token 重放后返回
  `{"errorCode":500,"errorMsg":"服务器错误"}`，作业保持 `stop`；疑似还缺
  `video_allocations{combination_id, engine_name, machine_id}` 等引擎分配信息，
  **尚未验证成功路径**。
- 创建后任务 `state` 初始为 `stop`；`GET /vam/stream/jobs` 的列表分页只认 `current`/`page_size`。
