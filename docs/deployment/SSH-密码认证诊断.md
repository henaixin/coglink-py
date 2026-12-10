# SSH 密码认证诊断（问题二定位手册）

> 适用：`ssh_exec` 用密码认证失败，或现象是「口令根本没被服务器问到」。
> 目标：在不改配置、不装工具的前提下，把口令通道、主机密钥与账号/网络三类根因分开。
> 引入版本：1.4.2.7（诊断开关）；R28 起 Windows 改走包内 plink。

## 〇、先说平台差异

口令通道按平台分开，**不是同一个机制的两套配置**：

| 平台 | 口令通道 | 失败时的 `reason` |
| --- | --- | --- |
| Windows（默认） | 包内 `putty\plink.exe`，口令经**临时口令文件**（`-pwfile`），用后即删；`details.password_channel.kind=pwfile` | `plink_missing` / `puttygen_missing` / `ppk_failed` / `connect_probe_failed` |
| Windows（回退） | plink 不可用时回退 PATH 上的系统 OpenSSH（`engine_fallback=plink_missing` / `plink_unusable`） | `plink_missing`（两者都不可用） |
| Linux | **只有 `sshpass`**：`sshpass -e ssh …`，口令走 `SSHPASS` 环境变量，不进 argv | `sshpass_missing`（没有）/ `sshpass_failed`（有但跑不起来） |

`details.password_channel.kind` 只有三种：`pwfile`（plink 临时口令文件）、`sshpass`（Linux）、
`none`（本次没有使用口令通道，例如私钥认证）。

Windows 侧容易踩：

1. **plink 只认 PPK**。给 OpenSSH 私钥时运行时会用包内 `puttygen` 转换；转换失败是 `ppk_failed`，
   缺 `puttygen.exe` 是 `puttygen_missing`，不是账号问题。
2. **plink 不读 `~/.ssh/known_hosts`**，读的是 PuTTY 自己的注册表存储
   （`HKCU\Software\SimonTatham\PuTTY\SshHostKeys`）。要钉指纹必须用 `known_hosts` 参数
   （从文件取公钥算 `SHA256:...`）或 `-hostkey` 语义。
3. **plink 的本地错误也通常返回 1**，只能靠 stderr 文本区分；远端命令的退出码则原样透传。

Linux 侧容易踩：

1. **`sshpass` 必须有 `/dev/ptmx`**。它靠在伪终端里"敲"口令，容器里这个设备经常不存在，
   `sshpass` 会以 3 退出并打印 `Failed to get a pseudo terminal: No such file or directory`。
   CogLink 区分 sshpass 未安装与已安装但缺少设备。后者提示容器挂载 `/dev/ptmx` 或 devpts，或改用无密码认证。
2. **`sshpass` 不是各发行版预装**：Debian/Ubuntu 要 `apt install sshpass`，RHEL/CentOS 在 EPEL，
   Alpine 在 community 仓库。可用 `COGLINK_SSHPASS_BIN` 指到自备的二进制。
3. **`sshpass` 通道下 ssh 的消息落在 `data.stdout`，不是 `data.stderr`**。`sshpass` 没有关闭
   pty 的开关，它给 ssh 一个伪终端、再把主端读到的一切原样写到自己 stdout，于是
   `Permission denied (…)` / `Host key verification failed` 和远端输出混在一起。
   引擎的判定已经改为两流合并（`_classify_sshpass`），但**读 `data.stderr` 找原因的脚本/caller
   在 Linux 密码认证场景下会拿到空字符串**，要改看 `data.stdout`。

## 一、为什么需要专门诊断

`ssh_exec` 密码失败时，现场只看到 `failure_kind=auth_failed` 或 `remote_failed`。
但下面这些情况的**外部表现可能完全一样**：

