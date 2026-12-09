# SSH 密码认证诊断（问题二定位手册）

> 适用：`ssh_exec` 用密码认证失败，或现象是「口令根本没被服务器问到」。
> 目标：在不改配置、不装工具的前提下，把三种可能的根因分开。
> 引入版本：1.4.2.7（`doctor --ssh-diag` 与环境变量开关）。

## 〇、先说平台差异

口令通道按平台分开，**不是同一个机制的两套配置**：

| 平台 | 口令通道 | 失败时的 `reason` |
| --- | --- | --- |
| Windows | 独立 `coglink-askpass.exe` + `SSH_ASKPASS_REQUIRE=force`。**临时保留**，plink 引擎合入后连同本手册一起下线 | `askpass_missing` / `askpass_unusable` |
| Linux / macOS | **只有 `sshpass`**：`sshpass -e ssh …`，口令走 `SSHPASS` 环境变量，不进 argv | `sshpass_missing`（没有）/ `sshpass_failed`（有但跑不起来） |

两处容易踩：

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
但这三种情况的**外部表现完全一样**：

| 根因 | 现象 |
| --- | --- |
| askpass 进程起不来（路径含中文、被杀软拦、文件损坏） | 服务器收不到口令，认证失败 |
| askpass 起来了但 stdout 为空 / 管道异常 | 同上 |
| 该版 ssh 不支持 `SSH_ASKPASS_REQUIRE`，或未开启允许 askpass | 同上 |

靠 `exit_code` 与 stderr 反推不了，必须分别取证。

## 二、两条命令

### 2.1 静态自检（不连网、不传口令）

```powershell
& '<解压目录>\coglink-edge-console.exe' doctor --ssh-diag --json
```

输出在 `ssh_diag` 键下。它检查：

- `ssh_diag.ssh`：用的是哪个 `ssh.exe`、版本、来源（`bundled` / `path` / `cache`）；
- `ssh_diag.askpass.path` / `non_ascii`：helper 的实际路径，以及是否含非 ASCII 字符；
- `ssh_diag.askpass.selfcheck`：**真的把 helper 启动一次**，比对它输出的字节；
- `ssh_diag.environment`：`SSH_ASKPASS` / `SSH_ASKPASS_REQUIRE` / `DISPLAY` 等是否被外部预设；
- `ssh_diag.runtime`：`executable` 路径与是否含非 ASCII、`_MEIPASS`；
- `ssh_diag.findings`：人读的结论列表，有疑点才有条目。

这一条**不做网络连接**，因为它需要口令，而口令不能进 argv。动态证据看下一条。

### 2.2 动态采集（跑一次真实调用）

```powershell
# 1. 打开诊断开关（读的是 edge 进程的环境，所以要重启 edge）
$env:COGLINK_SSH_DEBUG = '1'
Restart-Service <edge 服务名>      # 或按现场方式重启 edge

# 2. 正常发起一次密码认证的 ssh_exec，然后看返回的 details
```

诊断开启后，`ssh_exec` 的 `details` 会多出：

| 字段 | 内容 |
| --- | --- |
| `debug` | `true`，表示本次采集了诊断材料 |
| `askpass` | `.path`（原始路径）/ `.non_ascii` / `.used`（实际使用）/ `.staged`（是否复制到 ASCII 路径） |
| `askpass_selfcheck` | `.status` / `.detail` / `.exit_code` |
| `password_channel` | 自检通过时才出现：`.askpass` / `.staged` / `.selfcheck`。它是"口令通道是否真的走通"的落点 |
| `diag.runtime` / `diag.environment` | 同静态自检的两块快照 |
| `diag.log` | 完整 debug 日志的路径 |
| `ssh_log` | 日志尾部 4 KB（已脱敏） |

完整日志落在 `<state_dir 父目录>\ssh\diag\ssh-*.log`，只保留最近 20 份。

`data.exit_code` 在 POSIX 密码通道下是 sshpass 进程退出码。SSH 执行时它通常转发 ssh
的退出码，sshpass 自身的本地故障则为 2/3/4，认证失败可能为 5，主机密钥失败可能为 6。
`data.stdout` 与 `data.stderr` 仍按捕获上限截断。

诊断关闭时 `data.stderr` 与普通 SSH 调用逐字一致。诊断开启时可能多出 ssh 的 verbose 行，
这些内容仅供取证，不建议长期开启。带 `debugN:` 前缀的行被拆到 `ssh_log` 与日志文件里。远端命令
在落盘前会被替换成 `<command>`，不会出现在任何日志中。

采完请关掉开关：`Remove-Item Env:COGLINK_SSH_DEBUG`，重启 edge。

