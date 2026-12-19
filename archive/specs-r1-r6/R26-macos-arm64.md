# R26 · macOS arm64 构建（client MCP + edge）

> **结论：本规格已放弃（2026-12-10 用户决定不再适配 macOS），本文仅存档。**
> 触发：负责人 2026-12-08 需求——client 与 edge 都要出 macOS 版本，**只出 arm64**。
> 状态：**放弃（2026-12-10 确认，不是搁置）**；macOS 构建链代码已移除，本文仅存档。
> 基线：1.4.2.4 · 目标版本 1.4.2.6（§〇 D5）· 日期 2026-12-08
> 关联：R25（Windows 内置 ssh）不改 macOS 包——macOS 自带 `/usr/bin/ssh`，解析走 PATH 即可

## 〇、决策（2026-12-08，Claude 裁决，负责人采纳）

| # | 问题 | 决定 | 关键理由 | 回滚 |
|---|---|---|---|---|
| **D1** | edge 形态 | **c：onefile + 极简 `.app` 外壳**。包内二进制与 Linux 同构，`.app` 只提供前台应用身份（Info.plist），不改校验器的二进制位置 | 把"Qt 在无 bundle 时能否拿到焦点/Dock"这个不确定项变成可控项；纯 a 把风险留给现场，纯 b 要重做包结构 | 外壳双击异常 → 退回 a：包内裸 onefile 仍在，文档写"终端 `./coglink-edge` 启动"，校验器零改动 |
| **D2** | 签名 | **c：先 ad-hoc，CI 预留可选签名+公证 step（默认关）** | Developer ID 未确认，采购是周级前置，不能卡首发；`gh release download` 不写 quarantine，ad-hoc 签过即可用 | 现场报"已损坏/无法验证"→ 先补文档（右键打开 + `xattr -dr com.apple.quarantine`）；再不行打开预留 step，只换 secrets |
| **D3** | 构建环境 | **a：GitHub 托管 `macos-14`（arm64/M1）** | 零硬件投入；发版级低频构建，200–300 分钟额度可接受 | 额度或 PySide6 打包不稳 → 退回本地 Mac 手工出包，workflow 保留但不作发布 gate |
| **D4** | 最低系统 | **macOS 13.0**（`MACOSX_DEPLOYMENT_TARGET=13.0`） | 只维护一个 runner 镜像，不为老系统另建构建环境 | 现场确有 12.x → 降到 12 并在本机 Mac 构建（runner SDK 未必能安全下探） |
| **D5** | 流水线 | **只做 v2 site-first**；v1 四包流水线不接 macOS | v1 是要退役的路径，塞进去等于同时维护两套 | 现场坚持 v1 取包习惯 → 产物挂到 v1 release 旁路目录，不改流水线 |
| **D6** | 架构 | **只 arm64**，不做 Intel/universal2 | 需求明确；universal2 让体积与 CI 时长翻倍 | 真出现 Intel 需求 → matrix 加一条 x86_64，代码零改动 |
| **D7** | 安装器 | **不带** shell 安装器；没有 systemd/`/opt`，安装器无职责 | 交付是"解压 + 双击 + 窗口保持" | 要求统一入口 → 补只做"解压到 `~/Applications` + 清 xattr"的 `install-macos.sh` |

**实施顺序（两周 / 一人）**：① 打掉唯一代码阻塞（state 目录平台分支 + 平台枚举/校验白名单 + 本机 Mac 出包，验窗口焦点/Dock/设备码）
→ ② 接 CI（macos-14 出 v2 两个包，端到端走 `gh release download` → 执行位 → 双击 → 连 center）
→ ③ 补交付面（文档、`.app` 外壳、可选签名 step）。

**本轮明确不做**：`.app` bundle 重构（安装方式/校验器二进制位置）、Developer ID 采购与公证、universal2/Intel、macOS shell 安装器、v1 流水线接入、R25、以及 17 工具 / 46 错误码 / WS 消息 / `extra=forbid` 的任何改动。

## 一、现状：卡点清单（已逐个读码确认）

