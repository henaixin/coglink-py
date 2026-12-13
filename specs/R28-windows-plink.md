# R28 — Windows edge 内置 PuTTY（plink / pscp / puttygen）

状态：已实现（代码 + CI + 打包；Windows 真机验收见 `docs/delivery/Windows-验收清单.md`）。
取代：R25 的「随包 OpenSSH + coglink-askpass」在 Windows 上的部分（`specs/R25-edge-openssh.md`）。
并存：R26（macOS）已放弃，`archive/specs-r1-r6/R26-macos-arm64.md` 只作历史记录。

## 1. 为什么换

R25 随包 OpenSSH 需要配套一个自研 `coglink-askpass.exe` 才能做口令认证，随之而来的是
三个长期问题：

1. askpass 的编码/换行/超长口令行为依赖 Win32-OpenSSH 的内部约定，跨版本易碎；
2. 口令经由环境变量 + 子进程回传，链路长、可观测性差；
3. 随包 OpenSSH 需要一份独立的下载修复通道（`tools/fetch_openssh.py`），而客户机上
   往往装不上。

PuTTY 的 `plink` 自带 `-pwfile`（口令从文件读，不进 argv）、`-hostkey`（钉主机指纹）、
`-batch`（拒绝一切交互），并且是单个免安装 exe。Windows 侧因此只保留一种客户端。

## 2. 用户决策（2026-12-10）

| 编号 | 决策 |
|---|---|
| D1 | Windows 包**只保留 PuTTY**；plink 不可用时回退到系统级 OpenSSH（PATH 上的 `ssh`），不随包 |
| D2 | 打包 `puttygen.exe`，私钥用 puttygen 非交互转 PPK |
| D3 | 主机密钥首连两段式：`-batch` 首次失败 → 从 stderr 取指纹 → 带 `-hostkey` 重试一次 |
| D4 | **删除 askpass**，Windows 与 Linux 都删；Linux 口令只走 `sshpass` |
| D5 | 打包 `pscp.exe`；传文件由 Agent 用 `ljb_call(action="exec")` 调 pscp，调用说明写进 `/remote` skill |

## 3. 包内布局

```text
<解压目录>\
  coglink-edge.exe
  coglink-edge-console.exe
  putty\
    plink.exe      (PE32+ / Windows CUI)
    pscp.exe       (PE32+ / Windows CUI)
    puttygen.exe   (PE32+ / Windows GUI)
    LICENSE.txt    (PuTTY 0.85, MIT)
```

