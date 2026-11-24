# R9 · 本地直连（PuTTY）：ssh / scp / 串口

> 规格基线：`0a73d7c` · 状态：**已搁置（2026-11-17，暂不实施）** · 日期：2026-11-17
> 搁置原因：本机工具因人而异，暂不纳入 1.x 范围；本文件留作后续评估。
> 前置调研：[`docs/probe/2026-11-17-本地-ssh-串口-scp-选型.md`](../docs/probe/2026-11-17-本地-ssh-串口-scp-选型.md)
> 本文按"使用 PuTTY"的决策编写，不再评估 AsyncSSH 等其它实现。

---

## 0. 结论

**把 PuTTY 0.85 作为本机直连执行器，随 client 包一起构建、一起交付：**

- 二进制：`plink`（SSH 执行 + 串口）、`pscp`（SCP）、`puttygen`（OpenSSH 私钥 → PPK）。
- 落点：`bin/putty/`（与 `bin/coglink-client` 同级），**不塞进 PyInstaller onefile**。
- 调用面：`ljb_call` 新增 `coglink_host_ssh_exec` / `coglink_host_scp` / `coglink_host_serial` 三个 action，
  **不新增 MCP 工具**（工具面仍是 17 个），client 在会话解析之前拦截，center/edge 零改动。
- Skill：`coglink` 与 `remote` 增加"本机直连"分支，明确"什么时候不走 edge、调哪个 action"。
- 构建：**跟着「client 编译包」走**。`tools/release.py`（CI 入口）先跑
  `tools/build_putty.py --all`，把 **Linux + Windows 两套** PuTTY 放进
  `CogLink-Client-Build-<v>.zip`；目标机解压后跑 `build-client.sh/.cmd`，
  `make_bundle.py` 按 `--platform` 只取对应那一套放进交付包 `bin/putty/`。
  Linux 在 manylinux2014 构建（glibc 2.17 基线），macOS 在 macOS runner 上构建。

**体积**：Linux `plink 1.24 + pscp 1.22 + puttygen 0.57 ≈ 3.03 MB`，Windows（Linux 交叉编译 + strip）
`plink.exe 1.03 + pscp.exe 1.03 + puttygen.exe 0.64 ≈ 2.70 MB`（均实测）；onefile 不变，
pack 的 tar.gz 约 +1.5 MB。

---

## 0.1 已实测的证据（本机探针，非实施）

| 探针 | 结果 |
|---|---|
| Linux 源码构建 | PuTTY 0.85 源码，`cmake --build --target plink pscp puttygen` 全部成功，约 20 秒 |
| 二进制尺寸（strip） | `plink` 1,297,264 B（1.24 MB）、`pscp` 1,276,784 B（1.22 MB）、`puttygen` 580,088 B（0.57 MB） |
| 动态依赖 | `plink` 只依赖 `libc`（`ldd` 仅 libc + ld） |
| **glibc 基线** | 在本机（glibc 2.42）构建后引用到 `GLIBC_2.42` 符号；而 `dist/coglink-client` 的 bootloader 最高只引用 `GLIBC_2.14` → **必须在 manylinux2014（glibc 2.17）容器里构建 PuTTY**，否则包在老系统上起不来 |
| 未知主机密钥（`-batch`） | 退出码 1，**stderr** 打印 `ssh-ed25519 255 SHA256:...`，末尾 `FATAL ERROR: Cannot confirm a host key in batch mode`；stdout 为空 |
| 带 `-hostkey` 重试 | 连接成功，可正常执行命令 |
| 错误主机密钥 | `FATAL ERROR: Host key not in manually configured list`，拒绝连接 |
| `-pwfile` | 可用（密码不进 argv） |
| 串口（PTY 模拟） | `plink -serial <pty> -sercfg 115200,8,n,1,N` 双向通：设备→stdout、stdin→设备都成功 |
| `puttygen` 转换 | 未加密的 OpenSSH ed25519 私钥可非交互转换成 PPK |
| `pscp` | 支持 `-hostkey` / `-pwfile` / `-batch` / `-scp` / `-sftp` |
| **Windows 交叉编译** | 用 PuTTY 自带的 `cmake/toolchain-mingw.cmake` + `x86_64-w64-mingw32-gcc 13`，在 Linux 上构建 `plink/pscp/puttygen` **全部成功**；产物 `PE32+ console x86-64`，只导入 `ADVAPI32/KERNEL32/msvcrt/USER32`，版本串 `Release 0.85` |
| Windows 尺寸（strip） | `plink.exe` 1,080,320 B（1.03 MB）、`pscp.exe` 1,080,320 B（1.03 MB）、`puttygen.exe` 670,720 B（0.64 MB），合计 2.70 MB |
| Windows 交叉编译的坑 | 必须显式加 `-DCMAKE_C_FLAGS=-D__USE_MINGW_ANSI_STDIO=1`；只靠 toolchain 文件里的 `add_compile_definitions()` 不生效，`logging.c` 的 `%zu` 会被 `-Werror=format` 打断 |