| 位置 | 现状 | 后果 |
|---|---|---|
| [`make_bundle.py`](../../tools/make_bundle.py) L47 `PLATFORMS` | 只有 `windows-x86_64` / `linux-x86_64` | `--platform macos-arm64` 直接被拒 |
| 同上 L88-94 `_resolve_platform("auto")` | 非 x86_64 机器直接 `SystemExit("auto 只支持 x86_64")` | M1 上跑 `auto` 必然失败 |
| 同上 L272-289 `_required()` / L354 扩展名 | 非 Windows 一律 `tar.gz`（保留权限位，正确）；`_required` 无 macos 分支 | 产物名与断言要补 |
| [`verify_v2_packages.py`](../../tools/verify_v2_packages.py) L43-48 | `_COMPONENT_PLATFORMS` 白名单无 macos | 校验器直接判"平台不支持" |
| 同上 L59-67 | `_BINARY_PATHS` / `_EDGE_BINARIES` 无 macos 条目 | 找不到二进制即失败 |
| [`export_edge_v2.py`](../../tools/export_edge_v2.py) L73-85 | `_PLATFORM_SETTINGS[platform]` 只有 linux/linux-arm/windows | `KeyError` |
| 同上 L244-259 `_validate_binary` | 只认 ELF / PE | Mach-O 被判非法 |
| [`export_client_mcp_v2.py`](../../tools/export_client_mcp_v2.py) L67 `_PLATFORM_SETTINGS` | 同上 | `KeyError` |
| 同上 L243-249 `_validate_binary` | 只认 ELF / PE | Mach-O 被判非法 |
| [`make_client_kit.py`](../../tools/make_client_kit.py) L31 `MCP_PLATFORMS` | 只有 linux/windows | kit 打包拒绝 macos |
| [`assemble.py`](../../tools/assemble.py) L149/221/237/386 | `install.json` 与 `manifest.json` 写死 `{"os": "linux"}` | macOS 包装出来自称 linux |
| 同上 L325-333 `_PLATFORM_ONLY_FILES` | posix 分类会保留 `install.sh` | macOS 包带一个 systemd 安装器（见 §三） |
| [`config.py`](../../src/coglink/common/config.py) L891-906 `_platform_edge_paths` | 只给 `win32` 做兜底 | macOS 上 `/var/lib/coglink-edge` 不可写 → edge 起不来 |
| [`edge.yaml`](../../ops/packaging/edge.yaml) L6 | `state_dir: /var/lib/coglink-edge` | 同上 |
| [`install.sh`](../../ops/packaging/install.sh) L494 / L784+ | 写死 `"os": "linux"`、systemd 单元 | macOS 上"装服务"步骤全错 |
| [`.github/workflows/export-center-bundles.yml`](../../.github/workflows/export-center-bundles.yml) L20-30 / L473 | `platforms` 选项只有 all/linux/windows；jobs 只有 ubuntu/windows | 没有 macOS 出口 |
| [`.github/workflows/ci.yml`](../../.github/workflows/ci.yml) L73 | packaging-matrix 只有 ubuntu/windows | macOS 上没人跑测试 |
| [`release.yaml`](../../release.yaml) | 9 个 component，无 macos | 无法登记 v2 资产 |

**已经就绪、不用动的**：`release_common.host_platform()` 已返回 `macos-arm64`；
`package.zip_directory()` 已按 `S_IMODE` 写 `external_attr`（解压后执行位不丢）；
`process.py` 的 POSIX 分支（`start_new_session` + `killpg`）在 macOS 上成立；
`gui.py` 已把 darwin 当"有显示"；`export_*_v2._package_mode()` 已按平台表给 0755。

## 二、构建矩阵与产物

| 产物 | 名字 | 来源 |
|---|---|---|
| client MCP | `CogLink-Client-MCP-<v>-macos-arm64.zip` | `export_client_mcp_v2.py --platform macos-arm64` |
| edge | `CogLink-Edge-<v>-macos-arm64.zip` | `export_edge_v2.py --platform macos-arm64` |
| 开发态（非交付） | `CogLink-Edge-<v>-macos-arm64.tar.gz` | `make_bundle.py --platform macos-arm64` |

- v2 包内二进制路径沿用各导出器既有布局：client 是 `bin/coglink-client`，
  **edge 是包根 `coglink-edge`**（与 Linux edge 一致，无 `bin/` 前缀）。
  edge 只有一个二进制（macOS 不需要 Windows 的 console 变体）。