v1 开发包放在 `bin\putty\`。包内**不再有** `ssh\` 目录，`verify_v2_packages.py` 会拒绝仍带
`ssh/` 的归档。

来源与固定：`tools/putty.lock.json` 锁定 PuTTY `0.85`、源码包 URL 与 sha256；
`tools/build_putty.py` 用 MinGW 交叉编译、`strip`，并校验 PE 形态与导入表（只允许系统 DLL）。
CI 的 `build-putty` job 产出后缓存给 `windows-export` 使用。

## 4. 运行时行为

引擎选择（`putty_resolve.engine_choice`）：

* 非 Windows → 恒为 `openssh`（Linux 行为不变）；
* Windows → 默认 `plink`；`COGLINK_SSH_ENGINE=openssh` 可强制回退。

plink 定位顺序：`COGLINK_PLINK_BIN` → `<exe>\putty\plink.exe` → `<exe>\bin\putty\plink.exe`
→ `_MEIPASS\putty\plink.exe` → PATH。命中后用 `plink -V` 探测（必须出现 `Release 0.xx`），
探测结果按 `(mtime, size)` 缓存；探测失败视为不可用并回退。

plink 执行（`PlinkEngine.build_argv`）：

```text
plink -batch -ssh -P <port> -l <user> [-i <ppk>] [-pwfile <file>] [-hostkey <SHA256:...>] <host> <command>
```

* 口令绝不进 argv：写入 `<state>/ssh/run/coglink-pw-*.txt`（0600，无 BOM），本次任务结束即删；
* 私钥：plink 只认 PPK，先用 `puttygen <key> -o <staging> -O private` 转换，按私钥内容哈希
  缓存在 `<state>/ssh/putty/ppk`（0600）；缺 `puttygen.exe` 报 `puttygen_missing`，转换失败报 `ppk_failed`；
* 主机密钥：给了 `known_hosts` 就按主机名取出公钥 blob 算 `SHA256:` 指纹并用 `-hostkey` 钉住
  （`details.known_hosts = pinned | host_not_found`）；没给则走两段式——首次 `-batch` 失败时从
  stderr 解析 `SHA256:...`，带 `-hostkey` 重试一次（`details.hostkey_retry = true`）；
* `ConnectTimeout` 缺失：plink 没有这个开关，改为执行前做一次 TCP 预探测
  （`COGLINK_SSH_CONNECT_PROBE=off` 可关），失败直接报 `connect_probe_failed`，不浪费一个任务超时；
* 失败归类（`PlinkEngine.classify`）：超时 → `timeout`；主机密钥 → `handshake_failed`；
  `Access denied` / `No supported authentication method` → `auth_failed`；其余 → `remote_failed`。
  plink 不支持 `-o HostKeyAlgorithms=...` 这类 OpenSSH 方言，放宽握手算法的兼容重试仅由 OpenSSH 引擎执行。

Windows 上有口令但 plink 不可用 → 直接失败（`reason=plink_missing`）：回退的 OpenSSH 没有口令通道，
不能把「ssh.exe 存在」当成「口令能用」。

## 5. Linux 不变的部分

OpenSSH + `sshpass`（`COGLINK_SSHPASS_BIN` 覆盖，`/dev/ptmx` 检查）；askpass 相关代码、
`ssh_fetch` 下载缓存与启动预取全部删除，`--fix-ssh` 子命令一并移除（`doctor --json` 只报状态）。

## 6. doctor 契约（`checks[].id == "ssh_client"`）

恒定字段：`ok`、`engine`、`source`、`path`、`version`、`fix_command`、`candidates`。
Windows 追加 `putty = {plink, pscp, puttygen}`，plink 不可用时追加 `engine_fallback=plink_missing`；
POSIX 追加 `password_channel`、`sshpass`、`sshpass_pty`。`ssh_diag` 在 Windows 报 plink 的
`path` / `version` / `non_ascii`，POSIX `not_applicable`。

## 7. 安全边界

* 口令只以文件或 `SSHPASS` 形式存在，不落 argv、不进日志、不进知识库，用完删除；
* 主机密钥不接受"无校验连接"：要么钉指纹，要么两段式学习一次后钉住；
* `-batch` 保证任何情况下都不会挂起等交互输入；
* pscp 的传文件说明只给方法，不代存口令与指纹；示例里的口令文件必须在同一条 `exec` 末尾删除。

## 8. 回滚

* 单个现场：`COGLINK_SSH_ENGINE=openssh` + 系统 `ssh` 在 PATH 上即可回退（无口令能力）；
* 整体：回退本提交即恢复 R25 的随包 OpenSSH（`tools/fetch_openssh.py` 与 askpass 同步恢复）。

## 9. 验收

1. `uv run --frozen ruff check .`、`uv run --frozen mypy src`、`uv run --frozen pytest` 通过；
2. CI `build-putty` + `windows-export` 绿，Windows 归档内恰好有 `putty/` 四文件、无 `ssh/`；
3. Windows 真机：`putty\plink.exe -V` 报 `Release 0.85`；`doctor --json` 的 `ssh_client` 为
   `engine=plink` 且 `putty` 三项齐全；口令、私钥、首连两段式、pscp 传文件四条路径各跑一次；
   `docs/delivery/Windows-验收清单.md` 勾选完成。
