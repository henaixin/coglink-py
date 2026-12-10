# R25 · Windows edge 的 ssh 可用性收口（内置 + 按需修复 + skill 编排）

> **Windows 部分已被 `specs/R28-windows-plink.md` 取代（2026-12-10）**：Windows 包不再内置
> OpenSSH/askpass，改内置 PuTTY（plink/pscp/puttygen）。本文的 Linux 与历史结论仍然有效。
>
> 触发：现场 `ljb_call(action="ssh_exec", …)` 返回 `E_TASK_FAILED`，message `ssh 无法启动`，
> `details.reason = FileNotFoundError`、`source = edge_agent`。
> 状态：**已实现（R25 交付）；Windows 部分自 R28 起由内置 PuTTY 取代**，§13 探针仍可用于排查
> 基线：1.4.2.6（R26 macOS 首发）· 目标版本 **1.4.2.6 同版一起出**（§10）· 日期 2026-12-08

## 〇、决策记录（2026-12-08，负责人已定）

| # | 问题 | 决定 | 影响章节 |
|---|---|---|---|
| D1 | 是否引入 PuTTY/plink 作为第二引擎 | **本轮不做**；先抽 `Engine` 接口与 `details.engine` 预留，下一轮可无协议改动接入 | §6.4、§2 |
| D2 | "老设备算法不兼容"怎么办 | **不做换引擎，做握手失败降级重试**：同一候选放宽算法重试一次，再换下一候选；可用 `COGLINK_SSH_LEGACY=off` 关闭 | §6.3 |
| D3 | 密码认证通道 | **随包一个 `coglink-askpass.exe`**（~15 KB，读环境变量写 stdout）；不再使用 `.bat` | §8 |
| D4 | 自愈下载放在哪里 | **移出 `ssh_exec` 请求路径**：启动预取 + `coglink-edge doctor --fix-ssh`；请求路径只读缓存、不联网 | §5 |
| D5 | 下载开关 | 保持**无配置开关**；补运行期镜像覆盖 `COGLINK_SSH_MIRROR` | §5.5 |

> D3 的连带收益：Win10 自带的 7.7 老实现是"只要设了 `SSH_ASKPASS` 就无条件使用"，
> 而它不能执行 `.bat`。换成 `.exe` 之后，**7.7 的密码认证反而可用**——原稿
> "指向 7.x 密码路径会失效"的结论作废，改为真机必测项（§11.2）。

---

## 一、根因

`ssh_exec` 在**被控端本机**起 `ssh` 子进程，argv 是 OpenSSH 方言（`StrictHostKeyChecking=accept-new`、
`ConnectTimeout`、`UserKnownHostsFile`、`-i`、`SSH_ASKPASS` 密码通道），见
[`ssh_exec.py`](../src/coglink/edge/ssh_exec.py) 的 `build_argv`。Windows 默认**不带** OpenSSH 客户端
（Win10 1809+ 是可选的"功能"，默认未安装），于是 `Popen` 直接 `FileNotFoundError`。

三个必须写清的易混点：

1. 用户能 ssh 到 edge，只证明**发起侧**有 ssh；`ssh_exec` 用的是**被控端自己**的 ssh。
2. 传参补不了：动作参数里没有 ssh 路径，运行中的 edge 进程环境也改不了。
   所以"下载一个 ssh.exe 就能用"不成立，必须由 edge 自己决定用哪个 ssh。
3. **"版本不匹配"不是一种失败，是四种**：只有 `missing` 能靠"下载"解决；
   `not_executable` 换到别处也还是被拦，`handshake_failed` 是算法问题——下载同一个东西没用。

   | 现象 | 归类 | 谁来解 |
   |---|---|---|
   | 文件不存在 / 缺 DLL / 被 EDR 拦 | `missing` / `not_executable` | A（内置）、B（修复）、C（skill） |
   | `ssh -V` 起不来或超时 | `unusable` | 换下一候选；缓存损坏则 B |
   | 版本低于能力要求（如 Linux askpass 需 8.4+） | 能力位不足 | 降级能力位或换候选，**不是下载** |
   | 握手协商失败（`no matching …`） | `handshake_failed` | §6.3 降级重试 / 换候选，**不是下载** |

"服务/计划任务拿到启动时 PATH 快照"只作为**次因**记录：Windows 侧当前没有服务安装
（见 [`BUILD-WINDOWS.md`](../ops/windows/BUILD-WINDOWS.md) §五），现场是用户会话里手动起 edge，
PATH 继承用户环境；主因是**没装**。

## 二、目标与非目标

**目标**：官方 Windows edge 包在未安装 OpenSSH 的机器上开箱即可用 `ssh_exec`（密钥、密码、agent
三种认证）；离线现场、EDR 拦截、无管理员三种最坏情况下都有确定的下一步；不依赖现场手工安装。

**非目标**：plink/PuTTY 适配（D1，本轮只留 `Engine` 接口）；Linux/ARM64 内置（假定发行版自带
openssh-client）；新增 MCP 工具、错误码、WS 消息；把密码放进 argv；交互式 shell/PTY。

**Win7/XP 明确不做**：OS 下限来自 CPython 3.12（官方 Win8.1+）与 PySide6（Win10 1809+），
不是"有没有窗口"。`edge-console` 与窗口版只差 `--windowed`
（[`build.py`](../tools/build.py) L203），产物里照样打 PySide6，`console` 版救不了 Win7。