- PyInstaller 命令与 Linux 相同（onefile、无 `--windowed`）；`--strip` 保留：
  PyInstaller 6.22 在 macOS 上是"先 strip、最后 `Re-signing the EXE`（ad-hoc）"，
  顺序上不破坏签名（`venv/PyInstaller/building/api.py`），仍以真机结果为准。
- 依赖：`uv sync --extra edge` 会拉到 `PySide6` 的 `macosx_11_0_arm64` 轮子（轮子下限 11.0，
  比我们的目标 13.0 低，兼容）。
- `MACOSX_DEPLOYMENT_TARGET=13.0`（D4）写进构建脚本，避免用 runner 自带 SDK 当默认值导致
  老系统打不开。
- **`.app` 外壳（D1-c）**：放在包根、与 `coglink-edge` 同级，不是 PyInstaller 的 `--windowed`：

```
CogLink-Edge-<v>-macos-arm64/
├── coglink-edge
├── CogLink Edge.app/
│   └── Contents/
│       ├── Info.plist          # CFBundleExecutable = launch
│       └── MacOS/launch        # exec "$here/../../../coglink-edge" "$@"
└── manifest.json / SHA256SUMS
```

  外壳只做一件事：给 Finder 一个双击入口，把包根 `coglink-edge` 原样 `exec` 起来。
  **校验器的二进制位置不变**（仍是包根那一个文件）；`.app` 的两个文件进"精确文件集"，
  `Info.plist` 是 0644、`launch` 是 0755。`Info.plist` 由 `plistlib` 生成（ASCII），
  `CFBundleExecutable=launch`、`LSMinimumSystemVersion=13.0`。

  **外壳不签名**：`codesign` 要求 bundle 的主可执行是 Mach-O，而 `launch` 是 `sh` 脚本；
  外壳本身不含任何代码（二进制在包根、由 PyInstaller ad-hoc 签名）。CI 因此对外壳做
  **结构性断言**（`plutil -lint`、`sh -n`、可执行位、能解析到包根二进制），不对它 `codesign`。

## 三、运行期适配（macOS）

| 面 | 现状 | 改成 |
|---|---|---|
| edge state/log | `/var/lib/coglink-edge`（不可写） | `~/Library/Application Support/CogLink/edge/state`、`~/Library/Application Support/CogLink/edge/logs`；`_platform_edge_paths` 增加 `darwin` 分支（与 win32 同构：只改 POSIX 系统路径） |
| 服务/常驻 | systemd | **本轮不做 launchd**：`start-edge.sh` 前台运行，手册写明"关终端即离线"（与 Windows 现状一致） |
| 安装器 | `install.sh` 是 Linux 专用（systemd、`/opt`） | macOS 包**删掉** `install.sh`，只保留 `start-edge.sh` + ASCII 的 `README-MACOS.txt`（解压即用，与 Windows 的 EDGE-README 同款）；`_PLATFORM_ONLY_FILES` 增加 `macos` 分类 |
| 客户端 token | `token_store: keyring` → macOS 登录钥匙串 | 保留 keyring，但 ad-hoc 签名每次构建身份会变，升级后可能弹钥匙串授权；手册给 `token_store: file` 的退路（D2 若翻成 Developer ID 则无此问题） |
| 串口 | `serial_allow` 默认空 | 样例里给 `/dev/cu.*`（macOS 的 callout 设备），文档写清 |
| ssh | 自带 `/usr/bin/ssh`（OpenSSH 9.x） | R25 的 POSIX askpass 分支直接生效；**macOS 包不带 `bin/ssh/`** |
| GUI | 有显示就开 Qt 窗口 | D1-c：`.app` 外壳提供 bundle 身份；不带外壳直接跑 `bin/coglink-edge` 仍可用（回滚路径），但焦点/Dock 行为需真机记录 |
| 防火墙/隐私 | 首次运行可能弹"允许接受传入连接" | 手册提前写，避免现场当故障 |

## 四、签名与 Gatekeeper

事实（决定 D2 的关键）：

1. arm64 上**未签名的可执行代码无法运行**（内核要求至少 ad-hoc 签名）。PyInstaller 6.22 在
   onefile 组装最后一步会 `codesign -s -`，**真机必须用 `codesign -dv --verbose=4` 确认**。
   `.app` 外壳是 `sh` 启动器、不含代码，`codesign` 不接受非 Mach-O 主可执行，因此**不签名**，
   只做结构性校验（见 §二）。
