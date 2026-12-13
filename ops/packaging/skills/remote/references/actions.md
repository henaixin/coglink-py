# Remote 工具与 action 详解

> 入口、硬边界与决策顺序见 [`../SKILL.md`](../SKILL.md)；错误处理见
> [`errors.md`](errors.md)；串口见 [`serial.md`](serial.md)。

## 五个工具

| 工具 | 必填 | 可选 | 行为 |
|---|---|---|---|
| `ljb_devices` | — | `device_id`、`query`、`limit`（默认 20，上限 100）、`include_offline`（默认 false） | 不传 `device_id` 返回列表；传了只答单台"在不在" |
| `ljb_connect` | `device_id`、`password` | `purpose` | 建立会话，返回 `conn_id` 与凭据来源 |
| `ljb_call` | `action` | `args`、`request_id`、`heartbeat_interval_ms`、`deadline_ms`、`stale_ttl_ms` | 向**活跃会话**下发一个 action |
| `ljb_session` | — | `conn_id` | 只读查询，不联网、不改状态 |
| `ljb_disconnect` | — | `conn_id` | 断开会话，幂等 |

两个关键差异：

- **`ljb_call` 的实参名是 `args`，没有 `conn_id` 参数**：目标永远是活跃会话。
- **`ljb_connect` 不返回目标机环境**（`os`/`arch`/`shell`/编码都不返回），命令语法不能靠猜。

## 第 1 步：信息检查

| 路径 | 必须由用户提供 |
|---|---|
| 经 center 连设备 | `device_id`（设备码）+ 本地密码（被控端窗口显示的 6 位数字） |
| 连上之后要登录的内网主机 | 目标 IP + 账号 + 密码或密钥路径 |

**不猜密码、不扫描设备、不做密码爆破。** 缺什么就问。

> 被控端的启动窗口会在设备码下面显示「本地密码：」6 位数字；这个数字由首次 enroll
> 写入 `device.json`。向用户要的正是这个数字，不要问「登录密码」「系统密码」或让用户
> 自己编一个。`ljb_connect` 失败时看 `E_AUTH_UNAUTHORIZED`：密码不对，向用户重新核对，
> 不要反复试错。

## 第 2 步：设备发现（可选）

`ljb_devices(query="客户简称")` 或 `ljb_devices(device_id="dev-01JXXXX")`。

`ljb_devices` 读 center 推下来的 `peers` 快照，不是实时探测：`online` 是**快照时刻**的
状态，`stale=true` 表示过期（超 5 分钟或列表为空）。

- **空列表不代表设备离线**，`fetched_at=null` 只说明还没收到快照；单台查询的
  `E_DEVICE_NOT_FOUND` 同样只看快照。判断"此刻能不能连"只能直接 `ljb_connect`。

用户已给设备码时**跳过列表直接连**。

## 第 3 步：连接

```text
ljb_connect(device_id="dev-01JXXXX", password="483920", purpose="排查 CRIP 报警")
```

返回 `conn_id` / `device_id` / `purpose` / `credential{source,persistent}` / `warnings`。
`persistent=false` 是常态：进程重启后会话全丢，必须重连。

| 返回 | 含义 | 动作 |
|---|---|---|
| `ok` + `conn_id` | 会话建立 | 继续 |
| `E_DEVICE_NOT_FOUND` | 设备没登记或设备码错 | 向用户核对，别连试三次 |
| `E_DEVICE_OFFLINE` | 已登记但当前没有 edge 连接 | 让对方确认被控端进程，别反复重连 |
| `E_CONFLICT` / `E_SESSION_FOREIGN` | `conn_id` 被占用 / 属于别的控制端 | 重新发起一次；仍失败则清本地状态 |
| `E_UNAVAILABLE` / `E_AUTH_UNAUTHORIZED` | 等应答超时 / `client_token` 无效 | 稍后重试一次；按安装说明重配凭据 |

## 第 4 步：会话与断线语义

