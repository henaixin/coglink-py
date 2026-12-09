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
4. 官方 Windows edge 包已内置 SSH。失败先看被控端 `doctor` 的 `ssh_client`，再按下表处理。
5. `tcp_probe` 只答三次握手；“端口通”不代表 SSH 能登录或 HTTP 健康。
6. `http_request` 的 4xx/5xx 也是成功执行；要看 `status`，不能只看工具是否报错。
7. 输出固定按 UTF-8 解码且各截断 64 KiB；乱码或截断不能当结论。
8. 删除、重启、改配置、清日志等破坏性操作必须先说清影响与回滚并取得用户确认。

## Windows SSH 排障

用 `exec` 在被控端运行 edge 的绝对路径。v2 用 `& '<解压目录>\coglink-edge-console.exe' doctor --json`，
v1 开发包的可执行文件位于 `<解压目录>\bin\`。优先使用 `ssh_client.fix_command`，并核对它指向实际安装目录。

| `details.reason` / `details.failure_kind` | 下一步 |
|---|---|
| `reason=missing` / `reason=unusable` | `& '<解压目录>\coglink-edge-console.exe' doctor --fix-ssh`；修复成功后再试一次 `ssh_exec`。v1 用 `bin\coglink-edge.exe`。 |
| `reason=download_failed` | `Get-WindowsCapability -Online -Name OpenSSH.Client*`。经授权且有管理员权限时用 `Add-WindowsCapability -Online -Name OpenSSH.Client~~~~0.0.1.0`；旧 edge 无 `--fix-ssh` 时可按下文预置缓存。 |
| `reason=hash_mismatch` | **停止并报告**。保留诊断信息，不重试、不换源绕过。 |
| `reason=not_executable` | 报告现场安全团队。获准后在启动 edge 的环境中设置 `$env:COGLINK_SSH_BIN = '<已放行 ssh.exe 的绝对路径>'`，再重启 edge。 |
| `failure_kind=handshake_failed` | 检查 `$env:COGLINK_SSH_LEGACY` 是否为 `off`；需要切换时设置 `$env:COGLINK_SSH_BIN = 'C:\Windows\System32\OpenSSH\ssh.exe'` 指向已安装的系统 OpenSSH（如 7.7），再重启 edge。 |
| `details.askpass_selfcheck.status` 不是 `ok` | askpass 通道有问题，先跑 `& '<解压目录>\coglink-edge-console.exe' doctor --ssh-diag --json` 看 `ssh_diag.findings`。`spawn_failed` + `details.askpass.non_ascii=true` → 把 edge 移到纯 ASCII 路径（如 `C:\CogLink`）后重启；`empty` → 看 `details.ssh_log` 里 askpass 相关的 `debug1:` 行；`exit_nonzero` → 看 `selfcheck.detail` 原文。 |
| 现象是「口令从未被服务器问到」且上面几条都不命中 | 设 `$env:COGLINK_SSH_DEBUG = '1'` 后重启 edge，再跑一次 `ssh_exec`：`details.ssh_log` 会有 ssh 自己的 `debug1:`/`debug3:`，`details.diag.log` 指向完整日志（命令已脱敏为 `<command>`）。采完删掉该变量并重启。 |

旧 edge 缺少 `--fix-ssh` 且支持 R25 缓存布局时，从下列固定地址预置。先核对 `state_dir`，缓存落在
其父目录下的 `ssh\10.4.0.0p1-Preview-win64\`。只复制 `ssh.exe` 与 `libcrypto.dll`，密码认证还需要已有的
CogLink askpass。校验不符立即停止并报告，禁止另选下载源、版本或改写 PATH。

```powershell
$url = 'https://gh-proxy.com/https://github.com/PowerShell/Win32-OpenSSH/releases/download/10.4.0.0p1-Preview/OpenSSH-Win64.zip'
$work = Join-Path $env:TEMP ([guid]::NewGuid().ToString())
New-Item -ItemType Directory -Path $work | Out-Null
try {
    $zip = Join-Path $work 'OpenSSH-Win64.zip'
    Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing -ErrorAction Stop
    if ((Get-Item $zip).Length -ne 6021393 -or
        (Get-FileHash $zip -Algorithm SHA256).Hash -ine 'b67ff8becd203502190ec42ac7787c24c2cd3325ed7700485fe7a1c83d2a7957') {
        throw 'OpenSSH archive verification failed; stop and report.'
    }
    Expand-Archive -Path $zip -DestinationPath $work -ErrorAction Stop
    $cache = 'C:\path\to\state-parent\ssh\10.4.0.0p1-Preview-win64'
    New-Item -ItemType Directory -Force -Path $cache -ErrorAction Stop | Out-Null
    Copy-Item (Join-Path $work 'OpenSSH-Win64\ssh.exe'), (Join-Path $work 'OpenSSH-Win64\libcrypto.dll') $cache -ErrorAction Stop
} finally {
    Remove-Item -LiteralPath $work -Recurse -Force
}
```

## 详细参考

- 5 个工具、会话语义，以及七个 action 的参数与边界：[`references/actions.md`](references/actions.md)
- 结果解读、重试规则与完整错误表：[`references/errors.md`](references/errors.md)
- 串口一次性语义、白名单与排障：[`references/serial.md`](references/serial.md)
- 工具名、action 与跨域边界：[`_shared/tool-contract.md`](../_shared/tool-contract.md)
- 共用远程方法论：[`_shared/remote-flow.md`](../_shared/remote-flow.md)

## 安全与边界

- **不查知识库、不做同步、不发布**：分别属于 `/ask` 与 `/sync-data`。
- `exec` 只在被控端本机执行。到第三台主机执行命令用 `ssh_exec`。
- **不能交互、不能指定编码、不能假设命令语法**：没有 stdin；固定 UTF-8 解码；被控端不返回
  `os`/`arch`/`shell`。
- 密码不写入台账与知识库；不复制无关数据；只操作用户授权的设备；不尝试提权、绕过限制或隐藏行为。

---

## 任务

$ARGUMENTS
