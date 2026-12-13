# Windows 验收清单（R28 内置 PuTTY）

> 用途：Windows edge 包内置 PuTTY（plink / pscp / puttygen）的交付验收。逐项勾选，**未跑 = 未验收**。
> 适用平台：`windows-x86_64`。包结构按 CORE-76 单文件交付验收。

## 〇、准备

```powershell
where.exe ssh          # 期望：找不到（验收机不能装 OpenSSH 客户端）
[Environment]::OSVersion.Version
```

- [ ] 验收机是 **未安装 OpenSSH 客户端** 的 Win10 22H2 / Win11 24H2 / Server 2022 之一
- [ ] 有一台可连的目标主机（密码、密钥两种认证各一个场景）
- [ ] 允许在目标机上看 SSH 日志或抓包，用来数首连的握手次数（§六）

## 一、包内容（Linux 预检，不需要 Windows）

```bash
uv run --frozen python tools/verify_v2_packages.py --edge-single-file \
  --entry edge-windows --entry edge-windows-console --packages "$PACKAGES_DIR" \
  --expect-center-id "$CENTER_ID"
```

- [ ] GUI ZIP 只含 `coglink-edge.exe`，console ZIP 只含 `coglink-edge-console.exe`
- [ ] 严格校验通过，两个程序分别内嵌 `plink.exe`、`pscp.exe`、`puttygen.exe` 和 PuTTY 的 `LICENSE.txt`
- [ ] `strings` 与 `grep -a` 扫描可执行文件均无 `edge_enroll-` 明文前缀
- [ ] 建包时缺任一 PuTTY 文件会失败

## 二、CI（Windows 构建与导出）

工作流的 `version` 取 Edge 版本，`center_version` 取目标 Center 已部署版本。以 PR 的
`packaging-windows` 作业验证构建入口和包格式。

- [ ] PowerShell 构建入口产出 GUI 和 console 两个 ZIP
- [ ] `verify_v2_packages.py --edge-single-file` 对两个 ZIP 均判定 `OK`

## 三、开箱（Windows 真机，未装 OpenSSH）

在控制台版 ZIP 的解压目录运行：

```powershell
.\coglink-edge-console.exe doctor --json
```

- [ ] `ssh_client` 显示 `plink`，版本为 `Release 0.85`
- [ ] `ssh_exec`（密钥）成功：`details.engine=plink`、`details.ppk.converted=true`
- [ ] `ssh_exec`（密码）成功：`details.password_channel.kind=pwfile`
- [ ] 机器上 `where ssh` 为空时，上面两条仍然成功

## 四、密码认证

- [ ] 密码 `a&b%PATH%c` 成功（旧 `.bat` 会把它改成 `a`）
- [ ] 密码 `p@ss"word`、结尾空格、中文均成功
- [ ] 进程列表、命令行、日志里都看不到口令
- [ ] plink 的临时口令文件（`-pwfile`）在调用结束后**已删除**
- [ ] 同一台主机连续调用两次，临时口令文件不残留、不冲突

## 五、私钥与 PPK

- [ ] 用 OpenSSH 私钥认证成功，`details.ppk.converted=true`，缓存文件落在预期位置
- [ ] 第二次用同一私钥，`details.ppk.converted=false`（命中缓存）
- [ ] 已经是指定的 PPK 时直接使用，不做多余转换
- [ ] 损坏/不可读的私钥 → `reason=ppk_failed`，hint 可执行
- [ ] 使用故意缺少 `puttygen.exe` 的测试产物 → `reason=puttygen_missing`。旧版附带独立 `putty/` 的包可临时移走该工具。

## 六、主机密钥首连两段式