2. Gatekeeper 拦的是**带 quarantine 位**的包。`gh release download` 与 scp/内部传输
   **不写** quarantine；浏览器/微信/邮件转发会写。
3. 公证（notarization）需要 Apple Developer Program（$99/年）+ 证书 + `notarytool` API key，
   且要 hardened runtime + entitlements；对"浏览器下载后双击"有意义，对"命令行解压后运行"意义有限。

**决定（D2-c）**：首发只 ad-hoc + 文档；CI 里预留一个**默认关闭**的签名/公证 step，
将来拿到证书只换 secrets，不动包结构。

| 档 | 前提 | 现场体验 | 代价 |
|---|---|---|---|
| **A 只 ad-hoc（本轮）** | 无证书 | `gh release download` → 解压 → 双击/终端启动：OK；浏览器转发 → 右键打开或 `xattr -dr com.apple.quarantine` | 手册一段话 |
| B Developer ID + 公证（预留） | 有证书 | 双击即用 | 证书管理 + 每次发布 10-20 min + CI secrets |
| C 关闭 Gatekeeper | — | 不采用 | 合规不可接受 |

`verify_v2_packages.py` 的 SHA256SUMS 与包内 `manifest.json` 已能自证；**签名与公证不是
供应链校验的替代品**，两者都要有（校验靠哈希，放行靠签名）。

## 五、CI 与发布

1. `export-center-bundles.yml`：
   - `platforms` 选项加 `macos`；
   - 新增 `macos-export` job（`runs-on: macos-14`，`timeout-minutes: 90`），
     结构照 Windows job：`uv sync --frozen --all-extras` → `build.py --only client`
     → `export_edge_v2.py` 渲染 edge 配置 → `build.py --only edge --edge-config`
     → `export_client_mcp_v2.py` + `export_edge_v2.py --platform macos-arm64`
     → 子集 `release.yaml` 校验 → 上传 artifact；
   - 签名：默认只做**断言**（`codesign -dv --verbose=4 bin/coglink-edge` 必须成功、
     `.app` 外壳用 `plutil -lint`、`sh -n`、可执行位、包根目标可解析来断言），失败即 job 失败；
     再把"Developer ID + 公证"写成一个受 secrets 控制的 step（默认不跑），
     `notarytool submit --wait` + `stapler staple`。
   - `MACOSX_DEPLOYMENT_TARGET=13.0` 在 `uv sync` 之后、`build.py` 之前固定。
2. `ci.yml` packaging-matrix 加 `macos-14`（只跑 `tests/unit/test_export_*.py` 与
   `test_verify_v2_packages.py`，不跑全量单测，省分钟）。
3. 分钟成本：GitHub macOS runner 按 **10 倍**计费，一次 export 约 20–30 min → 200–300 分钟额度。
   只在发 clients release 时跑，不挂 PR。
4. `release.yaml` 新增两个 component：

```yaml
  client-mcp-macos:
    component: client-mcp
    platform: macos-arm64
    artifact: CogLink-Client-MCP-<version>-macos-arm64.zip
    center_bound: true
  edge-macos:
    component: edge
    platform: macos-arm64
    artifact: CogLink-Edge-<version>-macos-arm64.zip
    center_bound: true
```

5. 发布命名规范：标题平台段写 `macos-arm64`；tag 规则不变（site-first）。

## 六、改动清单