## 三、判读表

按顺序对照，命中即停：

| 观察 | 结论 | 下一步 |
| --- | --- | --- |
| `askpass.non_ascii=true` 且 `askpass.staged=true` | 安装路径含中文，已**自动**把 helper 复制到 `%TEMP%\coglink-askpass\` 后再用 | 无需人工处理；若此时仍失败，说明**不是**编码问题，继续看下面几行 |
| `askpass.non_ascii=true` 且 `askpass.staged=false` | `%TEMP%` 本身含非 ASCII（中文用户名），或该目录写不进去 | 把 edge 移到纯 ASCII 路径（如 `C:\CogLink`），重启后重试 |
| `askpass_selfcheck.status=spawn_failed` 且 `non_ascii=false` | helper 起不来但不是编码问题：被杀软/EDR 拦截，或文件损坏 | 校验 `ssh/coglink-askpass.exe` 哈希；申请加白 |
| `askpass_selfcheck.status=exit_nonzero` | helper 自己报错（口令为空、超长、写 stdout 失败） | 看 `.detail` 原文；口令长度或编码有问题 |
| `askpass_selfcheck.status=empty` | helper 起来了但一个字节没输出——**管道拿不到输出**那条根因 | 看 `ssh_log` 里 `debug1:` 与 askpass 相关的行 |
| `askpass_selfcheck.status=mismatch` | 输出与口令不符 | 确认 edge 与调用方用的是同一个口令 |
| `askpass_selfcheck.status=ok` 但 ssh 仍 `auth_failed` | 口令**能**被 helper 吐出来，问题在 ssh 拿不到它 | 看 `ssh_log`：有 `debug1: ... askpass` 说明通道在用；完全没有说明 ssh 跳过了 askpass |
| `ssh_log` 里有 `Permission denied` 而 `selfcheck=ok` | 口令送达了，服务器拒绝 | 口令错、账号锁定、或 `PasswordAuthentication no` |
| `ssh_diag.reason=askpass_unsupported` | 该版 ssh 不支持 `SSH_ASKPASS_REQUIRE`（需 8.4+） | 换内置版本或系统 OpenSSH |
| `environment.SSH_ASKPASS.present=true` | 外部预设了 `SSH_ASKPASS`，可能被 ssh 优先采用 | 在启动 edge 的环境里清掉该变量 |
| `environment.SSH_ASKPASS_REQUIRE.present=true` | 外部预设了 `SSH_ASKPASS_REQUIRE`，可能覆盖我们设的 `force` | 同上 |
| `reason=askpass_unusable` | 自检没过，口令**确定**送不进 ssh，因此没有发起真实连接（也就没有消耗一次失败认证） | 看 `askpass_selfcheck` 定因；确需照旧尝试时设 `COGLINK_SSH_ASKPASS_CHECK=off` |
| `ssh_diag.reason=not_applicable` | 当前不是 Windows | POSIX 通过 sshpass -e 提供口令，无 askpass 自检 |

## 四、开关的环境变量

| 变量 | 作用 | 默认 |
| --- | --- | --- |
| `COGLINK_SSH_DEBUG` | 采集诊断材料（`1` / `true` / `on` 均视为开启） | 关闭 |
| `COGLINK_SSH_ASKPASS_CHECK` | 设为 `off` / `0` / `false` 时，自检失败也照旧发起连接（逃生阀） | 启用（自检失败即短路） |
| `COGLINK_SSH_BIN` | 指定 `ssh.exe` 绝对路径 | 自动解析 |
| `COGLINK_SSHPASS_BIN` | 指定 `sshpass` 绝对路径（仅 POSIX；指向不存在的文件等于禁用该通道） | 从 PATH 解析 |
| `COGLINK_SSH_LEGACY` | 设为 `off` 时禁用老设备算法兜底 | 启用 |

## 五、这套诊断不做什么

- **不会在自检失败后仍去试口令**：自检没过就返回 `reason=askpass_unusable` 并跳过连接，
  避免消耗服务器侧的失败认证计数、触发 fail2ban。需要恢复"照旧尝试"时设 `COGLINK_SSH_ASKPASS_CHECK=off`。
  自检通过则完全按原路径执行，分类与错误码不变。
- **不用 `ssh -E`**：实测（OpenSSH 10.2p1）`-E` 会把致命错误也重定向进文件，`stderr` 变空，
  等于让诊断模式下的 `data.stderr` 比平时更少。另外 `-E` 的路径若含中文，ssh 自己的文件
  接口可能打不开——那正好是要诊断的场景。
- **不自动重试**：失败就是失败，避免无意义地刷服务器的失败认证计数与 fail2ban。