`ljb_session()` 返回全部会话 + `active_conn_id` + `credential` + `warnings`；传 `conn_id`
只返回这一条（形状仍是数组）。

- **会话是复数。** 可同时持有多条，`active_conn_id` 只是缺省值，`state` 四值为
  `connecting` / `ready` / `degraded` / `lost`。
- **禁止静默切换。** 活跃会话失效时客户端不会把指针挪到别的设备，`ljb_call` 按原会话报
  `E_SESSION_PEER_GONE`，需显式重新 `ljb_connect`。`ljb_disconnect` 幂等（没会话可断返回
  `closed: false`），传别人的 `conn_id` 才报 `E_SESSION_FOREIGN`。

## 选择 action

```text
命令在哪台机器上跑？被控端 → exec；内网第三台 → ssh_exec
只是问端口通不通 → tcp_probe；只是访问 HTTP(S) → http_request
平台业务接口 → crip_scan / crip_call；一次性串口读写 → serial_exec
```

### `crip_scan` 与 `crip_call` 的分界

查平台整体（设备清单、登录状态、路由与接口总览）→ `crip_scan`；查单个接口 →
`crip_call` 且 `args.op="call"`；登录客户平台 → `crip_call` 且 `args.op="login"`。
两者都是 `ljb_call` 的执行项，不是新工具。

### `exec` 与 `ssh_exec` 的分界

**执行位置不同是唯一判据。** 语法、环境、权限、网络位置全都跟着执行位置变。

| 场景 | 用 | 因为 |
|---|---|---|
| 看被控端本机的磁盘、进程、服务、日志，或从它的网络位置发起访问 | `exec` | 命令就在被控端跑 |
| 目标是被控端之外的第三台主机 | `ssh_exec` | `exec` 只能在本机跑，跳不过去 |
| 需要目标机的密钥/环境变量/本地 `127.0.0.1` 服务，或只有 SSH 可达 | `ssh_exec` | 只有目标机自己能提供 |

**什么时候必须用 `ssh_exec`**：目标不是被控端本机时，只有它能到；用 `exec` 去
`ssh`/`curl` 目标属于绕路，还多一层引号与转义风险。

**`ssh_exec` 的前提**（写不清会误导决策）：

- 官方 Windows edge 包已内置 PuTTY（`putty\plink.exe` 等），默认引擎是 `plink`；plink 不可用时
  回退到系统 OpenSSH（PATH 上的 `ssh`），`details.engine_fallback` 会标明原因。
- plink 用 `-batch` 非交互执行，主机密钥首连是**两段式**：第一次失败后从 stderr 取指纹，带
  `-hostkey <指纹>` 重试一次；`known_hosts` 若给了文件，则先从文件里取该主机公钥算出
  `SHA256:...` 指纹直接钉住。plink 本身**不读** `~/.ssh/known_hosts`（读 PuTTY 自己的注册表存储）。
- 鉴权二选一：`auth.password` 或 `auth.private_key_path`，顶层 `password` 等价且不可与
  `auth` 同用。plink 的口令走临时口令文件（`-pwfile`），不进 argv；私钥只认 PPK，
  运行时会用包内 `puttygen` 非交互转换并缓存。
- Linux 恒为 OpenSSH（`details.engine=openssh`），密码只走 `sshpass -e` + `SSHPASS` 环境变量。

### `http_request` 与 `exec` + `curl` 的取舍

| 维度 | `http_request` | `exec` + `curl` |
|---|---|---|
| 返回 | 结构化 `status`/`headers`/`body`/`body_truncated`/`duration_ms` | 纯文本，自己解析 |
| 协议/重定向 | 只允许 http/https；最多 5 跳，**不自动带 cookie** | 多协议；由 `-L`/`-b` 决定 |
| TLS | `tls_verify=false` 一键关校验 | `curl -k` |
| 请求体 | UTF-8 字符串，≤1 MiB | 文件、二进制、multipart |
| 响应体 | 最多 64 KiB，超出置 `body_truncated` | 受 `exec` 的 64 KiB 截断 |
| 凭据/诊断 | 只在 `headers`，失败带脱敏 `url` 与 `error_type` | `-u user:pass` 会进进程列表，只能看 exit code |
| 依赖 | 不依赖被控端装什么 | 依赖被控端有 `curl` 且参数兼容 |