- [ ] 新主机首次连接成功，`details.hostkey_retry=true`
- [ ] 目标机日志/抓包里，首连只多**一次**握手，不是反复重试
- [ ] 同一主机第二次连接 `hostkey_retry=false`（指纹已缓存）
- [ ] 给 `known_hosts` 文件时 `details.known_hosts=pinned`，首连不重试
- [ ] `known_hosts` 里没有该主机时 `details.known_hosts=host_not_found`，hint 说清下一步
- [ ] plink 下给 `known_hosts` 也不读 `~/.ssh/known_hosts`（`ignored`），文档口径一致
- [ ] 主机指纹**确实变化**时 `failure_kind=handshake_failed`，**不静默接受**

## 七、pscp 经 `exec` 传文件

逐项记录 OK 或失败。以下调用沿用默认 `shell=true`，由 Windows 被控端的 `cmd.exe /c` 启动 PowerShell。CORE-76 ZIP 无独立 `putty/` 目录，手动传文件示例使用验收机上另外准备的 PuTTY。按现场环境替换其安装目录、账号、主机和文件路径。

- [ ] 首连探测选用 PuTTY 尚未缓存主机密钥的验收目标。执行下方探测命令，仅用 `-batch`，省略 `-hostkey` 和 `-pwfile`。预期 `exit_code` 非零，从 `stderr` 记录待核对的 `SHA256:` 指纹。若未出现主机密钥拒连和指纹，本项记失败。

  ```python
  ljb_call(action="exec", args={"command": r"powershell.exe -NoProfile -NonInteractive -Command $ErrorActionPreference='Stop'; Set-Location -LiteralPath 'C:\Program Files\CogLink\edge\putty'; .\pscp.exe -batch 'user@host:C:/data/a.log' 'C:\Temp\a.log'; exit $LASTEXITCODE"})
  ```

- [ ] 通过目标机管理员等可信渠道核对探测指纹，记录核对结果。仅在指纹一致后，将下方命令中的 `SHA256:xxxx` 替换成核验值，然后发起独立的 `exec` 重跑。禁止使用 `-hostkey *` 或跳过主机密钥校验。
- [ ] 每次带 `-pwfile` 调用前，由验收人带外预置一次性口令文件，ACL 仅允许当前执行 `exec` 的 Windows 用户读取。将命令中 `$pw` 的值替换为该文件的绝对路径，每次调用都使用唯一文件名。口令正文只写入该文件。命令在同一次 `exec` 中使用文件并由 `finally` 删除，`pscp` 返回失败时也执行删除。
- [ ] 下载成功（SSH 目标机 → 被控端）。记录 `exit_code=0`，核对并记录文件大小与哈希，确认本次 `$pw` 对应的文件已删除。

  ```python
  ljb_call(action="exec", args={"command": r"powershell.exe -NoProfile -NonInteractive -Command $ErrorActionPreference='Stop'; $pw='C:\Temp\coglink-pw-6f9e5843b78a4ae1a4db262598316233.txt'; try { Set-Location -LiteralPath 'C:\Program Files\CogLink\edge\putty'; .\pscp.exe -batch -pwfile $pw -hostkey 'SHA256:xxxx' 'user@host:C:/data/a.log' 'C:\Temp\a.log'; $code=$LASTEXITCODE } finally { Remove-Item -LiteralPath $pw -Force }; exit $code"})
  ```

- [ ] 上传成功（被控端 → SSH 目标机）。记录 `exit_code=0`，核对并记录文件大小与哈希，确认本次 `$pw` 对应的文件已删除。

  ```python
  ljb_call(action="exec", args={"command": r"powershell.exe -NoProfile -NonInteractive -Command $ErrorActionPreference='Stop'; $pw='C:\Temp\coglink-pw-1db3b2ba5f44459ba8df4e3674a53abd.txt'; try { Set-Location -LiteralPath 'C:\Program Files\CogLink\edge\putty'; .\pscp.exe -batch -pwfile $pw -hostkey 'SHA256:xxxx' 'C:\Temp\a.log' 'user@host:C:/data/a.log'; $code=$LASTEXITCODE } finally { Remove-Item -LiteralPath $pw -Force }; exit $code"})
  ```