## 三、三层机制（A / B / C）

| 层 | 做什么 | 离线可用 | 要管理员 | 要重启 edge | 定位 |
|---|---|---|---|---|---|
| **A 随包内置** | `bin/ssh/`（ssh + libcrypto + askpass.exe）随 edge 包交付，解析顺序里优先 | ✅ | ❌ | ❌ | 主力 |
| **B 按需修复** | 启动预取 + `doctor --fix-ssh`：固定版本 + 固定 sha256 下载并缓存 | ❌ | ❌ | ❌ | 兜底（覆盖"A 的文件被杀软删了"） |
| **C skill 编排** | 失败后由 agent 走**确定性命令**（`doctor --fix-ssh`），不可用时才用哈希固定的下载脚本 | ❌ | 视路径 | ❌ | 最后手段 |

三层是**降级链**，不是并列开关：A 命中就结束；A 不可用 → B 由启动预取或 `doctor` 显式执行；
B 也失败 → 错误里给 C 的步骤。**`ssh_exec` 请求路径内不联网**（D4）：未命中缓存直接失败并给下一步。

A 的落点是 **exe 同级 `bin/ssh/`，不进 onefile**：不进 `%TEMP%`，绕开 WDAC/AppLocker 常禁的
temp 执行；现场可单独替换 ssh 而不重发 edge；每次启动不多解压 3.3 MB。

## 四、A：随包内置

### 4.1 包内布局

落点规则只有一条：**`<edge.exe 所在目录>/ssh/`**。两条交付链路的包布局不同（v1 把 exe 放在
`bin/`，v2 的 edge 包是扁平的），所以同一个规则落成两种目录，解析器不用分支：

```
# v1（make_bundle，开发/内部）
CogLink-Edge-<v>-windows-x86_64/bin/
├── coglink-edge.exe
├── coglink-edge-console.exe      # 已有，不改
└── ssh/                          # 新增 —— exe 同级
    ├── ssh.exe                   # 1,500,960 B
    ├── libcrypto.dll             # 1,801,032 B
    ├── coglink-askpass.exe       # ~15 KB，源码见 §4.3（不是 .bat）
    ├── LICENSE.txt
    └── NOTICE.txt

# v2（export_edge_v2，site-first 实际交付）
CogLink-Edge-<v>-windows-x86_64/
├── coglink-edge.exe
├── coglink-edge-console.exe
├── ssh/                          # 新增 —— exe 同级
│   └── （同上 5 个文件）
├── manifest.json
└── SHA256SUMS
```

> **v2 必须一起改**：Windows 现场拿到的是 v2 包（`export_edge_v2` 产出），只改
> `make_bundle` 等于 A 层根本没发出去。`verify_v2_packages` 的 Windows 精确文件集也
> 要加这 5 个文件，否则校验器会判"多出来的文件"。

`ssh.exe` 与 `libcrypto.dll` 必须在**同一目录**：导入表里写的是裸名 `libcrypto.dll`，
Windows 先查可执行文件所在目录，同目录布局是唯一稳妥形态（已用 PE 导入表复核：
只有 `libcrypto.dll` + USERENV/CRYPT32/WS2_32/Secur32/KERNEL32/USER32/ADVAPI32/NETAPI32）。

### 4.2 构建期取回

`tools/fetch_openssh.py`（新增）：

- 固定版本 `10.4.0.0p1-Preview`、固定资产名 `OpenSSH-Win64.zip`、
  **大小 6,021,393 B + sha256 `b67ff8becd203502190ec42ac7787c24c2cd3325ed7700485fe7a1c83d2a7957`** 双校验；
  这两个值已本地独立下载复核，与 GitHub Release API `assets[].digest` 一致。
- 源顺序：`COGLINK_OPENSSH_MIRROR` 前缀（公司自建源，未设则跳过）→ `https://gh-proxy.com/` 前缀
  → `github.com` 直连。前缀其后接 `<tag>/OpenSSH-Win64.zip`。
  实测（2026-12-08，国内网络）：gh-proxy ≈ 960 KB/s 可用，github 直连 20 s 零响应。
- 缓存：`build/openssh/win64/`，命中即 0 网络；**缓存命中也重算 sha256**（3.3 MB，几毫秒）。
- 单源预算 45 s，低吞吐 6 s 快速失败；全部失败 → 构建失败（不允许静默降级发版）。
- `--openssh=required|skip`：release 构建默认 `required`；`skip` 仅供 dev 构建，
  且必须在 `dist/` 旁留 `openssh-skipped.txt` 标记，避免"以为带了其实没带"。

> **调用者**：CI 的 `build-askpass` job 在 Ubuntu 上用 MinGW 产出 askpass artifact；
> `windows-export` job 取回该 artifact，运行 `tools/fetch_openssh.py`，再把两者交给
> `export_edge_v2 --ssh-dir`。编译包不携带 ssh payload，`make_build_kit.py` 不参与这条交付链。

`tools/make_bundle.py`：Windows edge 打包时把上面 5 个文件复制进 `pkg/bin/ssh/`，
`_required()` 增加 `bin/ssh/ssh.exe`、`bin/ssh/libcrypto.dll`、`bin/ssh/coglink-askpass.exe`、
`bin/ssh/LICENSE.txt`、`bin/ssh/NOTICE.txt` 五条断言（归档自校验会因此直接挡住"漏打 ssh"的包）。