| 根因 | 现象 |
| --- | --- |
| plink 不存在 / 不可执行 | 回退系统 OpenSSH，或报 `reason=plink_missing` |
| 临时口令文件写不进、编码不对、被安全软件拦 | 服务器收不到口令，认证失败 |
| OpenSSH 私钥转 PPK 失败 | plink 用不了钥匙，报 `reason=ppk_failed` |
| 主机密钥未缓存 | `handshake_failed`（会自动带指纹重试一次） |
| 账号锁定 / `PasswordAuthentication no` | 口令送达了，服务器仍拒绝 |

靠 `exit_code` 反推不了，必须分别取证。

## 二、两条命令

### 2.1 静态自检（不连网、不传口令）

```powershell
& '<解压目录>\coglink-edge-console.exe' doctor --json
```

看 `ssh_client` 键：

- 引擎：`engine`（`plink` / `openssh`）、`path`、`version`（plink 形如 `Release 0.85`）、`source`；
- PuTTY 工具：`plink.exe` / `pscp.exe` / `puttygen.exe` 是否都在包内 `putty\`；
- 回退状态：`engine_fallback`（Windows 上 plink 不可用而回退时才有）；
- Linux：`sshpass` 是否可从 PATH 或 `COGLINK_SSHPASS_BIN` 解析到。

这一条**不做网络连接**，因为口令不能进 argv。动态证据看下一条。

### 2.2 动态采集（跑一次真实调用）

```powershell
# 1. 打开诊断开关（读的是 edge 进程的环境，所以要重启 edge）
$env:COGLINK_SSH_DEBUG = '1'
Restart-Service <edge 服务名>      # 或按现场方式重启 edge

