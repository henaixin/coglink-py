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
2. `E_TASK_NOT_STARTED` 才能确定没执行，`E_BUSY` 表示未执行；两者重试也要有上限。
3. 用 `exec` 去 ssh/curl 第三台主机属于绕路；目标不是被控端本机时优先 `ssh_exec`。
4. 官方 Windows edge 包已内置 PuTTY，`ssh_exec` 默认走 `plink`。失败先看 `details.engine` 与被控端 `doctor` 的 `ssh_client`，再按下表处理。
5. `tcp_probe` 只答三次握手；“端口通”不代表 SSH 能登录或 HTTP 健康。
6. `http_request` 的 4xx/5xx 也是成功执行；要看 `status`，不能只看工具是否报错。
7. 输出固定按 UTF-8 解码且各截断 64 KiB；乱码或截断不能当结论。
8. 删除、重启、改配置、清日志等破坏性操作必须先说清影响与回滚并取得用户确认。

## Windows SSH（内置 PuTTY / plink）

官方 Windows edge 包在 `<解压目录>\putty\` 内置 `plink.exe`、`pscp.exe`、`puttygen.exe` 与
`LICENSE.txt`（PuTTY 0.85，MIT），`ssh_exec` 默认走 `plink`；plink 不可用时回退系统 OpenSSH（PATH 上的 `ssh`）。
Linux 恒为 OpenSSH、密码只走 `sshpass`，下述引擎开关在 Linux 上无意义。

用 `exec` 在被控端运行 edge 的绝对路径。v2 用 `& '<解压目录>\coglink-edge-console.exe' doctor --json`，
v1 开发包的可执行文件位于 `<解压目录>\bin\`。先看 `ssh_client`，再看 `ssh_exec` 的 `details`：
`engine`（`plink` / `openssh`）、`path`、`version`（plink 形如 `Release 0.85`）与 `source` 决定实际跑的是谁；
`engine_fallback=plink_missing` / `plink_unusable` 表示 Windows 上 plink 不可用、已回退系统 OpenSSH。

| 观察（`details.*` / stderr） | 下一步 |
|---|---|
| `engine=plink`，`version=Release 0.85` | 正常路径；按 `failure_kind` 处理 |
| `engine_fallback=plink_missing` / `plink_unusable` | 已回退系统 OpenSSH：`where ssh` 确认；也可用 `COGLINK_PLINK_BIN` 指回包内 `putty\plink.exe` |
| `failure_kind=handshake_failed`，stderr `Host key is not cached` / `Cannot confirm a host key in batch mode` | 首连两段式已自动重试一次（`hostkey_retry=true`）；仍失败时看 `hostkey_retry` 与 stderr，区分算法协商失败和主机指纹确实变了 |
| `failure_kind=auth_failed`（stderr `Access denied`） | 核对账号与口令/私钥；plink 只认 PPK，看 `ppk.converted`，转换失败会报 `reason=ppk_failed` |
| `failure_kind=remote_failed`（`Unable to open connection` / `Network error` / `Connection refused` / `Host does not exist`） | 网络、端口或主机名问题；先用 `tcp_probe` 确认端口 |
| `reason=plink_missing` | Windows 上 plink 与系统 `ssh` 都不可用：检查包内 `putty\` 是否被删、`where ssh`、`COGLINK_PLINK_BIN` |
| `reason=puttygen_missing` / `reason=ppk_failed` | 私钥转换失败：确认包内 `puttygen.exe` 存在、私钥可读；必要时手工转成 PPK 后再试 |
| `reason=connect_probe_failed` | plink 前置 TCP 预探测失败（端口不通或探测超时）；确认网络后重试，确需关闭预探测时设 `COGLINK_SSH_CONNECT_PROBE=off` 并重启 edge |
| `known_hosts=host_not_found` | 指定的 `known_hosts` 里没有该主机：补条目，或去掉该参数走两段式学习 |

口令通道看 `password_channel.kind`：`pwfile` 是 plink 的临时口令文件（用后即删，不进 argv），
`sshpass` 是 Linux，`none` 表示本次没有口令通道。环境变量覆盖（改完要重启 edge）：
`COGLINK_SSH_ENGINE`（`plink` / `openssh`）、`COGLINK_SSH_BIN`（OpenSSH 回退路径）、
`COGLINK_PLINK_BIN` / `COGLINK_PSCP_BIN` / `COGLINK_PUTTYGEN_BIN`。

### 用 pscp 传文件（没有专用 scp 工具）
将对应整行作为 `ljb_call(action="exec", args={"command": ...})` 的 `command`，在 Windows 被控端执行。
每次调用前带外准备仅 edge 运行账号可读的一次性临时口令文件，替换示例路径、目标和已核验的 `SHA256:xxxx`。口令正文只能放在文件里。
上传（被控端 → SSH 目标机）
```cmd
powershell.exe -NoProfile -NonInteractive -Command $ErrorActionPreference='Stop'; $pw='C:\Temp\coglink-pw.txt'; try { Set-Location -LiteralPath 'C:\Program Files\CogLink\edge\putty'; .\pscp.exe -batch -pwfile $pw -hostkey 'SHA256:xxxx' 'C:\Temp\a.log' 'user@host:C:/data/a.log'; $code=$LASTEXITCODE } finally { Remove-Item -LiteralPath $pw -Force }; exit $code
```
下载（SSH 目标机 → 被控端）
```cmd
powershell.exe -NoProfile -NonInteractive -Command $ErrorActionPreference='Stop'; $pw='C:\Temp\coglink-pw.txt'; try { Set-Location -LiteralPath 'C:\Program Files\CogLink\edge\putty'; .\pscp.exe -batch -pwfile $pw -hostkey 'SHA256:xxxx' 'user@host:C:/data/a.log' 'C:\Temp\a.log'; $code=$LASTEXITCODE } finally { Remove-Item -LiteralPath $pw -Force }; exit $code
```
传输成功或失败都必须在同一次 `exec` 内删除口令文件。指纹核验及异常终止见 [`references/actions.md`](references/actions.md)。

## 详细参考

- 5 个工具、会话语义，以及七个 action 的参数与边界：[`references/actions.md`](references/actions.md)
- 结果解读、重试规则与完整错误表：[`references/errors.md`](references/errors.md)
- 串口一次性语义、白名单与排障：[`references/serial.md`](references/serial.md)
- 工具名、action 与跨域边界：[`_shared/tool-contract.md`](../_shared/tool-contract.md)；共用远程方法论：[`_shared/remote-flow.md`](../_shared/remote-flow.md)

## 安全与边界

- **不查知识库、不做同步、不发布**：分别属于 `/ask` 与 `/sync-data`。
- `exec` 只在被控端本机执行。到第三台主机执行命令用 `ssh_exec`。
- **不能交互、不能指定编码、不能假设命令语法**：没有 stdin；固定 UTF-8 解码；被控端不返回
  `os`/`arch`/`shell`。
- 密码不写入台账与知识库；不复制无关数据；只操作用户授权的设备；不尝试提权、绕过限制或隐藏行为。

---

## 任务

$ARGUMENTS
