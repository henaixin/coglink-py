# CRIP 全场景 playbook（v1.1.0）

> 五个端到端场景，每个都写「前置 → 步骤 → 验证 → 失败回退」。
> 步骤后的 `(R1)` / `(R2)` 是档位：R2 必须两阶段确认。

---

## 场景 1：新装一台设备，先看清它

**前置**：拿到设备码 + 本地密码；平台 IP:端口。

| 步 | 做什么 | 命令要点 |
|---|---|---|
| 1 | 确认设备在线 | `ljb_devices(device_id="<设备码>")` 看 `online` |
| 2 | 建会话 | `ljb_connect(device_id="<设备码>", password="<本地密码>")` |
| 3 | 确认通路 | `ljb_call(action="tcp_probe", args={"host":"<平台IP>","port":8081})` |
| 4 | 扫全站 | `ljb_call(action="crip_scan", args={base_url,username,password,"max_files":300})` |

**验证**：scan 返回 `routes ≥ 150`、`apis ≥ 300`、`truncated` 为 true 属正常（预算到顶）、`login_page_error=false`。

**失败回退**：
- 设备不在列表 → 用 `device_id` 直查（列表只显示内部 ID）
- `tcp_probe` 不通 → 客户内网不通，让现场确认网络策略
- scan `E_AUTH_UNAUTHORIZED` → 账号密码错或账号无权

---

## 场景 2：接入一路摄像头

**前置**：场景 1 已完成；已知摄像头 RTSP/GB28181 地址。

| 步 | 做什么 | 档位 |
|---|---|---|
| 1 | 读现有列表（看字段名与必填） | R0 `GET /usm/camera` |
| 2 | 读分组 | R0 `GET /usm/camera/group` |
| 3 | 新增 | R1 `POST /usm/camera/add`，带 `confirmed=true` |
| 4 | 回读确认 | R0 `GET /usm/camera` |

**验证**：结果 `verified=true`，新条目出现在列表里，`camera_online_status` 最终变为在线（可能需要几十秒）。

**失败回退**：
- 字段名不对 → 以第 1 步返回体为准（`fields.md` 里 `camera_type` 等标"待现场确认"）
- 已存在 → `GET /usm/camera/check_cameras_exists` 先查
- 改错 → 用 `PUT /usm/camera/change`（R1）改回，记得带 `before`

---

## 场景 3：建一个分析任务并启动

**前置**：场景 2 完成（有摄像头）；已装算法（场景 5）。

| 步 | 做什么 | 档位 |
|---|---|---|
| 1 | 读可用算法 | R0 `GET /vam/stream/job/combination/config/algorithm?job_id=` |
| 2 | 建任务 | **R2** `POST /vam/image/analyze/jobs/addAndRun`（两阶段） |
| 3 | 启动/绑定 | **R2** `POST /vam/stream/job/run` |
| 4 | 回读状态 | R0 `GET /vam/stream/job/allocations/list` |

**验证**：任务 `state` 为运行；`get jobs` 里能看到 `job_id`；一段时间后有告警产生。

**注意**：第 2、3 步都是 R2——**分别**取 plan、分别确认。不要用 `op=batch` 做这两步（批量只允许 R0/R1）。

**失败回退**：
- 启动失败 → 看该任务是否缺录像/取流地址
- 抢不到资源 → 检查摄像头是否已被别的任务占用

---

## 场景 4：调阈值，压住误报

**前置**：任务在跑，有误报。

| 步 | 做什么 | 档位 |
|---|---|---|
| 1 | 读当前阈值 | R0 `GET /vam/stream/job/combination/configs?job_id=` |
| 2 | 确认要改哪个参数 | 看第 1 步返回的 `threshold_v4` 里的 `name` |
| 3 | 改 | R1 `op=threshold`（一次调用内读改写） |
| 4 | 回读 | 结果里的 `after` + 独立 GET 确认 |

**验证**：`verified=true`、`changed` 只含点名的参数；观察误报是否下降。

**失败回退**：
- 「阈值中不存在参数 X」→ 参数名错，先读第 1 步
- 改完更差 → 用原值再调一次（`patches` 填 `before` 里的值）

---

## 场景 5：装算法包

**前置**：拿到包文件；已确认架构（`arch`/`chip_platform`）。

| 步 | 做什么 | 档位 |
|---|---|---|
| 1 | T1：分片+合并 | `op=upload`（自动执行 ①②），返回 plan + token |
| 2 | 看影响面 | `plan.impact` + `plan.before`（当前已装版本） |
| 3 | T2：确认安装 | **R2** 带 `confirm_token` + **原样回传 `merge_result`** |
| 4 | 回读 | 已装清单里出现新版本 |

**验证**：`verified=true`、已装版本号正确、`merge_status` 正常。

**失败回退**：
- 「确认无效」→ `merge_result` 被改过，重取 plan
- 分片超时 → 支持续传，重跑会跳过已传片
- 装错版本 → 重新装旧版本（又是一次 R2）

---

## 通用：什么时候用 `op=batch`

只适合**一串 R0/R1**，例如「改 5 个摄像头的同名参数」。

```
{"op":"batch","target":"edge","confirmed":true,
 "items":[{"op":"call",...}, {"op":"call",...}]}
```

- **R2 一律拒绝**（会明确报"批量不允许 R2"）
- **顺序执行**，任一条失败即停（fail-fast），结果里 `items[].index` 告诉你停在哪
- 最多 20 条