# 2. 正常发起一次密码认证的 ssh_exec，然后看返回的 details
```

诊断开启后，`details` 会带 `debug=true` 与脱敏后的日志尾部/路径（沿用 R27 的采集方式）。
重点看：

| 字段 | 用途 |
| --- | --- |
| `engine` / `engine_fallback` | 实际跑的是 plink 还是回退的 OpenSSH |
| `password_channel.kind` | `pwfile` / `sshpass` / `none`，先确认口令通道有没有建立 |
| `ppk` | 私钥认证时是否发生了转换（`converted`） |
| `hostkey_retry` | 首连是否学习指纹后重试过 |
| `known_hosts` | `pinned` / `host_not_found` / `ignored` |
| `failure_kind` / `reason` | 最终归类 |
| `ssh_log`（诊断开启时） | plink/ssh 的原始 stderr 尾部（已脱敏） |

`data.exit_code`：plink 下远端命令的退出码原样透传，plink 本地错误通常也是 1；
Linux 密码通道下是 sshpass 进程退出码，sshpass 自身的本地故障为 2/3/4，认证失败可能为 5，
主机密钥失败可能为 6。`data.stdout` 与 `data.stderr` 仍按捕获上限截断。
远端命令在落盘前会被替换成 `<command>`，不会出现在任何日志中。

采完请关掉开关：`Remove-Item Env:COGLINK_SSH_DEBUG`，重启 edge。

## 三、判读表

按顺序对照，命中即停。

### 3.1 Windows（plink）

| 观察 | 结论 | 下一步 |
| --- | --- | --- |
| `engine=openssh` 且有 `engine_fallback` | plink 不可用，已回退系统 OpenSSH | 按 `plink_missing` / `plink_unusable` 查包内 `putty\`、`where ssh`、`COGLINK_PLINK_BIN` |
| `engine=plink`，`password_channel.kind=pwfile`，仍 `auth_failed` | 口令通道建立了，服务器拒绝 | 核对账号/口令；确认 `PasswordAuthentication` 未被关闭 |
| `engine=plink`，`password_channel.kind=none` 且本次用的是密码 | 本次没有走 plink 口令通道 | 先确认 `engine` 是否回退；恢复 plink 后重试 |
| `reason=plink_missing` | Windows 上 plink 与系统 `ssh` 都不可用 | 检查包内 `putty\`、`where ssh`；用 `COGLINK_PLINK_BIN` 指回 |
| `reason=puttygen_missing` | 需要转换私钥但找不到 `puttygen.exe` | 恢复包内 `putty\puttygen.exe`，或用 `COGLINK_PUTTYGEN_BIN` 指定 |
| `reason=ppk_failed` | 私钥转 PPK 失败 | 确认私钥可读、格式受支持；必要时手工转换 |
| `reason=connect_probe_failed` | plink 前置 TCP 预探测失败 | 先确认网络与端口；确需绕过时 `COGLINK_SSH_CONNECT_PROBE=off` |
| `failure_kind=handshake_failed`，`Host key is not cached` / `Cannot confirm a host key in batch mode` | 首连主机密钥未缓存 | 已自动重试一次；仍失败看 `hostkey_retry` 与 `known_hosts` |
| `failure_kind=auth_failed`（`Access denied`） | 口令/私钥/账号不对，或服务端禁止该认证方式 | 看 `ppk.converted`；核对账号锁定与认证配置 |
| `failure_kind=remote_failed`（`Unable to open connection` / `Network error` / `Connection refused` / `Host does not exist`） | 网络、端口或主机名问题 | 先用 `tcp_probe` 确认端口，再查 DNS/防火墙/对端 sshd |

### 3.2 Linux（sshpass）

| 观察 | 结论 | 下一步 |
| --- | --- | --- |
| `reason=sshpass_missing` | 系统没有 `sshpass`，或 `COGLINK_SSHPASS_BIN` 指向不存在的文件 | 按发行版安装，或用 `COGLINK_SSHPASS_BIN` 指到自备二进制 |
| `reason=sshpass_failed` + `Failed to get a pseudo terminal` | 有 `sshpass` 但缺 `/dev/ptmx` | 容器挂载 devpts，或改用密钥认证 |
| `data.stdout` 里有 `Permission denied` | 口令送达了，服务器拒绝 | 核对口令、账号锁定、`PasswordAuthentication no` |
| `data.stdout` 里有 `Host key verification failed` | 主机密钥不匹配 | 核对目标机指纹，必要时清理旧条目 |
| `data.stderr` 为空但 `data.stdout` 有输出 | sshpass 的 pty 合并了两条流 | 改看 `data.stdout` |

## 四、开关的环境变量

| 变量 | 作用 | 默认 |
| --- | --- | --- |
| `COGLINK_SSH_DEBUG` | 采集诊断材料（`1` / `true` / `on` 均视为开启） | 关闭 |
| `COGLINK_SSH_ENGINE` | `plink`（Windows 默认）或 `openssh`；Linux 忽略 | 按平台 |
| `COGLINK_SSH_BIN` | 指定 OpenSSH 客户端绝对路径（回退路径） | 自动解析 |
| `COGLINK_PLINK_BIN` / `COGLINK_PSCP_BIN` / `COGLINK_PUTTYGEN_BIN` | 指定对应 PuTTY 工具路径 | 包内 `putty\` |
| `COGLINK_SSHPASS_BIN` | 指定 `sshpass` 绝对路径（仅 POSIX；指向不存在的文件等于禁用该通道） | 从 PATH 解析 |
| `COGLINK_SSH_CONNECT_PROBE` | 设为 `off` 关闭 plink 前置 TCP 预探测 | 启用 |

## 五、这套诊断不做什么

- **不自动重试**：失败就是失败，避免无意义地刷服务器的失败认证计数与 fail2ban。
  唯一例外是首连主机密钥：从 stderr 取指纹后带 `-hostkey` 重试**一次**。
- **不把口令放进 argv，也不长期落盘**：plink 的 `-pwfile` 临时文件用后即删；Linux 用
  `SSHPASS` 环境变量。
- **不用 `ssh -E`**：实测（OpenSSH 10.2p1）`-E` 会把致命错误也重定向进文件，`stderr` 变空，
  等于让诊断模式下的 `data.stderr` 比平时更少。另外 `-E` 的路径若含中文，ssh 自己的文件
  接口可能打不开——那正好是要诊断的场景。
