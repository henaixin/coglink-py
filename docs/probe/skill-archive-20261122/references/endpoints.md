# CRIP 平台端点快照

- 抓取日期：2026-11-17
- 来源：平台 `/mc/install_app_config` + 前端分片
- 规模：23 个子应用、178 条前端路由、360 个后端接口

## 子应用（23）

所有子应用挂在 `/app/<name>/` 下：

```
/app/ai_warehouse_management/
/app/algo_base_library/
/app/algo_info/
/app/algo_log/
/app/algo_log_sls_v2/
/app/algo_params_tool/
/app/algo_store/
/app/blueprint_center/
/app/cascade_v2/
/app/cockpit/
/app/executive_service/
/app/face/
/app/image_analysis/
/app/license_plate_database/
/app/menu_setting/
/app/modal_voice/
/app/open_center/
/app/pil/
/app/push_callback/
/app/system_setting/
/app/universal_video_input/
/app/user_permission/
/app/video_analysis/
```

## 主要网关前缀（12，共 360 条接口）

| 前缀 | 接口数 |
| --- | ---: |
| `/vam` | 59 |
| `/cb` | 49 |
| `/am` | 39 |
| `/usm` | 33 |
| `/cpm` | 24 |
| `/um` | 24 |
| `/slsv2` | 16 |
| `/gq` | 12 |
| `/urp` | 11 |
| `/apa` | 10 |
| `/fl` | 10 |
| `/fo` | 10 |

## 示例路由（5）

| 路由 | 说明 |
| --- | --- |
| `/app/ai_warehouse_management` | 应用入口 |
| `/ai-warehouse-management/algo-detail#/algo_manage_detail/:id` | 算法管理 |
| `/ai-warehouse-management/algo-group#/algo_manage_group` | 算法管理 |
| `/data/inference-output/algo#/alarm-center/output-result/algorithm-log` | 算法日志 |
| `/dispatch/pre-processing/algo-info#/algorithm-dispatch/pre-scheduling/algorithm-list` | 算法列表 |

## 示例接口（5）

| 方法 | 路径 |
| --- | --- |
| GET | `/acm/algorithm/config` |
| PUT | `/acm/algorithm/degree` |
| POST | `/am/algorithm/batch` |
| GET | `/am/algorithm/library/list` |
| GET | `/usm/camera/list` |

## 声明

这是**快照**，平台升级后会过期。需要最新清单时用 `crip_scan` 重新生成，不要拿本文件的数字当实时结论。

本文件的数字来自 2026-11-17 的实抓；与 `crip_scan` 现跑结果不一致时，以现跑为准。

---

## 实机校正（2026-11-21）

| 页面/能力 | 实测接口 |
|---|---|
| 摄像头列表 | `GET /usm/camera/list`（`current`/`page_size`） |
| 摄像头分组 | `GET /usm/camera/group` |
| 摄像头新增 | `POST /usm/camera/add`（`group_ids` 用整数 id） |
| 摄像头删除 | `DELETE /usm/camera/deletes`（`camera_ids` 用 UUID 数组） |
| 流任务列表 | `GET /vam/stream/jobs`（**不是** `/vam/stream/job/allocations/list`） |
| 图片任务列表 | `GET /vam/image/analyze/jobs` |

`/vam/stream/job/allocations/list`、`/vam/stream/job/list` 在本版本不可用于列表（前者 500，后者 404）。