- **探测接口、取 JSON、查健康页、验证内网服务是否响应** → `http_request`。
- **需要客户端证书、NTLM/Digest、cookie 会话、multipart 上传、响应落盘再处理**
  → `exec` + `curl`（并能说清为什么不用前者）。
- **被控端没有 `curl`** → 直接用 `http_request`，不要为了顺手去装工具。
- **只想确认端口开着** → `tcp_probe`。用 `http_request`/`curl` 代替会发应用层数据，
  通不通已经不是同一个问题了。

### `tcp_probe` 的边界

只答三次握手与耗时；不建 TLS、不发应用层数据、不判断对端服务——"22 端口通"不代表
"SSH 能登录"，"443 通"不代表"HTTP 200"。也不做扫描与批量探测：一次只答一个 `host:port`。

## 七个 action 的参数速查

**`tcp_probe`**

```text
ljb_call(action="tcp_probe", args={"host": "<TARGET_HOST>", "port": 8080, "timeout_ms": 3000})
```

- `host` 必填（主机名或 IP，不带协议与路径）；`port` 必填 1~65535。
- `timeout_ms` 默认 **3000**、上限 **60000**，**超过上限报 `E_INVALID_PARAMS`**
  （与 `exec` 的截断语义不同）。
- 结果 `host`/`port`/`connected`/`latency_ms`，不通时多一个 `error_code`（超时
  `E_TTL_EXCEED` / 解析失败 `E_DEVICE_NOT_FOUND` / 连不上 `E_UNAVAILABLE`）。
- **连不上是 `outcome=succeeded` + `connected=false`**，不是任务失败。

**`exec`**

```text
ljb_call(action="exec", args={"command": "systemctl status crip", "timeout_ms": 15000})
```

- `command` 必填非空；`cwd` 可选（默认沿用被控端进程的工作目录）。
- `timeout_ms` 默认 **30000**、上限 **600000**，超出上限**截断**，不报错。
- `shell` 是**布尔值**，默认 `true`：POSIX 走 `/bin/sh -c`，Windows 走 `cmd.exe /c`；
  `shell=false` 时按词法切成 argv，解析失败算参数非法。
- **没有 `stdin` 参数**：子进程 stdin 固定为空。交互式命令（`vim`、`top`、不带 `-y` 的
  `apt-get`、要输密码的 `sudo`）会一直等或直接失败——用非交互参数或提前配免密。
- 结果 `exit_code`/`stdout`/`stderr`/`stdout_truncated`/`stderr_truncated`/`duration_ms`/
  `timed_out`。**`exit_code` 非零是执行结果，不是工具失败**；超时会杀整个进程组
  （含 `sh -c` 的孙进程），`timed_out=true` 且带 `E_TASK_FAILED`。

**`ssh_exec`**

```text
ljb_call(action="ssh_exec", args={
  "host": "<TARGET_HOST>", "username": "root", "command": "docker ps",
  "port": 22, "auth": {"password": "******"}, "timeout_ms": 20000
})
```

- `host`/`username`/`command` 必填；`host` 只能是主机名或 IP（不带 `user@`、协议、路径）。
- `port` 默认 22（1~65535）；`timeout_ms` 默认 30000、上限 600000（截断）。
- 鉴权：`auth.password` 或 `auth.private_key_path` 二选一，顶层 `password` 等价；
  `known_hosts` 可选，指定后只认该文件里的主机密钥。结果字段与 `exec` 一致。
- **引擎**：Windows 默认 `putty\plink.exe`（`engine=plink`）；plink 不可用时回退 PATH 上的系统
  `ssh`（`engine=openssh`，并带 `engine_fallback=plink_missing` / `plink_unusable`）。Linux 恒为 OpenSSH。
