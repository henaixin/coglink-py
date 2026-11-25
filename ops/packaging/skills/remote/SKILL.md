---
name: remote
description: /remote 远程运维入口：发现设备、建立会话、选择七个 action（tcp_probe / exec / ssh_exec / http_request / crip_scan / crip_call / serial_exec）之一执行，并按安全边界收尾。当用户输入 /remote、提到"远程运维 / 远程排查 / 客户内网 / 异地设备 / 连上那台设备"时使用。只允许调用 ljb_* 工具，不查知识库、不做同步。
---

# /remote 远程运维工作流

```text
/remote 客户内网 192.168.11.88 的 CRIP 平台无法产生报警，设备码 dev-01JXXXX，本地密码 483920
```

## 何时使用 / 何时不用

- 用：用户明确 `/remote`，或要求连接异地设备、客户内网设备做排查与操作。
- 用：已知设备码，需要建立会话并在被控端或内网主机上执行动作。
- 不用：需要查知识库用 `/ask`；需要提交经验用 `/sync-data`；跨域编排用 `/coglink`。
- 不用：没有设备码、凭据或明确目标时硬连；缺什么先问用户。

## 工具与 action 边界（硬约束）

允许：`ljb_devices` `ljb_connect` `ljb_call` `ljb_session` `ljb_disconnect`

禁止：一切 `kb_*`（知识库）与 `sync_*`（同步）。需要查资料时提示用 `/ask`，需要沉淀时提示用
`/sync-data`。

`ljb_call` 的 action 只有 7 个：`tcp_probe`、`exec`、`ssh_exec`、`http_request`、
`crip_scan`、`crip_call`、`serial_exec`。`crip_scan` / `crip_call` / `serial_exec`
不是新工具，而是 `ljb_call` 的执行项；写别的 action 会返回 `E_INVALID_PARAMS`，不会下发。

`ljb_call` 的实参名是 **`args`**，没有 `conn_id` 参数；目标永远是活跃会话。
串口是一次性语义：白名单默认拒绝、`write` 非空必须 `confirmed=true`、必须显式 `target`。

> 唯一权威清单：[`_shared/tool-contract.md`](../_shared/tool-contract.md)。

## 主流程与决策顺序

1. **信息检查**：经 center 连设备需 `device_id` + 被控端窗口显示的 6 位本地密码；登录内网主机
   需目标 IP + 账号 + 密码或密钥路径。不猜密码、不扫描、不爆破。
2. **设备发现（可选）**：用户已给设备码就直接 `ljb_connect`；否则用 `ljb_devices`。
   快照为空不代表设备离线，最终以 `ljb_connect` 为准。
3. **连接**：`ljb_connect(device_id=..., password=..., purpose=...)`，拿到 `conn_id` 且会话 ready
   后才能 `ljb_call`。
4. **会话语义**：可同时持有多条会话，`active_conn_id` 只是缺省值；会话失效时禁止静默切换设备。
5. **选择 action**：命令在被控端跑用 `exec`；目标是被控端之外的第三台主机用 `ssh_exec`；
   只问端口通不通用 `tcp_probe`；只访问 HTTP(S) 用 `http_request`；平台业务接口用
   `crip_scan` / `crip_call`；一次性串口读写用 `serial_exec`。
6. **执行与收尾**：记录原始证据，任务结束 `ljb_disconnect()`；结论值得沉淀时提示 `/sync-data`。

## 最高风险失败场景

1. `E_TASK_UNKNOWN` 表示任务已下发但结果未知：**禁止自动重试**，先 `ljb_session` 看状态并人工确认现场。
2. `E_TASK_NOT_STARTED` 才能确定没执行；`E_BUSY` 表示未执行，二者重试也要有上限。
3. 用 `exec` 去 ssh/curl 第三台主机属于绕路；目标不是被控端本机时优先 `ssh_exec`。
4. 被控端没有 ssh 客户端时 `ssh_exec` 会 `E_TASK_FAILED`；不要假装能连，改路径或装客户端。
5. `tcp_probe` 只答三次握手；“端口通”不代表 SSH 能登录或 HTTP 健康。
6. `http_request` 的 4xx/5xx 也是成功执行；要看 `status`，不能只看工具是否报错。
7. 输出固定按 UTF-8 解码且各截断 64 KiB；乱码或截断不能当结论。
8. 删除、重启、改配置、清日志等破坏性操作必须先说清影响与回滚并取得用户确认。

## 详细参考

- 5 个工具、会话语义，以及七个 action 的参数与边界：[`references/actions.md`](references/actions.md)
- 结果解读、重试规则与完整错误表：[`references/errors.md`](references/errors.md)
- 串口一次性语义、白名单与排障：[`references/serial.md`](references/serial.md)
- 工具名、action 与跨域边界：[`_shared/tool-contract.md`](../_shared/tool-contract.md)
- 共用远程方法论：[`_shared/remote-flow.md`](../_shared/remote-flow.md)

## 安全与边界

- **不查知识库、不做同步、不发布**：分别属于 `/ask` 与 `/sync-data`。
- **不能把 `exec` 当万能跳板**：它只在本机执行；没有 ssh 客户端的被控端也用不了 `ssh_exec`。
- **不能交互、不能指定编码、不能假设命令语法**：没有 stdin；固定 UTF-8 解码；被控端不返回
  `os`/`arch`/`shell`。
- 密码不写入台账与知识库；不复制无关数据；只操作用户授权的设备；不尝试提权、绕过限制或隐藏行为。

---

## 任务

$ARGUMENTS