> 未验证：真实 sshd 下的退出码透传与 stderr 分流（探针用的最小 Go SSH server 固定回 0、
> 合并了 stderr）；Windows 产物在真实 Windows 上执行；macOS 构建；真实 USB 串口。

---

## 0.2 与《交接说明》的交集（2026-11-17 补读）

`docs/delivery/交接说明.md` 定义了现行构建/交付边界。逐条对照：

| 交接说明的要求 | 本方案 | 结论 |
|---|---|---|
| 17 个 MCP 工具固定，不新增工具 | 只加 `coglink_host_*` action | ✅ |
| 新能力走 action（推荐），不新增 MCP 工具 | 是 action，但文档把 action 放在 `edge/`；本功能在 client 本机执行 | ⚠️ 需要在 `03` 增"local lane"例外 |
| 不新增错误码 | 复用 46 个码 | ✅ |
| 不新增配置键 | 需要 `client.local.*`（enabled / ssh_allow / spool_dir / serial_allow） | ❌ 必须先改 `11` 的配置规格 |
| 不新增 WS 消息类型 | 本地动作不经过 WS | ✅ |
| `make_bundle.py` 是**唯一**打包逻辑 | putty 只由 `make_bundle._populate()` 装进交付包 | ✅ |
| CI 入口是 `tools/release.py`，产物是 `CogLink-Client-Build-<v>.zip` | 原方案只挂在 `make_bundle`，没进编译包 | ❌ 必须改 `release.py` |
| 编译包内含明文 token，仅内部用 | 沿用 | ✅ |
| `verify_pack.py` 全 PASS | 中间包不受影响；交付包由 `make_bundle._verify()` 自检 | ⚠️ 需补 Windows 自检项 |
| 新 action 要更新 `ops/packaging/skills/remote/SKILL.md` 的 action 表 | 需要 | ✅ 计划内 |
| 安装器不猜 Agent 目录 | 只装固定 `$LIB_DIR/putty`，不碰 Agent 目录 | ✅ |

**结论**：打包/交付链路要按交接说明改成 **release.py → 编译包（两套 putty）→ 目标机
make_bundle 选一套**；执行模型（client 本机 action）是交接说明没有覆盖的新类别，必须先补
`docs/refactor/03`（action 表）与 `11`（配置），否则就是在改契约而不改规格。

---

## 0.3 备选：CLI + Skill（不动 client 代码）

**PuTTY 官方没有 MCP。** 社区有一个第三方 `putty-mcp`（wgthomas，MIT，30 个工具，
Windows 原生为主，依赖本机已装 PuTTY），但它是**独立的第二个 MCP server**：引入后
Agent 侧就有 `coglink` + `putty` 两套 MCP，30 个工具也会绕开"17 工具冻结"的验收边界。
不采用。

**CLI 路线可行**：Agent 用自己的终端工具直接调 `plink` / `pscp` / `puttygen`，
client 不改 MCP、不加 action、不加配置键，只改 Skill 与打包/安装器。

| 面 | CLI + Skill | client action |
|---|---|---|
| client/MCP 代码 | 不改 | 改（`CALL_ACTIONS` + `ClientLocal` + `local/`） |
| 契约 | 不改 | 改 `03` / `11` |
| Skill | 改（新增本机直连段落） | 改（同一段） |
| SSH / SCP | ✅ 一次性命令，够用 | ✅ |
| 串口 | ⚠️ 一次性收发可以；持续 console 很别扭 | ✅ 会话表常驻 |
| 超时/截断 | 靠 shell（`timeout` / PowerShell job） | 内建 64 KiB + 超时杀进程树 |
| 密码/主机密钥 | 靠 Skill 约束（`-pwfile` + `-hostkey`），无强制 | 配置 + 主机白名单强制 |
| 依赖 | Agent 必须有终端工具 | 只需 MCP |

**结论**：如果目标就是"SSH 执行 / SCP / 串口发一条命令看回显"，CLI + Skill 是当前
最贴合交接说明的路径（"新 Skill 只改 skills，不动代码"），建议作为 Phase 1。
如果串口需要持续会话（登录交换机、看启动日志），或者要把主机白名单做成强制策略，
再升到 client action（Phase 2）。

**注意**：CLI 路线仍需要把三件二进制放进编译包/安装包，并让 Skill 知道稳定路径
（`~/.local/lib/coglink-client/putty/plink`、`%LOCALAPPDATA%\CogLink\client\putty\plink.exe`）；
如果现场本来就装了 PuTTY，才可以做到"只改 Skill"。

---

## 1. 本轮范围

### 1.1 工作包