| 文件 | 改什么 |
|---|---|
| [`tools/make_bundle.py`](../../tools/make_bundle.py) | `PLATFORMS` 加 `macos-arm64`；`_resolve_platform` 支持 arm64 主机；`_required` 加 macos 分支（无 `.exe`） |
| [`tools/release_common.py`](../../tools/release_common.py) | 不用改（`host_platform` 已支持）；补 `_PLATFORM_SUFFIXED` 的注释 |
| [`tools/verify_v2_packages.py`](../../tools/verify_v2_packages.py) | `_COMPONENT_PLATFORMS`、`_BINARY_PATHS`、`_EDGE_BINARIES` 加 macos-arm64 |
| [`tools/export_edge_v2.py`](../../tools/export_edge_v2.py) | `_PLATFORM_SETTINGS` 加 macos 条目；`_validate_binary` 认 Mach-O（`\xcf\xfa\xed\xfe` / `\xca\xfe\xba\xbe`） |
| [`tools/export_client_mcp_v2.py`](../../tools/export_client_mcp_v2.py) | 同上（平台表 + Mach-O） |
| [`tools/make_client_kit.py`](../../tools/make_client_kit.py) | `MCP_PLATFORMS` 加 macos-arm64 |
| [`tools/assemble.py`](../../tools/assemble.py) | `install.json` / `manifest.json` 的 `os` 按 `rc.host_platform()` 推导；`_PLATFORM_ONLY_FILES` 加 `macos` 分类（删 `install.sh`/`start.cmd`） |
| [`src/coglink/common/config.py`](../../src/coglink/common/config.py) | `_platform_edge_paths` 加 `darwin` 分支：`/var/lib/...` → `~/Library/Application Support/CogLink/edge/...` |
| [`ops/packaging/edge.yaml`](../../ops/packaging/edge.yaml) | 不改（Linux 默认值保留）；macOS 由 `export_edge_v2` 写平台路径 |
| `ops/macos/build-client.sh` / `build-edge.sh` | 新增：`make_bundle.py --kind <k> --platform macos-arm64`（照 `ops/linux/*.sh`） |
| `ops/macos/README-MACOS.txt` | 新增：ASCII，解压即用 + Gatekeeper 放行 + 关终端即离线 |
| `.app` 外壳生成 | `export_edge_v2.py` 内加 `_write_app_shell()`（ASCII Info.plist + `launch.sh`），只对 macos-arm64 生效；不参与 `_EDGE_BINARIES` 断言 |
| [`ops/packaging/install.sh`](../../ops/packaging/install.sh) | 不改（macOS 包不带它）；`assemble` 里按平台删 |
| [`.github/workflows/export-center-bundles.yml`](../../.github/workflows/export-center-bundles.yml) | `platforms` 选项 + `macos-export` job + `codesign` 断言 + 默认关闭的公证 step |
| [`.github/workflows/ci.yml`](../../.github/workflows/ci.yml) | packaging-matrix 加 `macos-14`（只跑导出/校验单测） |
| [`release.yaml`](../../release.yaml) | 两个 component（§五） |
| [`pyproject.toml`](../../pyproject.toml) / `release-v1.yaml` / [`src/coglink/__init__.py`](../../src/coglink/__init__.py) | 版本号四处一致（与 `release.yaml` 一起） |
| `tests/unit/test_export_edge_v2.py` / `test_export_client_mcp_v2.py` / `test_verify_v2_packages.py` | 加 macos-arm64 表驱动用例（Mach-O fixture 用 4 字节魔数构造，不需要真二进制） |
| `tests/unit/test_bundle_config.py` / `test_build_edge_config.py` | `_platform_edge_paths` 的 darwin 用例 |
| [`docs/deployment/CI-CD-交付手册.md`](../../docs/deployment/CI-CD-交付手册.md) | §1 平台表加 macos-arm64；阶段 C 加 macOS job 说明 |
| [`docs/deployment/agent-client-install.md`](../../docs/deployment/agent-client-install.md) | macOS 安装段（解压、执行位、MCP 客户端配置路径） |
| [`docs/delivery/发布命名规范.md`](../../docs/delivery/发布命名规范.md) | 平台段枚举加 `macos-arm64` |
| [`docs/workflow/项目状态.md`](../../docs/workflow/项目状态.md) | D1–D7 决策表 + 本文件 |

## 七、验收判据

> 可逐项勾选的执行版见 [`docs/delivery/macOS-验收清单.md`](../../docs/delivery/macOS-验收清单.md)
> （含 Linux 预检命令、真机步骤与结论模板）。

### 7.1 Linux 上可自动化的（本机就能跑）

- `ruff` / `mypy` / 单测基线 1529 + 新增全绿；
- `export_*_v2.py --platform macos-arm64` 用**假 Mach-O**（4 字节魔数 + 非空）能出包，
  且 `manifest.json` 里 `bin/coglink-edge` 的 mode 是 `0755`；
- `verify_v2_packages.py` 对 macos-arm64 的两个 component 全 PASS；
- `make_bundle.py --platform macos-arm64` 在 Linux 上**不做**（PyInstaller 不能交叉），
  只做 `--skip-build` 的装配自校验（用假二进制验证 `_required` 断言）；