### 4.3 `coglink-askpass.exe`（为什么不是 `.bat`）

**证据**：Windows 版 OpenSSH 的 askpass 由 ssh 自己拉起。老实现（Win10 自带 7.7 一档）
是 `CreateProcess(NULL, "\"<askpass>\" \"<msg>\"")` —— **CreateProcess 不能直接执行 `.bat`**，
必须 `cmd.exe /c`；10.4 改走 `posix_spawnp`（二进制字符串实证），win32compat 里出现
`cmd.exe` / ` /c ` / `COMSPEC`，可能能起脚本但**未验证且跨版本不一致**。
所以 `.bat` 不能作为交付形态：现在的 `@echo off` + `echo %VAR%` 不可靠，
原稿"改成 `@type <file>`"同样不可靠。

**实现**（`tools/askpass/askpass.c`，约 30 行 ASCII）：

- 读环境变量 `COGLINK_SSH_PASSWORD`（`GetEnvironmentVariableW`，宽字符），用 `WriteFile` 写
  **stdout**：UTF-8 编码的密码 + `"\r\n"`（OpenSSH 读到 `\r` 或 `\n` 截止，两种都覆盖）；
- 读不到或长度 > 1024 B → 退出码 2，stderr 打一行 `coglink-askpass: …`（OpenSSH 会当成空密码，
  得到明确的认证失败，而不是挂住）；
- 不弹窗：`/SUBSYSTEM:CONSOLE`，父进程无控制台时不会创建窗口（真机矩阵验证）；
- 不落盘、不进 argv、不写日志；密码只在子进程环境里，父进程 `os.environ` 不被修改。

**构建**：`tools/build_askpass.py`（新增），Linux + MinGW-w64 交叉编译（与 R9 的 PuTTY 交叉编译
同一套工具链），产物 `dist/askpass/win64/coglink-askpass.exe` + 仓库内记录 sha256；
CI 里用 `objdump -p` 断言只导入系统 DLL、`PE32+ console`。

**签名**：与 `ssh.exe` 不同，我方 exe 没有 Authenticode 证书，可能触发 SmartScreen 或杀软启发式。
按 §12 处理：先发未签名版 + 手册说明，签名是独立工作包。

### 4.4 许可

`LICENSE.txt`（OpenSSH BSD）+ `NOTICE.txt`（libcrypto/OpenSSL 第三方声明）都必须随包；
`src/coglink/common/licenses.py::render_notices()` 增加"随包分发的非 Python 组件"一段，
列出 OpenSSH（10.4.0.0p1）与 OpenSSL（libcrypto）两项及版本——**这是生成
`THIRD-PARTY-NOTICES.md` 的唯一入口**，光把 NOTICE.txt 放进包里不会出现在声明文件中。

## 五、B：按需修复（不在请求路径内联网）

### 5.1 触发（两个，都不是 `ssh_exec`）

1. **启动预取**：`edge run` 启动后，若 Windows 且解析（§6）未命中 → 后台任务下载一次；
   预算 20 s、每进程一次、失败只记 `warn` 日志，不阻塞启动、不影响注册。
   `COGLINK_SSH_PREFETCH=off` 可关闭（只关预取，`doctor --fix-ssh` 仍可用）。
2. **显式修复**：`coglink-edge doctor --fix-ssh`，同步执行并打印源、耗时、落点、`ssh -V` 版本；
   `--json` 输出同样字段。退出码 0 = 可用，1 = 仍不可用。

`ssh_exec` 调用路径**只读第 5 级缓存，永不联网**：未命中直接返回失败 + 下一步（§5.3、§7.1）。
这保证了"失败是确定的、可解释的"——不会出现"用户看到超时、下载还在后台跑"的状态。

### 5.2 下载与落盘

