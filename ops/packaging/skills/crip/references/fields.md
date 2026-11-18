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

## 五、算法阈值（置信度：待现场确认）

- 已知配置读取：`GET /vam/stream/job/combination/cfg`（含相机与算法的组合配置）
- 已知算法侧配置：`GET /acm/algorithm/config`、`PUT /acm/algorithm/degree`
- **阈值写入接口未在静态代码中定位**（前端可能走配置提交接口而非专用阈值接口）

字段级清单（来源：前端 bundle）：

| 字段 | 类型 | 来源 | 置信度 |
|---|---|---|---|
| `threshold` | number | bundle（×484） | 高 |
| `iou` | number（0–1） | bundle（×1228） | 高 |
| `degree` | number | bundle（×260）+ 接口 `PUT /acm/algorithm/degree` | 高 |
| `confidence` | number（0–1） | bundle（×4） | 待现场确认 |

> 结论：**字段名可确证，写入接口只有 `PUT /acm/algorithm/degree` 一条是明确的**（按算法维度调"度"）；`threshold`/`iou`/`confidence` 走哪个接口（配置提交？任务参数？）**仍未确证**。
> 要写入，必须现场抓一次页面操作拿到真实的 `method + path + body`。在此之前，Skill 必须要求现场确认，不允许盲写。

---

## 六、使用规则（Skill 必须遵守）

1. 写操作前先按第一节的映射表读原值；表里"待确认"的主键，先读列表看清返回结构。
2. 字段置信度为 `待现场确认` 时，**不得直接写**：要么现场核对，要么带 `acknowledge_unverified=true` 并在结果里记录 `unverified_fields`。
3. 上表任何一条与现场实际不符时，**以现场为准**，并把差异补回本文件（不要改代码去迁就猜测）。
