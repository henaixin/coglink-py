# CRIP 典型场景（怎么问、怎么走）

> 路径与字段查 `fields.md`；详细步骤查 `playbooks.md`。本文只做场景索引与判读要点。

## 场景 1：先摸清平台

1. `ljb_devices` 找设备 → `ljb_connect` 建会话。
2. `crip_scan` 扫全站（10–20 秒，`max_files: 300`）。
3. 看 `executed_on`：必须是 `edge`，`client` 的结论无效。
4. `truncated=true` 是预算到顶的**正常现象**，结论里要标注"本次扫描已截断"。

平台规模因实例而异（A 178 route / 360 api，B 186 route / 305 api，2026-11-22），
汇报必须写实例 + "本次实时扫描"，不能引用别的实例的旧数字。

## 场景 2：加一个摄像头

`GET /usm/camera/group` → `GET /usm/camera/list` 查重 → `POST /usm/camera/add`（`group_ids` 整数）→ 回读。
判读：409 `210032010` = 流地址重复；落"未分组" = 分组键名传错。
**本版本 `PUT /usm/camera/change` 500**，改错只能删（R2）后重加——所以新增前必须先查重。

## 场景 3：建一个流任务

**旧版本这里写的图片任务接口是错的**（`POST /vam/image/analyze/jobs/addAndRun` 是图片分析，不是流任务）。

正确链路见 `playbooks.md` 场景二：

```
建 POST /vam/stream/jobs → 绑 POST /vam/stream/job/combinations
→ check GET /vam/stream/job/check/{job_id} → run POST /vam/stream/job/run
```

四个硬点：枚举必须字符串、`run` 必带 `demo_allocations: []`、
`video_allocations` 取自 check、停止时 job_id 走 path。

## 场景 4：调阈值

见 `playbooks.md` 场景四。要点：写 `caisa_v4/configs`、显式 `fields`、**必须做引擎二次验证**。
`verified=true` 只代表库回读一致。

## 场景 5：装算法包

见 `playbooks.md` 场景三（`op=upload` 两次调用，T2 原样回传 `merge_result`）。

## 场景 6：配告警推送

见 `playbooks.md` 场景五。要点：两套回调别配混，结果推送必须 `map_job` 绑定，
测试接口返回码不可信，只看接收端日志。

## 场景 7：任务在跑但不出告警（排障顺序，别跳步）

按顺序排除，每步都有明确的"是/否"出口：

| # | 检查 | 命令 / 接口 | 否 → 怎么办 |
|---|---|---|---|
| 1 | 任务在线？ | `GET /vam/stream/jobs` → `state=run` | 先解决任务状态，别往下查 |
| 2 | 引擎有分配？ | `GET /vam/stream/job/check/{job_id}`、`nodes_with_engines` | 环境无引擎，换机器（A 实例就是这样） |
| 3 | 帧进推理了吗？ | `exec` 宿主机 `curl 127.0.0.1:8123/api/getStatus` 看 `g_pushToInferenceTotal` | **=0 → 算法没跑，跳到第 5 步，别再调阈值** |
| 4 | 推理有输出吗？ | 同上看 `g_InferenceFinishTotal` / 输出 fps | =0 → 解码问题，查 `try_only_decode_idr` 是否 true |
| 5 | 算法与引擎匹配？ | 同机位换已知能跑的算法（安全帽 28）对照 | A 有 push、B 为 0 → B 算法包不兼容，与阈值/解码/流/回调无关 |
| 6 | 回调配了吗？ | `GET /urp/callback/map_job?analysis_job_id=&job_type=video` | 空 → 回场景 6 配 |
| 7 | 回调通吗？ | 接收端日志有没有 POST 进来；`tcp_probe` 验可达 | 不通 → 查网络/端口，不是平台问题 |

排障时具体症状对照查 `troubleshooting.md`。