- 落点：由 edge 配置解析出的 state 根下 `ssh/<tag>-win64/`（默认
  `%LOCALAPPDATA%\CogLink\edge\ssh\<tag>-win64\`，见
  [`config.py`](../src/coglink/common/config.py) `_platform_edge_paths`）。
  `ssh_exec` 拿不到 config（`ssh_exec_action(task, sink)` 只有两个参数），
  按 `_with_serial_config` 的先例在 [`__main__.py`](../src/coglink/edge/__main__.py) 加
  `_with_ssh_config` 注入 `cache_dir`，**不要硬编码路径**。
- 流程：`urllib.request` 取 zip → 校验大小 + sha256 → 解出 5 个文件 → 写 `stamp.json`
  （版本、sha256、取回时间、源）→ 原子 rename 目录。任何一步失败：删干净，不留半成品。
- 约束：仅 https；单源连接 20 s、总 20 s（预取）/ 120 s（`doctor --fix-ssh` 显式执行时）；
  **大小上限 8 MB**；`.part` 临时文件 + rename，禁止执行未通过校验的文件。
- 并发：进程内 `asyncio.Lock` 去重；预取与 `doctor --fix-ssh` 同时到达只下载一次。
- 镜像返回的字节必须**完全一致**：`hash_mismatch` 时换下一个源继续试；全部源都 mismatch
  才报 `hash_mismatch`（多半是镜像被改写或投毒，hint 与 `download_failed` 不同）。

### 5.3 失败语义（不加错误码）

统一 `E_TASK_FAILED`，两个**互不重叠**的字段把"拿不到二进制"和"拿到了跑不通"分开：

| 字段 | 取值 | 含义 |
|---|---|---|
| `details.reason` | `missing` / `unusable` / `not_executable` / `download_failed` / `hash_mismatch` | **解析与取回阶段**：根本没有可用的 ssh 二进制 |
| `details.failure_kind` | `handshake_failed` / `auth_failed` / `remote_failed` / `timeout` | **执行阶段**：二进制起来了，失败在协议/认证/远端 |

`details` 同时给 `engine`、`candidates`（已尝试路径清单）、`cache_dir`、`fix_command`。
`hint` 必须给出：① 已尝试的候选路径清单；② `coglink-edge doctor --fix-ssh`；③ C 的兜底命令（§7）。

### 5.4 无开关的代价（决策记录，D5）

负责人 2026-12-08 决策：**不加配置开关，找不到 ssh 就预取/修复**。记录反对意见与补偿：

- 反对：预取即联网、在客户内网会被 EDR/代理拦成"不可解释的失败"；现场没有配置面可以关掉。
- 补偿：**关闭手段不需要改代码**——`COGLINK_SSH_BIN` 指向任意 ssh（设了就不预取），
  或把 ssh 放进 PATH（第 4 级命中即不进 B）；`COGLINK_SSH_PREFETCH=off` 关掉预取
  （只保留 `doctor --fix-ssh` 的手动入口）；公司自建镜像可整体替换源（§5.5）。
- 因此配置模型、`edge.yaml.example`、部署手册都**不需要**新增字段（`extra=forbid` 不受影响）。

### 5.5 镜像

| 期 | 变量 | 语义 |
|---|---|---|
| 构建期 | `COGLINK_OPENSSH_MIRROR` | 整体替换前缀，值形如 `https://mirror.example.com/openssh/` |
| 运行期 | `COGLINK_SSH_MIRROR` | **新增**。逗号分隔、按序尝试，每项是前缀（拼 `<tag>/OpenSSH-Win64.zip`）；首项命中就不再往下走 |

运行期没有等价物时"公司自建镜像"做不到，这是原稿的漏项；补这个变量即可，仍不碰配置模型。
国内没有 PuTTY 的公共镜像（npmmirror 全量二进制索引实测无 putty/openssh），所以 D1 不做 plink
也顺带免掉了"putty 从哪下"的问题。

## 六、解析顺序（唯一事实源）

### 6.1 六级候选

| 顺序 | 候选 | 说明 |
|---|---|---|
| 1 | `COGLINK_SSH_BIN` | 运维显式覆盖；**设了就不再预取** |
| 2 | `<exe 目录>/ssh/ssh.exe` | A 的落点（v1 = `bin/ssh/`，v2 = 包根 `ssh/`）；Linux 包同样查 `ssh/ssh`，不存在则跳过 |
| 3 | `sys._MEIPASS/ssh/ssh.exe` | 兼容 onedir/将来改 onefile 的形态（源码运行时为 `None`，跳过） |
| 4 | `shutil.which("ssh")` / `("ssh.exe")` | 命中后必须过 §6.2 探测（Windows 上 App Execution Alias 会给出假 `ssh`） |
| 5 | `<state 根>/ssh/<tag>-win64/ssh.exe` | B 的缓存；**每次调用都重新看一眼**（agent 修完立即生效，不用重启） |
| 6 | B | 只在启动预取与 `doctor --fix-ssh` 里发生，不在 `ssh_exec` 里 |

第 5 级**不做进程级负缓存**：只有"下载尝试"是每进程一次，缓存目录的存在性每次现查。
否则 C2 让 agent 补完文件还得重启 edge，与 §7 的"不重启"冲突。

### 6.2 候选能力探测

每个候选做一次带缓存的探测（按 `(path, mtime, size)` 缓存，避免每次调用多起一个进程）：

- `ssh -V`（写 stderr，退出码 0）→ 解析 `OpenSSH_for_Windows_X.YpZ` / `OpenSSH_X.YpZ`；
  超时 3 s 或退出码非 0 → `unusable`，跳过。
- 能力位：`askpass_ok`（Windows 恒真——老实现无条件读 `SSH_ASKPASS`，新实现走上游逻辑；
  Linux 需 ≥ 8.4 或 `DISPLAY` + 非 tty）、`legacy_profile`（见 §6.3）。
- 每一次解析都回报**实际路径与版本**（info 日志 + `details` 字段），否则"官方包已内置"
  这句话现场无法自证，也无法判断升级后握手失败是不是版本差异。

### 6.3 握手失败降级重试（D2）

**只在满足全部条件时重试**：`exit_code == 255`、`stdout == ""`、stderr 命中协商失败模式
（`no matching (host key|key exchange|key type|cipher|MAC)` / `no common algorithm(s)`）。
这说明**远端命令从未执行**，重试不会造成重复副作用。

重试序列（最多 2 次，`details.attempts` 记录每一步）：