| 工作包 | 交付物 | 产出 |
|---|---|---|
| P9-01 | `tools/build_putty.py` + `tools/putty.lock.json`：一次编译 **linux-x86_64 + windows-x86_64 两套**（Windows 交叉），strip、校验、按 `<平台>/` 暂存 | 构建 |
| P9-02 | `tools/release.py` 把两套 `putty/` 放进编译包；`tools/make_bundle.py` 按 `--platform` 从编译包 `putty/<平台>/` 选一套，目标机不编译 | 构建 |
| P9-03 | `make_bundle._populate()`（交付包）带 `bin/putty/**`；`_required()` 列为必检。中间包的 `release.yaml` 不动 | 打包 |
| P9-04 | 交付安装器 `ops/product/install.sh` / `install.ps1` 复制 `bin/putty/` → `$LIB_DIR/putty`；中间安装器 `ops/packaging/install.sh` 不动 | 安装 |
| P9-05 | 第三方声明：`THIRD-PARTY-NOTICES.md` 增加 PuTTY（MIT）段落 + 包内 `bin/putty/LICENCE` | 合规 |
| P9-06 | `src/coglink/client/local/`：定位、进程管理、主机密钥、plink/pscp 封装、串口会话表 | 代码 |
| P9-07 | `common/config.py` 新增 `ClientLocal`；`ops/examples/client.yaml` 加样例行 | 配置 |
| P9-08 | `mcp_server.py`：`CALL_ACTIONS` + `coglink_host_*` 分流（不新增工具） | 接线 |
| P9-09 | Skill：`coglink`、`remote` 增加本机直连分支；`03` §2.1 action 表同步 | 文档 |
| P9-10 | 测试：§2 的 16 条（A 级自动化 + C 级现场） | 测试 |

P9-01～05 是构建/交付方案；P9-06～10 是 client 运行时、Skill 与契约测试。均待确认后再实施。

### 1.2 动作契约

三个 action 都由 `ljb_call` 进入，**不需要 `conn_id`**，在 client 内拦截后才决定是否碰 WS。

**`coglink_host_ssh_exec`**

```jsonc
{"host": "192.168.1.10", "port": 22, "username": "admin",
 "command": "show version",
 "auth": {"password": "***"},                          // 或 {"private_key_path": "~/.ssh/id_ed25519"}
 "timeout_ms": 30000}
```

返回与 edge 的 `ssh_exec` **同形**，Agent 不用分支：

```jsonc
{"exit_code": 0, "stdout": "...", "stderr": "", "stdout_truncated": false,
 "stderr_truncated": false, "duration_ms": 123, "timed_out": false,
 "target": "local", "host": "192.168.1.10", "host_key_fingerprint": "SHA256:...",
 "host_key_new": false}
```

**`coglink_host_scp`**

```jsonc
{"direction": "put", "host": "192.168.1.10", "port": 22, "username": "admin",
 "local_path": "fw/v3.bin", "remote_path": "/tmp/v3.bin",
 "auth": {"password": "***"}, "timeout_ms": 120000}
```

- `local_path` 相对 `local.spool_dir`，必须落在其内（realpath + `is_relative_to`），拒绝 `..` 与符号链接逃逸；
- `direction=get` 时反向拷贝，仍写回 spool_dir；
- 返回 `{bytes, sha256, local_path, remote_path, duration_ms}`。

**`coglink_host_serial`**

```jsonc
{"op": "list|open|read|write|close|transact", "port": "COM3", "baud": 115200,
 "data_b64": "...",            // write 用；也接受 data（UTF-8 文本）
 "read_ms": 1000, "max_bytes": 65536}
```

- `list`：`plink` 本身不能枚举端口，用标准库扫描——Linux 扫 `/dev/ttyUSB*`/`/dev/ttyACM*`，
  macOS 扫 `/dev/cu.*`，Windows 读注册表 `HKEY_LOCAL_MACHINE\HARDWARE\DEVICEMAP\SERIALCOMM`
  （`winreg`；非 Windows 不导入），再与 `local.serial_allow` 求交集；
- `open`：启动常驻 `plink -serial <port> -sercfg <baud>,<data>,<parity>,<stop>,<flow>` 子进程，
  按端口建会话表，空闲 5 分钟自动关闭；
- `read`：从 reader 缓冲区取，返回 `data_b64` + 尽力而为的 `text`，`truncated` 标记；
- `write`：写 stdin；
- `transact`：一次 open → write → read(read_ms) → close 的快捷方式。

**错误映射**（`ErrorSource.LOCAL_CLIENT`，46 个冻结码）：

| 场景 | code | details |
|---|---|---|
| 参数不合法 / 端口不在白名单 | `E_INVALID_PARAMS` | `field` |
| `local.enabled=false` 或找不到 putty 二进制 | `E_CAPABILITY` | `hint` 指向配置/安装 |
| 主机密钥未知（未开 TOFU）或已变化 | `E_AUTH_FORBIDDEN` | `reason=host_key_unknown|host_key_changed`，`fingerprint` |
| SSH 认证失败 | `E_AUTH_UNAUTHORIZED` | 不回显密码 |
| 串口忙 / 权限不足 / 不存在 | `E_TASK_FAILED` | `reason=port_busy|permission_denied|port_not_found` |
| 超时 | `E_TASK_FAILED` | `timed_out=true`，杀进程树 |
| 远端命令非 0 | **不是错误** | `outcome=succeeded`，`exit_code≠0`（与 edge 口径一致） |

### 1.3 配置（`client.yaml` 新增 `local` 段）

