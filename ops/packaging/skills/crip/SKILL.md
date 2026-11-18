---
name: crip
description: /crip CRIP 平台操作：登录客户平台、摸清全站路由与接口、按三档确认执行写操作（配摄像头/建任务/装算法包/调阈值）。当用户输入 /crip、提到"客户平台里有什么 / 平台有哪些接口 / 配个摄像头 / 建个任务 / 装算法包 / 调阈值"时使用。只允许调用 ljb_* 工具。
---

# crip

客户平台的巡检与变更流程：先确认设备与连通性，再决定是扫全站还是查单个接口。全程只用 `ljb_*` 工具，产出结论而不是脚本。

## 工具边界

只允许这 5 个工具，别的一个都不用：

| 工具 | 用途 |
| --- | --- |
| `ljb_devices` | 列出设备 / 按设备码查设备 |
| `ljb_connect` | 建立到设备的会话（私网地址必须走这一步） |
| `ljb_call` | 执行 `crip_call` / `crip_scan` 两个 action |
| `ljb_session` | 查当前会话状态 |
| `ljb_disconnect` | 收尾释放会话 |

`crip_call`、`crip_scan` 是 `ljb_call` 的执行项，**不是新工具**。不要用 `http_request`、`curl` 或 shell 绕过它们去访问平台——绕过去就没有登录态，拿到的菜单是被裁剪过的残缺结果。缺工具就停，不要自行降级。

## 三种操作档位（写之前必须判断）

| 档 | 什么算 | 你要做的 |
| --- | --- | --- |
| **R0** | 所有 `GET` | 直接读，不用确认 |
| **R1** | 可逆写（改摄像头字段、改任务参数、调阈值） | 带 `confirmed=true` 一次调用做完；结果里的 `before`/`verified` 要念给用户 |
| **R2** | 不可逆（删包、删任务、停服务、批量删、装算法包） | 先取 `plan`（含 `impact` 影响面）→ 念给用户 → 用户确认后带 `confirm_token` 再调一次 |

**三条铁律：**

1. **R2 绝不替用户确认**：必须把 `plan.impact` 和 `before` 呈现出来，等用户明确说"确认"。
2. **`verified=false` 必须如实说**：写请求发了但回读不符，action 不回滚——告诉用户实情，别报成功。
3. **标"待现场确认"的字段不许盲写**：要么先读一次看清，要么显式带 `acknowledge_unverified=true` 并告知用户。

被拒时的判读（全都复用 `E_INVALID_PARAMS`，看 message 区分）：

| message 含 | 含义 | 怎么办 |
| --- | --- | --- |
| 「R1 需要确认」 | 缺 `confirmed=true` | 加上重试 |
| 「R2 需要确认」 | 缺 `confirm_token` | 先取 plan |
| 「确认无效」 | token 与参数不符 / 签名不符 | 重新取 plan |
| 「确认已过期」 | 超过 5 分钟 | 重新取 plan |
| 「确认已使用」 | 同一 token 用了第二次 | 重新取 plan |
| 「未验证字段」 | 缺 `acknowledge_unverified` | 先说明，再带上重试 |

## 读操作

- `--op login`：换取登录态（默认不回传 token）
- `--op call --method GET`：转发一次业务 GET
- `crip_scan`：扫全站路由与接口清单（慢，10–20 秒）

## 写操作与 playbook

四个场景的调用顺序在 `references/playbooks.md`：
**配摄像头（R1）· 建/启停任务（R2）· 装算法包（R2，走 `op=upload` 两次调用）· 调阈值（R1，但写入接口未确证，禁止盲写）**

字段与接口映射在 `references/fields.md`：置信度只有「高 / 中 / 待现场确认」三级，**待现场确认的字段不要猜**。

装算法包时 `op=upload` 是**两次调用**：T1 做分片+合并并返回 `plan`，T2 带 `confirm_token` **且原样回传 `merge_result`** 才执行 `save`。

写操作按 R0 / R1 / R2 三档执行：R1 带 `confirmed=true` 直接做，R2 先取 `plan` 再带 `confirm_token` 确认；`POST` / `PUT` / `PATCH` / `DELETE` 必须显式 `target=edge` 或 `target=client`，缺 `target` 返回 `E_INVALID_PARAMS`。

## 两个 action 怎么选

| action | 适用场景 | 代价 |
| --- | --- | --- |
| `crip_scan` | 用户问"平台里有什么 / 有哪些接口"，需要全貌 | 扫全站：约 178 条路由、360 个接口，10–20 秒，慢车道 |
| `crip_call --op call` | 已经知道是哪个接口，只要这一条 | 单次请求，快 |

判断口径：拿不准路径和参数就先 `crip_scan`；已经有明确 method + path 就别扫全站。`crip_scan` 必须已登录，未登录直接 `E_AUTH_UNAUTHORIZED`，不做匿名扫描。

## 四条必须记住的坑

### 1. 设备码可以直接用

**现象**：`ljb_devices` 列表里只回显 `dev-<hex>` 形式的 id，看起来像设备码不存在。
**正确做法**：把设备码原样传进去，`ljb_devices(device_id="XXXX-XXXX-XXXX")` 和 `ljb_connect(device_id=...)` 都认设备码。**列表里没有 ≠ 设备不存在**——列表只是回显不全，别据此判定设备不存在，更别让用户重新提供。

### 2. `last_seen` 不能判离线

**现象**：某设备 `last_seen` 已经 6 小时没更新，看着像掉线，实际 `online=true` 且 `ljb_connect` 能连上。
**正确做法**：判在线只看 `online` 字段。`last_seen` 只用于描述"上次心跳"，不作为离线依据；也不要因为 `last_seen` 旧就跳过连接测试。

### 3. SPA 的 200 不代表路由存在

**现象**：`/app/main-app/任意路径` 都返回同一份 `index.html`，HTTP 200，看起来每个路由都"存在"。
**正确做法**：路由是否存在只能问 `crip_scan`。不要用"GET 返回 200"证明路由有效，也不要拿返回的 HTML 当接口清单。判接口看后端前缀（`/vam`、`/am`、`/cb` 等），判路由看 `crip_scan` 的清单。

### 4. 私网地址 + 无会话会走本机执行

**现象**：目标平台在客户私网，直接调 `crip_call` 却成功了/失败了，返回里 `executed_on=client`，并带 hint 提示先 `ljb_connect`。
**正确做法**：看到 `executed_on=client` + hint，先 `ljb_connect` 建会话再重试；只有 `executed_on=edge` 才说明请求是从客户内网发出的。不要把本机执行的结果当成客户内网的真实连通性结论。

## 凭据

向用户要素材，三样都要：**平台地址、账号、密码**。不猜地址、不试默认口令、不做任何形式的爆破；登录失败只回显失败原因，不复述密码。密码只存在于本次调用的参数里，**不写进任何文档、清单或汇报**，也不要在结论里带上账号。

## 收尾

结论里必须回显 `executed_on`（`client` / `edge`），明确告诉用户这次是在**本机**还是在**客户内网**执行的。有 `ljb_connect` 建的会话就 `ljb_disconnect` 释放。清单类结论要说明是快照还是本次实时扫描的结果。