1. 当前候选 + `legacy` 参数模板；
2. 下一个候选（例如系统 7.7）+ 默认模板；
3. 仍失败 → `handshake_failed`，hint 给"该设备只支持老算法，建议 `COGLINK_SSH_BIN` 指向系统 ssh"。

`legacy` 模板**按版本选**（不能一套打天下）：

| 版本 | 模板要点 |
|---|---|
| ≥ 8.8（含内置 10.4） | `-o HostKeyAlgorithms=+ssh-rsa`、`-o PubkeyAcceptedAlgorithms=+ssh-rsa`（8.5+ 的名字） |
| 7.x–8.4 | 这些选项名/`+` 语义未必成立；7.7 本来就默认允许 `ssh-rsa`，模板退化为空（不加参数） |

`COGLINK_SSH_LEGACY=auto|off`（默认 `auto`）控制是否允许降级；用 env 而不是配置项，
保持 `extra=forbid` 不变。命中降级时 `details.legacy_fallback=true`，日志记明放宽了哪一项。

### 6.4 Engine 抽象（D1 的预留）

本轮只有一个实现，但接口先立好，下一轮加 plink 不改解析链：

```python
class Engine(Protocol):
    name: str                     # "openssh"（本轮唯一值）
    def build_argv(self, params: SshParams, *, legacy: bool) -> list[str]: ...
    def classify(self, exit_code: int, stdout: bytes, stderr: bytes) -> FailureKind: ...
```

- `build_argv` 保持**纯函数**：ssh 路径由 `ssh_exec_action` 解析后注入
  （`build_argv(params, ssh=..., legacy=...)`），不要在 `build_argv` 里做 I/O，
  否则现有"argv 快照"单测（`tests/unit/test_action_ssh_exec.py`）全要重写。
- 结果与错误都带 `details.engine`；`FailureKind` 承载 `handshake_failed / auth_failed /
  remote_failed / timeout`（与 §5.3 的 `failure_kind` 同一枚举），与 §6.3 的重试判据共用一处实现。
  `missing / unusable` 属于解析阶段（§5.3 的 `reason`），不经过 `Engine.classify`。

### 6.5 环境变量清单（全部不改配置模型）

| 变量 | 默认 | 作用 | 生效时机 |
|---|---|---|---|
| `COGLINK_SSH_BIN` | 未设 | 显式指定 ssh 可执行文件；**设了就跳过 B** | 每次解析 |
| `COGLINK_SSH_PREFETCH` | `auto` | `off` = 关闭启动预取（`doctor --fix-ssh` 仍可用） | 启动时读一次 |
| `COGLINK_SSH_MIRROR` | 未设 | 运行期镜像前缀，逗号分隔、按序（§5.5） | 每次下载 |
| `COGLINK_OPENSSH_MIRROR` | 未设 | 构建期镜像前缀（§4.2） | `fetch_openssh.py` |
| `COGLINK_SSH_LEGACY` | `auto` | `off` = 禁止握手失败后的老算法降级重试（§6.3） | 每次重试 |
| `SSH_ASKPASS` / `COGLINK_SSH_PASSWORD` | 内部设置 | askpass 通道；密码只进子进程环境（§8） | 每次执行 |

## 七、C：skill 编排（C1 确定性 / C2 兜底）

[`ops/packaging/skills/remote/SKILL.md`](../ops/packaging/skills/remote/SKILL.md) 与
`references/actions.md`、`references/errors.md`：

### 7.1 判定表（`details.reason` / `details.failure_kind` → 一条命令）

> C1 命令用 edge 的**绝对路径**（`<解压目录>\bin\coglink-edge.exe doctor --fix-ssh`）：
> `coglink-edge` 通常不在被控端的 PATH 里，而 `exec` 的 `cwd` 是启动目录、不可假定。

| 字段值 | 动作 |
|---|---|
| `reason=missing` / `reason=unusable` | 先 `exec` 跑 `coglink-edge doctor --fix-ssh`（C1），成功后再试一次 `ssh_exec` |
| `reason=download_failed` | 离线或代理拦：`exec` 查 `Get-WindowsCapability -Online -Name OpenSSH.Client*`，有管理员则 `Add-WindowsCapability`；否则走 C2 预置 |
| `reason=hash_mismatch` | **停止并报告**（镜像被改写/投毒），不重试、不换源硬上 |
| `reason=not_executable` | EDR 拦：报告给现场安全团队，用 `COGLINK_SSH_BIN` 指向已放行的 ssh |
| `failure_kind=handshake_failed` | 老设备：`COGLINK_SSH_BIN` 指向系统 ssh（7.7）后重启；或确认 `COGLINK_SSH_LEGACY` 未被设为 `off` |

### 7.2 C2：agent 兜底（哈希写死，不由模型发挥）

只在 C1 不可用（旧版本没有 `--fix-ssh`）时启用，且步骤固定：

```powershell
$u = "https://gh-proxy.com/https://github.com/PowerShell/Win32-OpenSSH/releases/download/10.4.0.0p1-Preview/OpenSSH-Win64.zip"
Invoke-WebRequest -Uri $u -OutFile "$env:TEMP\ossh.zip" -UseBasicParsing
(Get-FileHash "$env:TEMP\ossh.zip" -Algorithm SHA256).Hash   # 必须等于 b67ff8be…d2a7957，否则停
Expand-Archive "$env:TEMP\ossh.zip" -DestinationPath "$env:TEMP\ossh" -Force
# 只复制两个文件到缓存目录（§5.2 的落点）；不写 PATH、不改 PATH、不重启
```