```yaml
local:
  enabled: true                       # 默认开（用户决定）；关闭后所有 coglink_host_* 回 E_CAPABILITY
  putty_dir: null                     # 空 = <client 可执行文件目录>/putty；开发态回退 .tools/putty/<平台>
  ssh_allow: ["0.0.0.0/0", "::/0"]    # 默认全放行（用户决定）；可收紧成内网 CIDR
  trust_on_first_use: true            # 首次连接：记录指纹并在结果里标注；false = 直接拒
  spool_dir: "~/.local/state/coglink/spool"
  serial_allow: ["/dev/ttyUSB*", "/dev/ttyACM*", "/dev/cu.*", "COM[0-9]+"]
  serial_max_bytes: 1048576
  timeout_ms: 30000
  max_timeout_ms: 600000
  max_transfer_mb: 512
```

`ClientConfig` 是 `extra="forbid"`，新增段必须显式建模（与现有 `tasks` / `logging` 同写法）。

### 1.4 安全闸

| 面 | 规则 |
|---|---|
| 本机执行开关 | `local.enabled` 默认 `true`（用户决定）；关闭时 `coglink_host_*` 回 `E_CAPABILITY`，不启动任何进程 |
| 主机白名单 | 解析后**所有** A/AAAA 必须命中 `ssh_allow`；默认 `0.0.0.0/0, ::/0` 全放行（用户决定），可收紧成内网 CIDR |
| 主机密钥 | client 自己维护 `state_dir/putty_hostkeys.json`，每次调用传 `-hostkey SHA256:...`；**永不**裸连。首次连接跑 `-batch`，从 **stderr** 解析 `SHA256:...`（见 §0.1），`trust_on_first_use=true` 才落盘；密钥变化时 plink 只回 `Host key not in manually configured list`，需要再做一次**不带 `-hostkey` 的探测**（只取指纹、不认证）把新指纹放进错误 `details` |
| 密码 | 只走 `-pwfile`：`state_dir/tmp/` 下 0600 文件，进程退出即删；**禁止 `-pw`**；日志只记长度/哈希 |
| 私钥 | `puttygen` 把 OpenSSH 私钥转成临时 PPK（0600，退出即删）；加密私钥需要口令，本轮不支持自动转换 |
| 串口 | 命中 `serial_allow` + 设备类型校验；同一端口独占（进程内 lock）；单次读上限 `serial_max_bytes` |
| SCP | 本地路径限制在 `spool_dir`；远端路径原样交给 pscp，不拼 shell |
| 输出 | stdout/stderr 各截断 64 KiB（与 `edge/ssh_exec.py::OUTPUT_LIMIT_BYTES` 同口径） |
| 进程 | 超时杀进程树（POSIX 进程组；Windows `taskkill /T /F`）；并发上限 4；命令正文不落日志 |
| 审计 | 每次记 action / host / port / user / duration / exit_code / 字节数 / 指纹，密码与命令正文不落 |

### 1.5 构建与打包

#### 1.5.0 现行交付链路（读码结论）

现行入口是 `build-client.sh` / `build-client.cmd`，它们只做一件事：

```text
build-client.sh / .cmd
  └─ tools/make_bundle.py --kind client --platform <linux-x86_64|windows-x86_64|auto>
       ├─ tools/build.py --only client          # COGLINK_BUILD_PLATFORM=<platform>
       │    ├─ PyInstaller onefile → dist/coglink-client[.exe]
       │    ├─ assemble.py（读 release.yaml）→ packs/coglink-client-<ver>-<platform>/
       │    ├─ verify_pack.py（49+ 项门禁）
       │    └─ package.py → dist/coglink-client-<ver>-<platform>.tar.gz  # 中间产物
       └─ _populate() → dist/pkg-client-<platform>/CogLink-Client-<ver>-<platform>/
            ├─ bin/coglink-client
            ├─ ops/product/*（install.sh / install.ps1 / uninstall.* / README / try-*）
            ├─ packs/.../{mcp,skills,LICENSE,THIRD-PARTY-NOTICES.md}
            └─ client.yaml（构建期生成，含 token 与 workspace）
       → tar.gz（Linux）/ zip（Windows）+ _verify() 自校验
```

必须按这条链路改，而不是只改 `release.yaml`。读码后的 6 个事实：

1. **`release.yaml` 只驱动中间包**（`build.py` → `assemble.py` → `verify_pack.py` → `package.py`）。
   最终交付包由 `make_bundle._populate()` 重新铺，安装器取 `ops/product/`，不是 `ops/packaging/`。
2. **交付安装器只复制 `bin/coglink-client`**（`ops/product/install.sh` 第 162 行附近），
   不复制 `bin/` 下其它文件——不改安装器，PuTTY 装不进去。
3. **`verify_pack.py` 规定交付清单只用 MD5**：`manifest.json` / `checksums.txt` 出现 `sha256`
   即失败（`tools/verify_pack.py` 第 249–292 行）。所以 `bin/putty/` 里**不能**放 `SHA256SUMS`。
4. **两个安装器都是 ASCII-only**：`make_bundle._copy_static()` 用 `encoding="ascii"` 回写
   `install.sh` / `install.ps1`，加中文会直接抛异常。
