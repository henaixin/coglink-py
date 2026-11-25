---
name: crip
description: /crip CRIP 平台操作：登录客户平台、摸清全站路由与接口、按档位执行平台写操作（配摄像头/建流任务/配告警回调/装算法包/调阈值），引擎不生效时用宿主机通道排障。当用户输入 /crip、提到"客户平台里有什么 / 平台有哪些接口 / 配个摄像头 / 建个任务 / 配告警推送 / 装算法包 / 调阈值 / 任务不出告警"时使用。
---

# crip
客户平台的巡检与变更：先确认设备与连通性，再决定扫全站还是查单个接口。
产出结论而不是脚本；**路径与字段只认 `references/fields.md`**。
参考文件索引见 [`references/index.md`](references/index.md)。

## 何时使用 / 何时不用

- 用：用户输入 `/crip`，要登录客户平台、扫接口、配摄像头/任务/告警或调阈值。
- 用：引擎不生效，需要按平台回读 + 引擎指标做二次验证。
- 不用：只查资料用 `/ask`；只做通用远程/串口用 `/remote`；提交经验用 `/sync-data`。
- 不用：绕过登录态用 `curl` / `http_request` 直打平台业务接口。

## 三条铁律（违反任何一条，结论作废）
1. **通道分层**：`crip_call` / `crip_scan` 只负责**带登录态的平台业务接口**；
   宿主机 / 容器 / 端口 / 临时接收端诊断走 `exec` / `ssh_exec` / `tcp_probe`。
   禁止的是"用 `curl` / `http_request` 绕过登录态直打平台业务接口"，
   **不是禁止一切 shell**。看 `127.0.0.1:8123` 这类机器侧状态，必须走宿主通道。
2. **`verified=true` 只证明"库回读一致"，不等于引擎生效**。
   凡引擎参数（阈值、解码参数、抽帧间隔），必须二次验证，二选一：
   - 平台侧 `GET /vam/workflows/nodes/analysis_service_metrics`，看 `inference_output_total_fps` 是否 > 0；
   - 机器侧 `exec` 到宿主机 `curl -s http://127.0.0.1:8123/api/getStatus`，看
     `g_pushToInferenceTotal` / `g_InferenceFinishTotal` 是否随写入变化。
   二次验证不过，只能报"写入成功但引擎未生效"。
3. **写前必读 `references/fields.md`**。路径、字段、枚举、必带参数以它为准，
   不把路径和字段复制到别的文件，也不从记忆里拼 body。

## 工具边界：两条通道，不许混用
| 通道 | 动作 | 用途 | 禁忌 |
|---|---|---|---|
| **平台通道** | `ljb_call` → `crip_call` / `crip_scan` | 一切**带登录态的平台业务 HTTP** | 不许用 `http_request` / `curl` 直打平台 8081 业务接口，绕过去没有会话 |
| **宿主通道** | `exec`、`ssh_exec`、`tcp_probe` | 引擎端口探测、容器/进程日志、临时接收端点、文件落盘 | 不用它改平台业务数据（改数据必须回平台通道） |

判据：**动的是平台库里的业务对象 → 平台通道；看的是机器本身的状态 → 宿主通道。**
设备/会话类工具仍是 `ljb_devices` / `ljb_connect` / `ljb_session` / `ljb_disconnect`。

> 工具名、action 与跨域边界的唯一权威清单：[`_shared/tool-contract.md`](../_shared/tool-contract.md)。

## 三种操作档位
| 档 | 什么算 | 本版本现实 |
|---|---|---|
| **R0** | `GET`，以及**只读 POST 查询**（`/search`、`/list`、`/query`、`/check`、`/test` 结尾） | 只读 POST 仍可能要求 `confirmed=true`，照带即可，别当参数错误 |
| **R1** | 可逆写（改任务参数、绑组合、调阈值、配回调） | 带 `confirmed=true` 一次做完；`before` / `verified` 要念给用户 |
| **R2** | 不可逆（删包、删任务、停服务、批量删、装算法包、建任务、删摄像头） | 先取 `plan`（含 `impact`）→ 念给用户 → 用户确认后带 `confirm_token` 再调 |

**摄像头修改不是 R1**：`PUT /usm/camera/change` 在本版本 **500 不可用**，
改错只能删（R2）后重加。新增前务必先 `GET /usm/camera/list` 确认不存在。