`size = 6,021,393` 也写进 skill。比对不过就停并报告，**不重试别的源**。

### 7.3 禁止项与口径修正

- **禁止**让 agent 自己编下载源/版本，或把 exe 丢进 PATH——绕过哈希校验属于供应链风险；
- 现有误导口径要改三处：SKILL.md L54、`references/actions.md` L102-105（"被控端必须装了 ssh 客户端"）、
  `references/errors.md` L33（`reason` 字段名与取值）；统一改为"官方包已内置；失败先看
  `doctor` 的 `ssh_client` 项，再按 §7.1 判定表走"。

## 八、密码通道（`SSH_ASKPASS` → `coglink-askpass.exe`）

现状：[`ssh_exec.py`](../src/coglink/edge/ssh_exec.py) 的 Windows askpass 是
`@echo off` + `echo %COGLINK_SSH_PASSWORD%`。两层问题：cmd 会展开 `%VAR%` 并解释 `& | < > ^`；
更根本的是 **Windows 上 ssh 可能根本起不来这个 `.bat`**（§4.3）。今天没爆只是因为
Windows 上 ssh 起不来、这条路径从未真正跑到。

修法：

- POSIX 不变（`sh` 脚本 + `printf`，`SSH_ASKPASS_REQUIRE=force`）；
- **askpass 独立解析**，不跟着 ssh 候选走：`<exe 目录>/ssh/coglink-askpass.exe` → B 的缓存目录
  → 都没有则密码认证直接失败（`reason=missing`，hint 指向 `doctor --fix-ssh`）。
  这样 `COGLINK_SSH_BIN` 指向系统 7.7 时，密码认证仍然能用随包的 askpass.exe；
- Windows 改为 `SSH_ASKPASS=<ssh 目录>/coglink-askpass.exe` + `SSH_ASKPASS_REQUIRE=force`
  + `DISPLAY=:0`（两代实现的安全交集：老实现只认 `SSH_ASKPASS`，新实现按上游逻辑处理）；
- 密码仍然只在子进程环境里，argv 里永远没有明文；父进程 `os.environ` 不被改写；
  子进程结束即消失，无临时文件、无残留；
- 参数校验补一条：`password` 超过 1024 B 直接 `E_INVALID_PARAMS`
  （OpenSSH 的 Windows 分支只读 1024 字节，超长会被静默截断，等于改了密码）。

单测用合成密码覆盖 `a&b%PATH%c`、`p@ss"word`、结尾空格、中文、超长（≥ 256 B 与 >1024 B 各一）；
`askpass.c` 的逻辑无法在 Linux 单测里跑（PE），只在真机矩阵与 `verify-windows.ps1` 里验，
这一点写进验收，不假装覆盖。

## 九、子进程与自检

- Windows 起子进程补 `CREATE_NO_WINDOW`（[`process.py`](../src/coglink/edge/process.py)），
  与现有 `CREATE_NEW_PROCESS_GROUP` 按位或：windowed edge 起 console 子系统的 `ssh.exe`
  会在客户桌面弹黑窗（`ssh.exe` 实测 `PE32+ subsystem=3`）。
- `coglink-edge doctor` 增加检查项 `ssh_client`：解析路径、版本、来源（`env|bundled|path|cache|none`）、
  预取状态；失败时给 `fix_command`。**该项不参与 `verdict`**：注册正常的设备不该因为没 ssh 显示 `blocked`。
- 连带改动（原稿漏了，不改会当场炸）：
  - `_doctor_next_action(checks)` 是 `device, outbound, registered = checks` 的三元解包，
    加第 4 项会 `ValueError` → 改为按 `id` 取值；
  - `tests/unit/test_edge_commands.py:172` 断言 `set(checks) == {device_file, outbound_center, registered}`
    → 同步更新；
  - `doctor` 新增 `--fix-ssh` 分派（CLI 参数，不动工具面、不动错误码、不动协议）。

## 十、改动清单