- `_platform_edge_paths(platform="darwin")` 把 `/var/lib/coglink-edge` 改到
  `~/Library/Application Support/CogLink/edge/state`，且不误伤普通相对路径。

### 7.2 macOS arm64 真机（未跑 = 未验收）

| 场景 | 判据 |
|---|---|
| 解压 → 执行 | `bin/coglink-edge --version` 正常；`ls -l` 有 `x` 位 |
| 签名 | `codesign -dv --verbose=4 coglink-edge` 有 ad-hoc 签名；`spctl -a` 的结论与 §四 A 档一致 |
| `.app` 外壳 | `CogLink Edge.app` 双击能起、窗口获得焦点、Dock 有图标；`plutil -lint` 通过、`launch` 可执行且 `sh -n` 通过；删掉外壳后 `./coglink-edge` 仍可终端启动（回滚路径） |
| 登记 + 连接 | `doctor --json` = `ok`；`status` 显示 connected |
| 动作 | `exec` / `tcp_probe` / `http_request` / `ssh_exec`（自带 ssh）/ `serial_exec`（`/dev/cu.*`） |
| GUI | 首次运行弹出窗口、显示设备码、可输入 6 位口令；关闭终端后设备离线 |
| 钥匙串 | `token_store: keyring` 首次写入与升级后读取；失败时 `file` 模式可用 |
| 升级 | 覆盖解压后 `device.json` 仍在（state 目录在 `~/Library`，不在包内） |
| 最低系统 | 在 macOS 13.0 上能启动（D4）；13 以下不在支持范围，若现场有 12.x 按 D4 回滚 |

## 八、风险与回滚

| 风险 | 处理 |
|---|---|
| **未公证被 Gatekeeper 拦** | 交付统一走 `gh release download`（不产生 quarantine）；手册给右键打开/`xattr -dr com.apple.quarantine`；D2-c 的预留 step 一开即根治 |
| `.app` 外壳不签名 → 双击报"已损坏"（仅 quarantine 场景） | 外壳不含代码，隔离属性来自下载而非签名：按 §四 A 档 `xattr -dr` 清隔离；仍不行按 D1 回滚成裸二进制 |
| **ad-hoc 签名缺失 → arm64 直接 SIGKILL** | CI 里 `codesign -dv` 断言，签不上就失败，不带病发版 |
| PyInstaller onefile + Qt 在 macOS 上首次启动慢（解压到 `/var/folders`，5–10 s） | 手册写明；若现场不可接受，改 `--onedir`（包结构要动，本轮不做） |
| 钥匙串升级后读不到 token | 手册给 `token_store: file`；D2-b 可根治 |
| 只出 arm64，Intel Mac 装不上 | D6 已明确；包内 `README-MACOS.txt` 写清 |
| macOS runner 分钟成本高（10×） | 只在发版时跑；PR 只跑导出/校验单测 |
| 本机不能构建/验证 | 不承诺"已构建"；产物与 §7.2 必须在 Mac 或 CI 上出，缺一项即未验收 |
| 回滚 | 删 `release.yaml` 两个 component + workflow 的 macos job + `ops/macos/`；工具链的表格改动是加法，不影响 linux/windows 行为 |

## 九、探针（先在任意一台 Apple Silicon Mac 上跑）

```bash
# 1) 环境
sw_vers; uname -m                      # 期望 macOS 13+（D4），arm64
xcode-select -p                        # 期望有 CommandLineTools（codesign/clang）

# 2) 仓库与依赖
uv sync --frozen --all-extras
uv run python -c "import PySide6, sys; print(PySide6.__version__, sys.platform)"

# 3) 只跑客户端，验证 PyInstaller 与 Qt 在 arm64 上能出包
uv run python tools/build.py --only client
file dist/coglink-client                # 期望 Mach-O 64-bit arm64
codesign -dv --verbose=4 dist/coglink-client 2>&1 | head -5
./dist/coglink-client --version

# 4) edge（Qt）出包
uv run python tools/build.py --only edge
./dist/coglink-edge --version
./dist/coglink-edge doctor --json | head -20   # 观察 state 路径是否落到 ~/Library

# 5) 打包与校验（这一步就能暴露平台表缺条目）
uv run python tools/export_edge_v2.py --help   # 看 platform 取值
```

> 探针 3/4 只要有任何一步失败，先修构建链再谈产物；**不要在 Linux 上"模拟" macOS 构建**。