5. **体积已超标**：交付包 49 MB（发版记录），文档目标 15–30 MB、单包 ≤ 40 MB；
   PuTTY 再 +2.7～3.0 MB，只会更超，不改变"超"这个事实，但不能再叠其它东西。
6. **doc 12 §3.1 是旧形态**（wheel + `vendor/` + `install.py`），与现行 onefile + `ops/product`
   不一致；以 `build-client.sh` / `tools/make_bundle.py` 为准，doc 12 只取 §二 通用规约与 §9.4 门禁。

#### 1.5.1 "跟着编译包走"的流程

```text
# ① CI（Linux）：tools/release.py 或等价流水线
tools/build_putty.py --all
  ├─ dist/putty/linux-x86_64/{plink,pscp,puttygen,LICENCE}
  └─ dist/putty/windows-x86_64/{plink.exe,pscp.exe,puttygen.exe,LICENCE}

python3 tools/release.py --skip center
  └─ dist/1.0.0/CogLink-Client-Build-1.0.0.zip
       ├─ src/  tools/  ops/  build-client.sh  build-client.cmd
       ├─ client-token.txt
       └─ putty/{linux-x86_64,windows-x86_64}/...     # 两套都在

# ② 目标机（Windows 或 Linux）：解压编译包，跑构建脚本
build-client.sh  --platform auto        # 或 build-client.cmd
  └─ tools/make_bundle.py
       ├─ 选 putty/<platform>（找不到就报错，**不在目标机编译**）
       ├─ tools/build.py → PyInstaller（必须本机执行）
       └─ _populate() → CogLink-Client-<v>-<platform>/bin/putty/（只放本平台一套）
  → .tar.gz / .zip + _verify()
```

三条硬约束：

1. **PyInstaller 不能交叉编译**：Windows 的 client 包必须在 Windows 上装配；编译包里
   "两套 putty 都带"解决的是 Windows 构建机不用装 MinGW。
2. **目标机不编译 PuTTY**：`make_bundle.py` 只做选择与复制；编译发生在 `release.py` 的
   Linux 构建阶段（manylinux2014）。
3. **一次只装一套**：交付包里 Linux 不出现 `.exe`，Windows 不出现 ELF；两套只存在于
   **编译包**（`CogLink-Client-Build-*.zip`）里。

CI 拓扑：

| Job | 跑在哪 | 做什么 |
|---|---|---|
| `putty` | Linux | `build_putty.py --all`，产出两套到 `dist/putty/` |
| `release` | Linux | 两套塞进 `CogLink-Client-Build-<v>.zip`，与四件交付包一起发 `dist/<v>/` |
| `client-*` | Windows / Linux | 解压编译包 → `build-client.*` → 本平台安装包 |

**构建矩阵**（`tools/build_putty.py --platform <tag>`；`--all` = 当前构建机能产出的全部，
在 Linux 构建机上是 linux-x86_64 + windows-x86_64）：

| 目标 | 构建环境 | 产物 |
|---|---|---|
| linux-x86_64 | manylinux2014_x86_64 容器（glibc 2.17 基线，与现有 edge 规则一致） | `plink` `pscp` `puttygen` |
| linux-aarch64 | manylinux2014_aarch64 容器 | 同上 |
| windows-x86_64 | **Linux + MinGW-w64 交叉**（`cmake/toolchain-mingw.cmake`，已实测） | `plink.exe` `pscp.exe` `puttygen.exe` |
| macOS x86_64 / arm64 | macOS runner，`CMAKE_OSX_DEPLOYMENT_TARGET` 固定；ad-hoc/Developer ID 签名 | 同上 |

构建脚本职责：

1. 读 `tools/putty.lock.json`（0.85 + tarball SHA-256 + URL），下载到 `.cache/putty/`，
   校验后解包到 `build/putty/src`（严格读：doc 12 §一"不联网下载依赖"指安装期；若 CI 要求
   完全离线，把 tarball 放进 `vendor/putty/` 并改 lock 路径即可，见 §5 第 11 条）；
2. `cmake -B build/putty/<tag> -DCMAKE_BUILD_TYPE=Release`（Windows 额外加
   `-DCMAKE_TOOLCHAIN_FILE=cmake/toolchain-mingw.cmake -DCMAKE_C_FLAGS=-D__USE_MINGW_ANSI_STDIO=1`）
   + `cmake --build ... --target plink pscp puttygen`；
3. `strip`（ELF 用 `strip`，Windows 用 `x86_64-w64-mingw32-strip`，Mach-O 用 `strip`），
   产物写 `dist/putty/<tag>/{plink,pscp,puttygen}[.exe]` + `LICENCE`；**不写 `SHA256SUMS`**；
4. 自检：`plink -V` 必须是 `Release 0.85`；Linux 用 `objdump -T` 断言 `GLIBC_` 最大值 ≤ 2.17；
   Windows 断言 `PE32+ console` 且只导入系统 DLL；单文件 ≤ 2 MiB、三件合计 ≤ 4 MiB；