| 文件 | 改什么 | 层 |
|---|---|---|
| `tools/askpass/askpass.c` | 新增：~30 行 ASCII，读 env 写 stdout | A |
| `tools/build_askpass.py` | 新增：MinGW 交叉编译（`x86_64-w64-mingw32-gcc`）+ 自检（导入表/子系统/sha256）；**本机无 MinGW 时给出可读错误而不是崩** | A |
| [`.github/workflows/export-center-bundles.yml`](../.github/workflows/export-center-bundles.yml) | `build-askpass`（Ubuntu + MinGW）产出 artifact；`windows-export` 取 artifact、取回 OpenSSH 并调用 `export_edge_v2 --ssh-dir` | A |
| [`tools/fetch_openssh.py`](../tools/fetch_openssh.py) | 由 `windows-export` 在导出前调用，取回并校验固定版本的 OpenSSH，再以 `--check` 复核，供 `--ssh-dir` 装配 | A |
| [`tools/make_bundle.py`](../tools/make_bundle.py) | 从 `build/openssh/win64/` 复制到 `bin/ssh/`、`_required()` 五条断言、缺文件即失败（不联网） | A |
| [`tools/export_edge_v2.py`](../tools/export_edge_v2.py) | **v2 交付链**：Windows 包写 `ssh/`（5 个文件），`_assert_exact_tree` 与 `_package_mode` 同步；`--ssh-dir` 缺省不启用 | A |
| [`tools/verify_v2_packages.py`](../tools/verify_v2_packages.py) | Windows 精确文件集加 `ssh/` 5 项；`ssh.exe`/`coglink-askpass.exe` 0755、`libcrypto.dll` 0644 | A |
| [`src/coglink/edge/ssh_exec.py`](../src/coglink/edge/ssh_exec.py) | 解析注入、`Engine` 接口、askpass 换 exe、legacy 重试、失败 hint/details | A/B/C |
| `src/coglink/edge/ssh_resolve.py` | 新增：候选解析 + 带缓存的 `-V` 探测 + 能力位（纯函数 + 可注入） | A |
| `src/coglink/edge/ssh_fetch.py` | 新增：运行期下载器（纯函数 + 可注入 opener，便于单测） | B |
| [`src/coglink/edge/process.py`](../src/coglink/edge/process.py) | Windows `CREATE_NO_WINDOW` | A |
| [`src/coglink/edge/commands.py`](../src/coglink/edge/commands.py) | `doctor` 增 `ssh_client`（非阻断）+ `--fix-ssh` + `_doctor_next_action` 按 id 取值 | A/B |
| [`src/coglink/edge/__main__.py`](../src/coglink/edge/__main__.py) | `_with_ssh_config` 注入 `cache_dir`、启动预取、`--fix-ssh` 分派 | A/B |
| [`src/coglink/common/licenses.py`](../src/coglink/common/licenses.py) | `render_notices()` 增加"随包分发的非 Python 组件"段（OpenSSH + OpenSSL） | A |
| `tests/unit/test_action_ssh_exec.py` | 六级顺序、legacy 重试判据、askpass 对抗密码、argv 快照不变 | A/B |
| `tests/unit/test_ssh_resolve.py` | 新增：候选顺序、`_MEIPASS` 三态、探测缓存、假 `ssh` 探活 | A |
| `tests/unit/test_ssh_fetch.py` | 新增：哈希不符/大小超限/超时/非 https/并发去重/原子落盘 | B |
| `tests/unit/test_build_edge_config.py` | `bin/ssh/` 断言 + 不联网 fixture + `skip` 标记 | A |
| `tests/unit/test_edge_commands.py` | doctor 第 4 项与 `--fix-ssh` 分派 | A/B |
| [`ops/packaging/skills/remote/`](../ops/packaging/skills/remote/SKILL.md) | §7 判定表、C1/C2 命令、改掉 L54 口径 | C |
| [`ops/packaging/skills/remote/references/`](../ops/packaging/skills/remote/references/actions.md) | `actions.md` L102-105、`errors.md` L33 口径 | C |
| [`docs/deployment/交付与部署手册.md`](../docs/deployment/交付与部署手册.md) | "v2 edge 运行与排障"加 ssh 章节：内置说明、镜像实测表、排查顺序（`doctor` → `doctor --fix-ssh` → `COGLINK_SSH_BIN` → §7.1） | A/B/C |
| [`ops/windows/verify-windows.ps1`](../ops/windows/verify-windows.ps1) | 包内 `bin/ssh/ssh.exe -V`、`coglink-askpass.exe` 冒烟 | A |
| [`docs/workflow/项目状态.md`](../docs/workflow/项目状态.md) | D1–D5 决策表、本文件与最后更新 | 全部 |

版本：**随 1.4.2.6 一起出**（R26 的 macOS 首发同版，代码版本已经是 1.4.2.6，本轮**不再 bump**）。
改动只落在 Windows edge 包，Linux / macOS 包不受影响；但 `release.yaml` 的 version 是全局的，
所以发版时仍是"全组件同版本号重出"。版本号四处一致：`pyproject.toml`、`release.yaml`、
`release-v1.yaml`（`make_bundle._version()` 读的是这一份）、`src/coglink/__init__.py`；
`release.yaml` 共 11 个 component（R26 后），`verify_v2_packages.py` 全部校验、无子集开关，
"只重出 Windows edge"需要额外的变体与发布规范条目，本轮不做。

## 十一、验收判据

> 可逐项勾选的执行版见 [`docs/delivery/Windows-验收清单.md`](../docs/delivery/Windows-验收清单.md)
> （含已完成的 Linux 预检证据、CI 前置条件与结论模板）。

### 11.1 静态门禁（可自动化，必须全绿）

- `ruff check .`、`mypy src` 通过；单测基线 **1529** + 新增用例全过（实测基线 1529）。
- `make_bundle` 归档自校验含 `bin/ssh/` 五条；取回/askpass 产物缺失时构建**失败**（不发版）。
- 构建期**不联网**：`make_bundle` 在有网/无网环境下产出必须一致（fixture 用假 payload）。
- 冻结检查：17 个 MCP 工具、46 个错误码、WS 信封均不变；`edge.yaml` 模型不变。

### 11.2 Windows 真机（未跑 = 未验收，禁止写成已完成）