- **plink argv 语义**：`-batch`（禁止交互）、`-P <port>`、`-l <user>`（也接受 `user@host`）、
  `-i <ppk>`、`-pwfile <临时口令文件>`；口令不写命令行，文件用后即删。首连失败后取 stderr 指纹，
  带 `-hostkey <指纹>` 重试一次；调用方给了 `known_hosts` 时先从文件取公钥算 `SHA256:...` 指纹直接钉住。
- **私钥**：plink 只认 PPK。给的是 OpenSSH 私钥时，运行时用包内 `puttygen` 非交互转换成 PPK，
  按私钥哈希缓存，`details.ppk={"path": ..., "converted": true|false}`。

`ssh_exec` 的 `details` 关键字段：

| 字段 | 含义 |
|---|---|
| `engine` | `"plink"` / `"openssh"`；同组还有 `path`、`version`（plink 形如 `Release 0.85`）、`source` |
| `engine_fallback` | 仅 Windows 回退时出现：`"plink_missing"` / `"plink_unusable"` |
| `password_channel.kind` | `"pwfile"`（plink 临时口令文件，用后即删）/ `"sshpass"`（Linux）/ `"none"` |
| `ppk` | 私钥认证时 `{"path": ..., "converted": true/false}` |
| `hostkey_retry` | `true` 表示首连学习主机指纹后重试过一次 |
| `known_hosts` | `"pinned"`（已从文件取指纹钉住）/ `"host_not_found"` / `"ignored"`（plink 下无法读取该文件） |
| `failure_kind` | `handshake_failed` / `auth_failed` / `remote_failed` / `timeout` |
| `reason` | 新增 `plink_missing`（Windows 上 plink 与系统 ssh 都不可用）、`puttygen_missing`、`ppk_failed`、`connect_probe_failed` |

环境变量：`COGLINK_SSH_ENGINE`（`plink` / `openssh`；Linux 忽略，恒为 openssh）、
`COGLINK_SSH_BIN`（OpenSSH 客户端路径）、`COGLINK_PLINK_BIN`、`COGLINK_PSCP_BIN`、
`COGLINK_PUTTYGEN_BIN`（PuTTY 工具路径）、`COGLINK_SSHPASS_BIN`（Linux）、
`COGLINK_SSH_CONNECT_PROBE=off`（关闭 plink 前置 TCP 预探测）。

**`pscp`：没有专用工具，走 `exec`**

把对应整行作为 `ljb_call(action="exec", args={"command": ...})` 的 `command`（默认 `shell=true`）。
Windows 被控端用 `cmd.exe /c` 启动 PowerShell，再由 PowerShell 执行包内 `pscp.exe`。
把示例中的 PuTTY 安装目录、口令文件绝对路径、账号、主机、文件路径和主机指纹换成实际值。
每次调用前由用户或前置的安全步骤在带外创建一次性临时口令文件，权限仅允许 edge 运行账号访问。模板只使用和删除文件，口令正文只放在文件里。

上传（被控端 → SSH 目标机）

```cmd
powershell.exe -NoProfile -NonInteractive -Command $ErrorActionPreference='Stop'; $pw='C:\Temp\coglink-pw.txt'; try { Set-Location -LiteralPath 'C:\Program Files\CogLink\edge\putty'; .\pscp.exe -batch -pwfile $pw -hostkey 'SHA256:xxxx' 'C:\Temp\a.log' 'user@host:C:/data/a.log'; $code=$LASTEXITCODE } finally { Remove-Item -LiteralPath $pw -Force }; exit $code
```

下载（SSH 目标机 → 被控端）

```cmd
powershell.exe -NoProfile -NonInteractive -Command $ErrorActionPreference='Stop'; $pw='C:\Temp\coglink-pw.txt'; try { Set-Location -LiteralPath 'C:\Program Files\CogLink\edge\putty'; .\pscp.exe -batch -pwfile $pw -hostkey 'SHA256:xxxx' 'user@host:C:/data/a.log' 'C:\Temp\a.log'; $code=$LASTEXITCODE } finally { Remove-Item -LiteralPath $pw -Force }; exit $code
```