`POST` / `PUT` / `PATCH` / `DELETE` 必须显式 `target=edge` 或 `target=client`，缺 `target` 返回 `E_INVALID_PARAMS`。
确认类拒绝都复用 `E_INVALID_PARAMS`，完整对照见
[`references/troubleshooting.md`](references/troubleshooting.md#确认与拒绝)。

## 读操作
- `--op login`：换取登录态（默认不回传 token）
- `--op call --method GET`：转发一次业务 GET
- `crip_scan`：扫全站路由与接口清单（慢，10–20 秒），未登录直接 `E_AUTH_UNAUTHORIZED`

| action | 适用 | 代价 |
|---|---|---|
| `crip_scan` | 问"平台里有什么 / 有哪些接口"，需要全貌 | 扫全站，慢车道 |
| `crip_call --op call` | 已知 method + path，只要这一条 | 单次请求 |

拿不准路径和参数先 `crip_scan`；已有明确 method + path 就别扫全站。
扫描规模因实例而异，汇报必须写明实例与"本次实时扫描"。

## 写操作与 playbook

调用顺序见 `references/playbooks.md`：

| 场景 | 入口 |
|---|---|
| 配摄像头（新增 R1 / 删除 R2 / 修改不可用） | 场景一 |
| 建流任务并启用（R2，建→绑→check→run 四步） | 场景二 |
| 装算法包（R2，`op=upload` 两次调用） | 场景三 |
| 调引擎阈值（R1 + 引擎二次验证） | 场景四 |
| 配告警回调推送（两套配置 + 绑定 + 验证） | 场景五 |
| 按《AI视频分析算法配置确认表》批量配置并启用 | 场景六 |
| 按算法日志正报/误报调整阈值 | 场景七 |

- 装算法包 `op=upload` 是**两次调用**：T1 分片+合并返回 `plan`；T2 带 `confirm_token` **且原样回传 `merge_result`** 才执行 `save`。
- 建流任务四步里 `run` 必须带 `demo_allocations: []`，`video_allocations` 只能取自 `check` 返回。
- 若 action 已提供 `op=flow`，可将建任务整链（建→绑→check→run）一次取 plan、念一次影响面、一个 token 顺序执行；链路内 fail-fast、不回滚，执行前仍须念 `impact`。
- 自定义多步链路先看 `references/flows.md`：flow 是数据不是引擎（≤8 步、无循环/分支、失败即停不回滚）；模板放 `flows/`，用 `python tools/validate_flows.py` 自检后再发给用户确认。

## 五条必须记住的坑

### 1. 设备码可以直接用
列表只回显 `dev-<hex>`，但 `ljb_devices(device_id="XXXX-XXXX-XXXX")` 与 `ljb_connect` 都认设备码。
**列表里没有 ≠ 设备不存在**，别让用户重新提供。

### 2. `last_seen` 不能判离线
判在线只看 `online` 字段；`last_seen` 只描述上次心跳，旧不代表掉线，也不作为跳过连接测试的理由。

### 3. SPA 的 200 不代表路由存在
`/app/main-app/任意路径` 都回 `index.html` + 200。路由是否存在只问 `crip_scan`；
接口前缀看 `/usm`、`/vam`、`/cb`、`/urp` 等后端段。

### 4. 私网地址 + 无会话会走本机执行
返回 `executed_on=client` + hint 时，结果**不代表客户内网连通性**，先 `ljb_connect` 再重试。

### 5. 部分接口"写库不生效"（假接口）
阈值/解码参数回读是新值、`verified=true`，但引擎计数不动：CAISA 4.0 只认
`/vam/stream/job/combination/caisa_v4/configs`，且 `fields` 必须显式列出字段名，不列就静默忽略。
通用规律：**请求体里有 `fields`，就当"没列出来的字段一定不会写"**。

## 凭据

向用户要素材：**平台地址、账号、密码**。不猜地址、不试默认口令、不做爆破；
登录失败只回显原因，不复述密码。密码不写进任何文档/清单/汇报。

## 收尾

- 结论必须回显 `executed_on`（`client` / `edge`），说明这次在**本机**还是**客户内网**执行。
- 凡做过引擎参数写入，必须给出**两次证据**：平台回读 + 引擎计数/指标；只给回读不算闭环。
- 有会话就 `ljb_disconnect` 释放；清单类结论注明是快照还是本次实时扫描。
- 现象与判定拿不准时查 `references/troubleshooting.md`。