- [ ] 在验收目标上另用新的 `$pw` 文件与格式有效的错误指纹重跑。确认主机密钥校验拒绝传输、`exit_code` 非零、`stderr` 有拒绝原因，且口令文件已删除。
- [ ] 失败项留存脱敏后的 `exit_code`、`stderr` 和口令文件清理结果，按错误文档判断原因。若 `exec` 超时或进程被强制终止，检查口令文件是否残留，有残留立即清理并记录。

## 八、回退与故障注入

- [ ] `COGLINK_SSH_ENGINE=openssh` 重启 edge → `details.engine=openssh`（系统 OpenSSH）
- [ ] 使用故意缺少 `plink.exe` 的测试产物 → `details.engine_fallback=plink_missing`，系统 ssh 可用时能连。旧版附带独立 `putty/` 的包可临时改名该工具。
- [ ] plink 存在但不可执行（ACL/EDR 拦） → `engine_fallback=plink_unusable`
- [ ] 包内无 plink 且系统无 ssh → `reason=plink_missing`，hint 指向补包/`COGLINK_SSH_BIN`
- [ ] `COGLINK_SSH_CONNECT_PROBE=off` 时跳过前置 TCP 预探测，`connect_probe_failed` 不再出现
- [ ] 上述故障做完后恢复原文件并重新验证一次正常路径

## 九、安全软件与窗口

- [ ] Defender 全盘扫描后运行控制台版 `doctor --json`，内嵌 PuTTY 仍可用
- [ ] 一台企业 EDR 环境：运行时解包的 `plink.exe` 可用；被拦时报告 `plink_unusable` 并给出回退结果
- [ ] windowed edge 起 `plink.exe`/`puttygen.exe` **不弹控制台黑窗**
- [ ] 记录 SmartScreen/AV 对 `plink.exe` 的实际提示（PuTTY 官方签名是否被认可）

## 十、边界与回滚

- [ ] 只读/受限目录：PuTTY 工具不可写不影响执行（工具只读）
- [ ] 升级：覆盖解压后 `state\device.json` 仍在，不重复注册
- [ ] 手工回滚：`COGLINK_SSH_ENGINE=openssh` 指回系统 ssh，确认可用
- [ ] 旧版附带独立 `putty/` 的包：临时移除其目录后行为回到“未内置”，程序可运行

## 十一、已知限制（记录，不是缺陷）

| 限制 | 说明 |
|---|---|
| 仅 Windows 内置 | Linux 用系统 ssh，密码只走 `sshpass -e`（`SSHPASS` 环境变量） |
| 没有 scp 工具 | 用 `exec` 调用验收机上的 `pscp.exe`，见 §七 |
| plink 不读 `~/.ssh/known_hosts` | 读 PuTTY 自己的注册表存储；钉指纹用 `known_hosts` 参数或 `-hostkey` |
| plink 私钥只认 PPK | OpenSSH 私钥运行时用 `puttygen` 转换并缓存 |
| askpass 已整体删除 | Windows 与 Linux 都不再有 askpass 通道 |
| 无配置开关 | 关闭/覆盖手段是环境变量：`COGLINK_SSH_ENGINE` / `COGLINK_SSH_BIN` / `COGLINK_PLINK_BIN` / `COGLINK_PSCP_BIN` / `COGLINK_PUTTYGEN_BIN` / `COGLINK_SSH_CONNECT_PROBE` |
| R26 macOS 适配已放弃 | 2026-12-10 决定不再适配 macOS，见 R26 规格存档 |

## 十二、结论模板

```text
版本：<version>   平台：windows-x86_64   验收机：<Win 版本/构建号>
包内容：putty 四项 <齐/缺>    askpass/ssh 目录：<无/有>
开箱：<n>/<m>   密码认证：<n>/<m>   私钥/PPK：<n>/<m>
首连两段式：<通过/失败（握手次数）>   pscp：<通过/失败>
回退：<通过/失败>   安全软件：<提示原文>
结论：可发布 / 阻塞（<原因>）
```