5. 失败即非零退出，不产出"半套"。

#### 1.5.2 打包改动（按现行交付链路）

本方案只改**交付链路**，不动 `release.yaml` / `tools/assemble.py` / `verify_pack.py` /
`ops/packaging/install.sh`。原因：`release.yaml` 驱动的是 CI 的中间包 `packs/`，不是交付包；
给中间包加 `bin/putty` 会牵动 20+ 个用假二进制装配的测试，还要给 `verify_pack` 增加
"可选 include" 语义，收益为零。

| 文件 | 改动 |
|---|---|
| `tools/build_putty.py` | **新增**：取源码 → cmake → strip → 自检 → `dist/putty/<tag>/` |
| `tools/putty.lock.json` | **新增**：0.85 + tarball SHA-256 + 两个目标 |
| `tools/release.py` | 编译 client 包前 `build_putty.py --all`，把两套复制进 `CogLink-Client-Build-*.zip` 的 `putty/`，并写进 manifest |
| `tools/make_bundle.py` | 交付包：按 `--platform` 选 `putty/<tag>`，`_populate()` 复制到 `pkg/bin/putty`；`_required()` 必检；找不到就报错 |
| `ops/product/install.sh` | 复制 `bin/putty/` → `$LIB_DIR/putty/`，逐个 `chmod 0755`（ASCII） |
| `ops/product/install.ps1` | 复制 `bin\putty\` → `%LOCALAPPDATA%\CogLink\client\putty`（ASCII） |
| `ops/product/README-INSTALL.txt` | 目录说明加 `bin/putty/` |
| `src/coglink/common/licenses.py` | `render_notices(include_putty=...)` 追加 PuTTY 段；client 包带，其它包不带 |

#### 1.5.3 与交付规约的冲突点

| 规约 | 冲突 | 处理 |
|---|---|---|
| MD5-only（doc 12 §9.6；`verify_pack.py` 拒绝 `sha256`） | 原方案想在 `bin/putty/` 放 `SHA256SUMS` | **删掉**；交付包只靠 `manifest.json` / `checksums.txt` 的 MD5；SHA-256 只留在仓库 `putty.lock.json` |
| 白名单（doc 12 §9.4） | 交付包的必检清单不含 putty | `make_bundle._required` 加 `bin/putty/*`（带 `.exe` 后缀）；编译包只带两套，交付包只装一套 |
| 无明文密钥 | `-pwfile` 临时文件、PPK 临时文件 | 只在运行时 `state_dir/tmp` 生成，0600，进程退出即删；**不进包** |
| 零交互 | 主机密钥首次确认 | `trust_on_first_use` 配置 + `-batch` 解析指纹，不做交互提问 |
| ASCII-only 安装器 | 安装器注释/输出加中文会炸 | 安装器新增内容全用英文 ASCII |
| 体积 15–30 MB | 交付包已 49 MB | 不新增第二个运行库；PuTTY 三件 2.7～3.0 MB |

**为什么旁挂而不是塞进 onefile**：

- onefile 每次启动解包到 `%TEMP%\_MEIxxxx`，从临时目录执行 exe 在企业 AppLocker/WDAC/EDR 下经常被拦；
- 旁挂让 onefile 体积不变（51.4 MB），PuTTY 版本、路径可排查，升级只换目录；
- 代价是安装器要复制并 `chmod`（上面已列）。

### 1.6 Skill 改动

`ops/packaging/skills/coglink/SKILL.md` 第 3 步加"本机直连分支"（放在 edge 分支之前）：

```text
若用户明确要"本机串口 / 从本机直连某台服务器 / 不走 edge"：
  coglink_host_serial(op="list") → open → read/write → close
  或 coglink_host_ssh_exec / coglink_host_scp
不调用 ljb_connect（本地动作不需要 conn_id），但仍需先完成第 1、2 步查库。
返回 E_CAPABILITY 时提示用户开启 local.enabled；返回 E_AUTH_FORBIDDEN 时把指纹给用户确认。
```

`ops/packaging/skills/remote/SKILL.md` 的"action 只有四个"表格改成"四个 edge action + 三个
local action"，并说明 `coglink_host_*` 不经过 center。

`docs/refactor/03-工具契约.md` §2.1 的 action 列表同步。

---

## 2. 验收标准

| 编号 | 判据 | test_id | 级别 |
|---|---|---|---|
| P9-001 | `coglink_host_ssh_exec` 打通真实 sshd，stdout/stderr/exit_code 与远端一致 | `tests/integration/test_local_putty.py::test_p9_001` | A |
| P9-002 | 未知主机密钥：`-batch` 拿到指纹并拒绝，`trust_on_first_use=true` 时第二次成功且 `host_key_new=true` | `…::test_p9_002` | A |
| P9-003 | 主机密钥变化：拒绝，`reason=host_key_changed`，不回退 TOFU | `…::test_p9_003` | A |
| P9-004 | 远端 `exit 7` → `outcome=succeeded` + `exit_code=7`，不映射成任务失败 | `…::test_p9_004` | A |
| P9-005 | 密码不出现在 argv / 环境变量 / 日志 / 结果；`-pwfile` 用完即删 | `tests/unit/client/test_local_putty.py::test_p9_005` | A |
| P9-006 | `coglink_host_scp` 的 `local_path` 越出 spool_dir（含 `..`、符号链接）→ `E_INVALID_PARAMS` | `…::test_p9_006` | A |
| P9-007 | 串口 PTY 上 open/write/read/close 全通，会话可跨多次调用 | `…::test_p9_007` | A |
| P9-008 | 串口不在白名单 / 非字符设备 → 拒，且不启动进程 | `…::test_p9_008` | A |
| P9-009 | 超时杀进程树：plink 及其子进程都不残留 | `…::test_p9_009` | A |
| P9-010 | 输出截断到 64 KiB，`stdout_truncated=true` | `…::test_p9_010` | A |
| P9-011 | MCP 工具数仍是 17；`CALL_ACTIONS` 含三个 `coglink_host_*`；center 的 `SUPPORTED_ACTIONS` 不变 | `tests/integration/test_mcp_surface.py::test_mcp_001` | A |
| P9-012 | 安装后 `$PREFIX/bin/putty/plink` 存在且可执行；`checksums.txt` 覆盖三个二进制；回滚后仍在 | `tests/unit/tools/test_pack_putty.py` + 真装 | A |
| P9-013 | 包内 `plink -V` 为 `Release 0.85`；三件合计 ≤ 4 MB；Windows 产物是 `PE32+ console` 且只导入系统 DLL | `test_p9_013` | A |
| P9-014 | Linux 产物 `GLIBC_` 符号上限 ≤ 2.17 | `test_p9_014` | A |
| P9-015 | Windows：`COM3` 串口 + `plink.exe` SSH 冒烟 | 手工 | C |
| P9-016 | 现场：一台交换机 console（串口）+ 一台服务器（SSH/SCP） | 手工 | C |
| P9-017 | `build_putty.py --all` 一次产出两套；linux 包装配后 `bin/putty/` 只有 ELF，windows 包只有 `.exe`，两套不混装 | `tests/unit/tools/test_build_putty.py::test_p9_017` | A |

---

## 3. 越界清单（本轮不做）

1. **不新增 MCP 工具**：工具面仍是 17 个，本地能力只走 `ljb_call` 的新 action。
2. **不改 center / edge**：`coglink_host_*` 在 client 内拦截，`SUPPORTED_ACTIONS` 不动。
3. **不做交互式 shell / PTY 会话**：只做命令执行、文件传输、串口读写；不做 `plink` 交互终端。
4. **不做端口转发、X11、Pageant 集成**：以后有需求再开。
5. **不支持加密 OpenSSH 私钥的自动转换**：`puttygen` 遇到口令会要求交互，本轮只支持未加密私钥或用户自备 PPK。
6. **不做 macOS 公证 / Windows 代码签名**：先用 ad-hoc 签名 + 文档说明；签名是发布流程的独立工作包。
7. **不做批量/并发多主机**：一次一个目标。
8. **不改安装器的交互式提问**：`local.enabled` 默认开，不新增安装期提问。
9. **不引入 pyserial/AsyncSSH 等新 Python 依赖**：本轮只用 PuTTY 二进制。

---

## 4. 覆盖缺口

- **真实硬件未验**：USB 串口（CH340/CP210x/FTDI）、交换机 console、Windows `COMx`、macOS `cu.*`。
- **真实 sshd 的退出码/流分离未验**：探针 server 太简化；P9-001 必须先补。
- **manylinux2014 构建未跑**：只在本机 glibc 2.42 上构建过，已证实会带上 `GLIBC_2.42` 符号。
- **静态 musl 构建未验**：docker + Alpine 的静态构建尝试超时，暂不作为基线。
- **Windows 已交叉编译但未在真实 Windows 上执行**：PE 结构、导入表、版本串已查；`plink.exe -V`、
  串口 `COMx`、`pscp` 仍需 P9-015 在 Windows 上冒烟。
- **macOS 构建未跑**：签名/公证流程还是纸面。
- **DTR 复位不可测**：`plink` 打开串口会拉 DTR，可能复位板卡；只能靠"保持会话常开"规避，需现场确认。
- **老设备算法**：PuTTY 对 `ssh-rsa` / `dh-group1-sha1` / `3des` 的宽容度比 OpenSSH 高，但仍需现场验。

---

## 5. 未决问题（需要你确认）

1. ~~落点~~：**`bin/putty/` 旁挂**；onefile 不变，安装器已改。
2. ~~puttygen 要不要带~~：**带**（+0.57 MB），支持未加密 OpenSSH 私钥转 PPK。
3. ~~动作命名~~：**三个 action**：`coglink_host_ssh_exec` / `coglink_host_scp` / `coglink_host_serial`。
4. ~~默认开关~~：**默认开**（`local.enabled=true`）；风险见 §6 第 3 条。
5. ~~主机密钥策略~~：**默认开** `trust_on_first_use=true` 自动记账 + 指纹审计（等价 edge 的 `accept-new`）。
6. ~~主机白名单默认值~~：**全放行** `0.0.0.0/0, ::/0`（用户决定）；风险见 §6 第 3 条。
7. **平台顺序**：linux-x86_64（当前唯一出包）→ windows-x86_64 → linux-aarch64 → macOS？
8. ~~Windows 产物来源~~：**已实测可在 Linux 用 MinGW 交叉编译**（推荐，CI 不需要 Windows runner）；
   官方 w64 二进制只作回退，若用则必须 SHA-256 固定并记录版本。
9. **版本策略**：锁 PuTTY 0.85（当前最新，2026-08），升级走人工评审？
10. **"编译包"的语义**：本文按"构建产物里两套都有、每个平台的交付包只装自己那套"设计。
    若你要的是"一个交付 zip 同时装 Windows + Linux 两套"，请明确——那需要改包命名与安装器分流，
    而且另一套二进制在目标机上根本跑不起来，不建议。
11. **PuTTY 源码 tarball 从哪来**：doc 12 §一 写"不联网下载依赖"。方案默认构建期按 SHA-256
    下载；若 CI 要求完全离线，就把 `putty-0.85.tar.gz`（2.9 MB）放进 `vendor/putty/`，
    `putty.lock.json` 改指向本地路径。两种都能落地，我倾向前者（仓库不存第三方源码）。
12. **契约先行**：交接说明要求"新能力走 edge action、不加配置键"。本功能是 client 本机
    执行，必须先在 `docs/refactor/03` 增 "local lane"、在 `11` 增 `client.local` 配置键。
    是否同意按这个例外走？不同意的话，本功能只能退回 edge（与"本机直连"需求冲突）。

---

## 6. 改动清单

| 文件 | 改动 |
|---|---|
| `tools/build_putty.py` | **新增**：下载/校验/构建/strip/自检/暂存；Windows 走 MinGW 交叉并固定 `__USE_MINGW_ANSI_STDIO=1` |
| `tools/putty.lock.json` | **新增**：0.85 + tarball SHA-256 + URL |
| `tools/make_bundle.py` | **交付入口**：按平台从 `putty/<tag>`（编译包）或 `dist/putty/<tag>`（开发态）选一套；`_populate()` 复制到 `bin/putty`；`_required()` 加条目；缺则报错、不编译 |
| `ops/product/install.sh` | **交付安装器**：复制 `bin/putty/` → `$LIB_DIR/putty` + `chmod 0755`；保持 ASCII |
| `ops/product/install.ps1` | **交付安装器**：递归复制 `bin\putty\` → `%LOCALAPPDATA%\CogLink\client\putty`；保持 ASCII |
| `ops/product/README-INSTALL.txt` / `AGENT-INSTALL.md` | 目录说明加 `bin/putty/` |
| `tools/release.py` | 编译包带两套 `putty/` + manifest |
| `docs/refactor/03-工具契约.md` | 新增 "local lane"：`coglink_host_*` 三个 action，明确不过 WS |
| `docs/refactor/11-接口与数据附录.md` | `client.local` 配置键 |
| `ops/windows/verify-windows.ps1` | 安装包 `bin/putty` 存在性 + `plink -V` + 串口/ssh 冒烟 |
| `src/coglink/common/licenses.py` | `render_notices()` 追加"随包分发的非 Python 组件"段（PuTTY 0.85 / MIT + 版权行），`licenses` 命令同步 |
| `src/coglink/client/local/` | **新增**：`locate.py` `process.py` `hostkeys.py` `putty.py` `ssh.py` `scp.py` `serial.py` `errors.py` |
| `src/coglink/client/mcp_server.py` | `CALL_ACTIONS` + `coglink_host_*` 分流（executor/session 之前） |
| `src/coglink/client/runtime.py` | 装配 `LocalTools` 并注入 `LjbTools`（`local=None` 时保持现有行为） |
| `src/coglink/common/config.py` | 新增 `ClientLocal` 与 `ClientConfig.local` |
| `ops/examples/client.yaml` | 增加 `local:` 样例（默认 disabled） |
| `ops/packaging/skills/coglink/SKILL.md` | 第 3 步加本机直连分支、失败处理、指纹确认 |
| `ops/packaging/skills/remote/SKILL.md` | action 表加三个 `coglink_host_*`，说明不过 center |
| `docs/refactor/03-工具契约.md` | §2.1 action 列表 |
| `docs/refactor/08-部署与升级.md` | 构建矩阵加 PuTTY；glibc 2.17 规则 |
| `docs/refactor/12-交付包与发布.md` | 包内 `bin/putty/`、体积、第三方声明 |
| `tests/unit/client/test_local_putty.py` | **新增** |
| `tests/integration/test_local_putty.py` | **新增** |
| `tests/unit/test_build_putty.py` | **新增**：版本锁、activate 复制、client/edge 必检清单 |
| `tests/contract/test_mcp_ljb_tools.py` | `CALL_ACTIONS` 断言更新（17 工具不变） |
| `docs/delivery/R9-*` | 变更说明 / 使用与排障 / 决策记录 |