| 场景 | 判据 |
|---|---|
| Win10 22H2 / Win11 24H2 / Server 2022，**均未安装 OpenSSH 客户端**（`where ssh` 为空） | 解压即用：`ssh_exec` 成功，日志无 `ssh_exec 无法启动` |
| 密钥认证 / agent 认证 | 连接 + 执行 + 退出码透传 |
| **密码认证** | 成功；密码 `a&b%PATH%c`、`p@ss"word`、结尾空格、中文、>256 B 不失败；>1024 B 报参数错 |
| **7.7 + askpass.exe** | 系统 7.7 上密码认证同样成功（D3 的连带收益，必须实测） |
| 断开网络（离线） | `E_TASK_FAILED` + `reason=missing` + hint 含 `doctor --fix-ssh`；**不挂死**（< 5 s 返回，因为请求路径不联网） |
| 启动时无网、之后恢复 | 预取失败不影响启动；`doctor --fix-ssh` 手工执行成功 |
| Defender + 一台企业 EDR | `bin/ssh/*.exe` 不被拦；windowed edge 起 ssh **不弹控制台窗口**；askpass 也不弹 |
| 只读/受限用户目录 | 缓存目录不可写时预取降级为 `download_failed`，不崩溃；`ssh_exec` 仍能用 §7 的下一步 |
| 老设备（只支持 `ssh-rsa`/SHA-1） | 10.4 首次 `handshake_failed` → legacy 重试成功；与系统 7.7 结果对比写进手册 |

### 11.3 实现前置探针（做代码之前先跑，见 §13）

askpass.exe 与 `bin/ssh/` 多文件布局各跑一次；**askpass.exe 在 10.4 与 7.7 上都起不来，
则 §8 方案重做**（退回"本轮只交付密钥/agent 认证"），此时 A 只承诺密钥认证。

## 十二、风险与回滚

| 风险 | 处理 |
|---|---|
| 杀软/EDR 拦 `bin/ssh/ssh.exe` 或未签名的 `coglink-askpass.exe` | ssh.exe 带 Microsoft 签名（已复核）；askpass 未签名是已知缺口，真机矩阵必测；被拦则 `not_executable` + §7.1 |
| 上游换 tag/篡改 | 双校验（大小 + sha256）挡住；换版本必须同时换哈希，写在本文件与脚本常量里 |
| 10.4 的算法策略比系统 7.7 更严，老设备握手失败 | §6.3 legacy 重试 + `COGLINK_SSH_BIN` 回退系统 ssh；两者都失败再考虑下一轮的 plink |
| legacy 降级被安全团队质疑 | 只在"命令未执行"的协商失败时触发、最多 2 次、`details.legacy_fallback=true`、`COGLINK_SSH_LEGACY=off` 可关 |
| 启动预取被审计质疑（无提示联网） | 无配置开关是决策（D4/D5）；口径：仅 Windows、仅解析未命中、固定哈希、每进程一次、20 s 预算、日志留痕 |
| 未做 plink，某类老设备两条路都不通 | D1 明确接受这个缺口；`Engine` 接口已预留，下一轮加 plink 不动协议 |
| 回滚 | A：删 `bin/ssh/` 与解析第 2/3 级；B：删 `ssh_fetch.py`、预取与 `--fix-ssh`；C：文档回退；legacy：`COGLINK_SSH_LEGACY=off`。四者互不依赖，可单独回退 |

## 十三、附：现场探针（可直接粘到 Windows）

```powershell
# 0) 现状：期望找不到
where.exe ssh

# 1) 两文件布局能否起来（只放 ssh.exe + libcrypto.dll 到独立目录）
Expand-Archive OpenSSH-Win64.zip -DestinationPath C:\probe\ossh -Force
$d = "C:\probe\mini"; New-Item -ItemType Directory -Force $d | Out-Null
Copy-Item C:\probe\ossh\OpenSSH-Win64\ssh.exe,C:\probe\ossh\OpenSSH-Win64\libcrypto.dll $d
& "$d\ssh.exe" -V                              # 期望：OpenSSH_for_Windows_10.4p1 …

# 2) 密钥认证
& "$d\ssh.exe" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=5 -o BatchMode=yes `
  -p 22 user@host "echo ok"

# 3) 密码认证：先编译/拿到 coglink-askpass.exe，**不要用 .bat**
$env:COGLINK_SSH_PASSWORD = 'a&b%PATH%c'
$env:SSH_ASKPASS = 'C:\probe\coglink-askpass.exe'
$env:SSH_ASKPASS_REQUIRE = 'force'; $env:DISPLAY = ':0'
& "$d\ssh.exe" -o BatchMode=no -o PubkeyAuthentication=no `
  -o PreferredAuthentications=password -o NumberOfPasswordPrompts=1 `
  -p 22 user@host "echo ok"

# 4) 同一段在系统 7.7（C:\Windows\System32\OpenSSH\ssh.exe）上重跑一遍 —— D3 的连带收益

# 5) 从 windowed edge 里发起，观察是否弹控制台窗口（§9）
# 6) 目标换老设备：10.4 期望 handshake_failed，加 §6.3 的 legacy 选项后重试
```

> 注意：**不要再用 `echo %VAR% > x.bat` 写 askpass**——PowerShell 的 `>` 默认写 UTF-16LE，
> 且 `%VAR%` 在 PowerShell 里不展开，得到的 `.bat` 测不出任何东西（原稿 §13 的坑）。
