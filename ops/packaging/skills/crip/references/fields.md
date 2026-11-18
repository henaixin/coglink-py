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

| 平台字段 | 含义 | 来源 |
|---|---|---|
| `algorithm_id` | 平台内部 ID | merge 返回 |
| `algorithm_uuid` | 包 UUID | merge 返回 |
| `publish_uuid` | 发布记录 UUID | merge 返回 |
| `name` | 包名 | merge 解析 |
| `version` | 版本 | merge 解析 |
| `arch` | 架构（如 `x86_64`） | merge 解析 |
| `chip_platform` | 芯片平台 | merge 解析 |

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

**待现场确认的字段**（不要猜，现场看一次 `GET /usm/camera` 的返回体再填）：名称、编码、RTSP/GB28181 地址、分组 ID、经纬度、算法绑定列表。

---

## 四、分析任务（置信度：中）

| 项 | 值 |
|---|---|
| 流任务分配 | `GET /vam/stream/job/allocations/list`、`POST /vam/stream/job/allocations` |
| 启动 | `POST /vam/stream/job/run`（**R2**：`/job/run` 命中判定表规则 3） |
| 删除 | `DELETE /vam/stream/jobs`（**R2**：DELETE） |
| 图片任务 | `POST /vam/image/analyze/jobs/addAndRun`（**R2**：含 `/run`）、`POST .../run`、`POST .../stop` |
| 任务配置 | `GET /vam/stream/job/combination/cfg`、`GET .../config/camera`、`GET .../config/algorithm` |

**待现场确认的字段**：任务名、摄像头与算法的关联字段、ROI 结构、调度参数。

---

## 五、算法阈值（置信度：待现场确认）

- 已知配置读取：`GET /vam/stream/job/combination/cfg`（含相机与算法的组合配置）
- 已知算法侧配置：`GET /acm/algorithm/config`、`PUT /acm/algorithm/degree`
- **阈值写入接口未在静态代码中定位**（前端可能走配置提交接口而非专用阈值接口）

> 结论：**本类业务的"调整阈值"目前只有读接口可确证**。要写入，必须现场抓一次页面操作，拿到真实的 `method + path + body` 后再补进本节。在此之前，Skill 必须要求现场确认，不允许盲写。

---

## 六、使用规则（Skill 必须遵守）

1. 写操作前先按第一节的映射表读原值；表里"待确认"的主键，先读列表看清返回结构。
2. 字段置信度为 `待现场确认` 时，**不得直接写**：要么现场核对，要么带 `acknowledge_unverified=true` 并在结果里记录 `unverified_fields`。
3. 上表任何一条与现场实际不符时，**以现场为准**，并把差异补回本文件（不要改代码去迁就猜测）。