- `-batch` 禁止交互，`-pwfile` 从临时文件读取口令。传输成功或失败都必须在同一次 `exec` 内删除口令文件。
  模板由 `finally` 执行删除。若 `exec` 超时或进程被强制终止，应检查残留并立即清理。
- `-hostkey` 使用从可信渠道核验过的主机 `SHA256:` 指纹。首次连接可先用不含 `-hostkey` 和 `-pwfile` 的
  `-batch` 调用，从未缓存主机的拒连 `stderr` 取得待核验指纹。核验一致后再用模板传输。
  `pscp` 调用没有 `ssh_exec` 的自动主机指纹重试，取指纹和重新执行模板是两次独立调用。
  plink/pscp 的主机密钥缓存位于 `HKCU\Software\SimonTatham\PuTTY\SshHostKeys`，不读取 `~/.ssh/known_hosts`。
- `-r` 用于递归，`-sftp` / `-scp` 用于选择协议。检查 `exec` 的 `exit_code` 与 `stderr`。
  清理成功时模板返回 `pscp` 的退出码。清理失败时 PowerShell 报错并返回非零退出码。

**`http_request`**

```text
ljb_call(action="http_request", args={
  "url": "http://<TARGET_HOST>:8080/health", "method": "GET",
  "timeout_ms": 10000, "tls_verify": False
})
```

- `url` 必填，只允许 `http`/`https` 且必须有主机名；`method` 默认 `GET`（转大写），
  `headers` 是字符串到字符串的对象，`body` 必须是字符串且 ≤1 MiB（二进制用 `curl`）。
- `timeout_ms` 默认 30000、上限 120000（截断）；`tls_verify` 默认 `true`，
  只有自签/内网 CA 且用户同意时才关。
- 结果 `status`/`headers`/`body`/`body_truncated`/`duration_ms`；**4xx/5xx 也是成功执行**。
- 失败给 `E_TASK_FAILED`，`details` 带 `reachable=false`/`error_type`（如 `connect_error`、
  `connect_timeout`）/脱敏 `url`（query 敏感值与 `user:pass@` 掩码成 `******`）。

`crip_scan` / `crip_call` 的 `args` 形状见 `/crip` Skill。
`serial_exec` 的 `args` 形状、白名单与排障见 [`serial.md`](serial.md)。

## 输出与编码

输出**固定按 UTF-8 解码**（非法字节替换成 `�`），**没有编码参数**；Windows 常见 GBK
输出会乱码，可尝试：

`ljb_call(action="exec", args={"command": "chcp 65001 >nul && dir"})`

仍乱码时**不要把乱码当结论**，也不要用它拼命令：改为写文件后分段读，或请现场确认。
`stdout`/`stderr` 各保留前 64 KiB，超出置 `*_truncated`；要完整输出先重定向到文件再读。

## 时间参数

| 参数 | 含义 | 默认 | 说明 |
|---|---|---|---|
| `heartbeat_interval_ms` | 进度上报间隔 | 30000 | 非法值回落默认 |
| `deadline_ms` | 整个任务期限 | 1800000（30 分钟） | 超过 1800000 直接 `E_TTL_EXCEED`，任务不下发 |
| `stale_ttl_ms` | 无心跳多久进入判死复核 | 65000 | 随帧下发；center 用固定 10 秒复核窗口，别当精确阈值 |

- **action 的 `timeout_ms` 与 `deadline_ms` 是两件事**：前者超了是"执行失败/探测不通"，
  后者超了任务变 `E_TASK_UNKNOWN`。客户端等待窗口是 `deadline_ms + 5s`，MCP 客户端超时必须
  大于它，否则那是**客户端超时**（不带统一错误对象，不能当任务失败）。
