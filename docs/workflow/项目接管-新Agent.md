# CogLink 项目接管：1.3.3 历史指南

> ⚠️ 本文停留于 1.3.3，仅作历史参考；当前状态以 docs/workflow/项目状态.md 为准。

> 面向：新接手本项目的 Agent（DSH / WorkBuddy / pi / 其他）。
> 目标：**不依赖聊天记录**，读这一份 + 两三个链接，就能继续加功能、修 Bug、改交付逻辑。
> 快照版本：**1.3.3**；最后更新：2026-11-23。

---

## 0. 历史接管提示词

```text
你是 CogLink 项目的新接手 Agent。先不要改代码，也不要动交付目录。

第一步，按顺序读：
1. AGENTS.md
2. docs/workflow/项目接管-新Agent.md（本文）
3. docs/workflow/项目状态.md
4. docs/workflow/未收口登记.md
5. docs/workflow/架构与Agent导航.md
6. docs/workflow/审计台账.md
7. docs/deployment/交付与部署手册.md
8. docs/delivery/测试流程.md
9. 最近一轮 specs/R18-B1.md、R18-B2.md、R18-B3.md
10. docs/deployment/CI-CD-交付手册.md
11. docs/delivery/发布命名规范.md

读完用 ≤10 行复述：
- 三层架构与 client 的工具分发链路
- 当前版本/交付物/发布门禁
- 17 工具、46 错误码、无新 WS、extra=forbid 等硬约束
- 哪些未收口项是“暂不做”，哪些是 BLOCKED
- 你建议的下一步（只给建议，不动手）

然后等我确认。没有确认前：不改代码、不提交、不部署、不调用真实 CRIP 写接口。

工作纪律：
- 先复现/定位，再立 specs，再改；每次只改清单内文件。
- 不用 git add -A；不 push；不 amend；不改 docs/refactor/。
- 改完跑 ruff / mypy / 相关 pytest；交付改动按发布门禁验收。
- 任何需要凭据、设备、Windows、生产部署的动作，先停下来问。
```

---

## 1. 这是什么

CogLink 三层：

```text
Agent
  └─ coglink-client（MCP，17 个工具：5 ljb_* + 7 kb_* + 5 sync_*）
        └─ center（WS 转发、任务/审计/知识库）
              └─ edge-agent（动作执行：exec / http_request / crip_call / ...）
```

- Python 3.12 + uv；测试 pytest；打包 PyInstaller onefile。
- 仓库：`~/env/DevForge/products/coglink-py`（容器内/宿主共享路径以实际 `pwd` 为准）。
- 线上 center：`coglink-center:1.3.3` @ `https://8.160.112.188:10083`（nginx 10083 → 8080，healthy）。
- 部署目录：`~/software/coglink-py-server/1.3.3/`；升级前备份 `1.3.2.bak-20261123`。

---

## 2. 硬约束（违反即返工）

| 约束 | 说明 |
|---|---|
| **17 个 MCP 工具冻结** | 不新增/删除工具；能力扩展走 action 参数 |
| **46 个错误码冻结** | 不新增码；用 message/hint 区分 |
| **不做新 WS 消息** | 复用现有信封 |
| **配置 `extra=forbid`** | 改配置模型必须同步 `center.yaml.example`、`ops/docker/center/` 与手册 |
| **不改 `docs/refactor/`** | 主规格只读；变更写 `specs/` 与 delivery 文档 |
| **不 `git add -A`** | 仓库有大量未跟踪文档/日志，只 add 你改的文件 |
| **未通过验收不发版** | 见 `docs/delivery/测试流程.md` |
| **发布必须双架构 center** | 每次发布必须有 `dist/<v>/center-deploy`（amd64）+ `dist/<v>-arm64/center-deploy`（arm64），缺一不发版 |
| **不直接改生产** | center 升级、真实平台写操作、删设备/任务，先确认并留备份 |

---

## 3. 开工前读什么

| 顺序 | 文件 | 得到什么 |
|---|---|---|
| 1 | `AGENTS.md` | 项目入口与硬约束 |
| 2 | 本文 | 接手流程、发布/测试、已知坑 |
| 3 | `docs/workflow/项目状态.md` | 当前版本、已收口/未收口、下一步 |
| 4 | `docs/workflow/未收口登记.md` | 暂不做事项，避免重复捡/误报已修 |
| 5 | `docs/workflow/架构与Agent导航.md` | 模块地图、状态机、安全边界、测试入口 |
| 6 | `docs/workflow/审计台账.md` | 审计项 fixed/deferred/design 与证据 |
| 7 | `docs/deployment/交付与部署手册.md` | 交付物、CI 流程、amd64/arm64 部署 |
| 8 | `docs/delivery/测试流程.md` | 发布验收门禁、ARM 测试、真实平台回归 |
| 9 | `specs/R18-B1/B2/B3.md` | 最近一轮的判据与不做什么 |
| 10 | `docs/deployment/CI-CD-交付手册.md` | 双站点 center / per-center CI/CD 交付与排障 |
| 11 | `docs/delivery/发布命名规范.md` | site-first Release tag、标题、下载命令与私有发布规则 |

需要背景再看 `docs/refactor/`（只读）。

---

## 4. 标准工作流（功能 / Bug / 交付都走这条）

### 4.1 定位（不改文件）

1. 复现：给命令、实际输出、期望输出；
2. 找到最小改动面：具体文件、函数、测试名；
3. 判断是否触碰契约：错误码枚举、`source` 取值、`error` 字段集、`outcome`/`authenticated` 语义、工具 schema；
4. 需要新能力/新错误码/新 WS → **停**，先写规格和影响面，等确认。

### 4.2 立规格

在 `specs/R<n>-<范围>.md` 写：

- 现象原文（actual）
- 期望行为
- 逐条可机验断言
- 不做什么（负面清单）

### 4.3 实现

- 只改规格/工单列出的文件；
- 不重构、不重命名、不顺手格式化、不升级依赖；
- 不为了变绿放宽断言；
- 先跑基线（记录红/绿），改完再跑，附红→绿证据。

### 4.4 验证（最小集）

```bash
.venv/bin/ruff check .
.venv/bin/mypy src
.venv/bin/python -m pytest tests/unit -q --ignore=tests/unit/test_edge_gui_style.py
.venv/bin/python -m pytest tests/unit -q -k crip
```

**跑测试前先清代理和显示环境**（两个都会让用例假红/假挂，且都跟本轮代码无关）：

| 环境 | 现象 | 处理 |
|---|---|---|
| `http_proxy` 等 | 本机代理劫持 `127.0.0.1:1` 这类「故意不通」的地址，`doctor` 用例里 `outbound_center` 假通过 → 整条用例红 | `env -u http_proxy ...` |
| `DISPLAY` / `WAYLAND_DISPLAY` | 桌面会话里 `edge run` 会进 GUI 分支并**永久阻塞**，`test_edge_identity.py` 两条 `run` 用例挂死 | `env -u DISPLAY -u WAYLAND_DISPLAY` |

```bash
env -u DISPLAY -u WAYLAND_DISPLAY \
    -u http_proxy -u https_proxy -u all_proxy \
    -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY \
    TMPDIR=$PWD/.pytest-tmp .venv/bin/python -m pytest tests/unit -q
```

`.pytest-tmp` 会被删掉要重建（`mkdir -p`），否则 sqlite 用例报 `database or disk is full`。

GUI 需宿主机（容器缺 libGL）：

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/unit/test_edge_gui_style.py -q
```

1.3.3 时期的全量 `tests/unit+contract` 有 2 条环境性基线失败（历史值）。

### 4.5 交付 / 发版

以下为历史构建流程。当前 Client 由 [CI/CD 交付流程](../deployment/CI-CD-交付手册.md)出包。
复现旧编译包时，参照[旧版 Client 编译包复现](../deployment/交付与部署手册.md#旧版-client-编译包复现)，
使用待复现版本的源码。

版本号四处一致：`pyproject.toml`、`release.yaml`（v2 主清单）、`release-v1.yaml`（v1 流水线）、`src/coglink/__init__.py`。

```bash
V=1.3.4   # 示例

# 1) edge 编译包（按 ops/packaging/*.yaml 原样打包，不接受任何 token 参数）
.venv/bin/python tools/make_build_kit.py --kind edge --version $V
# 编译不接 token：凭据在 center 部署时由 ops/docker/center/gen-secrets.sh 生成，
# 写进部署目录的 center.yaml / client.yaml / edge.yaml；编译只把打包目录里的 yaml 原样塞进去（R20）。

# 2) 从编译包实编（不要在仓库 .venv 里直接编 client，会带上 edge 依赖）
#    解压到 dist/$V/test/CogLink-Client-Build-$V，执行 build-client.sh
#    需要可写缓存：PATH 加 uv，UV_CACHE_DIR 指到工作区

# 3) center amd64：镜像 + 部署包
docker build -f ops/docker/Dockerfile -t coglink-center:$V .
docker save coglink-center:$V -o dist/$V/center-deploy/images/coglink-center-$V.tar

# 4) center arm64：一条命令（构建 + 打包 + QEMU 冒烟）
tools/build_center_arm64.sh $V

# 5) admin（token 注入）
COGLINK_ADMIN_TOKEN=<token> .venv/bin/python tools/build.py --only admin

# 6) 汇总校验
cd dist/$V && sha256sum -c SHA256SUMS
cd ../$V-arm64 && sha256sum -c SHA256SUMS
```

安装/配置模板的**唯一来源**：

- `ops/docker/center/install.sh`
- `ops/docker/center/center.yaml.example`
- `ops/docker/center/compose-amd64.yaml` / `compose-arm64.yaml`
- `ops/docker/center/uninstall.sh` / `RELEASE.md` / `verify.sh`

打包前跑：

```bash
bash ops/docker/center/verify.sh
```

脚本要求：**同时兼容 `docker compose` 与 `docker-compose`（v2）**，v1 拒绝。

### 4.6 部署 center

`tools/deploy_center.sh` 仅适用于 v1 包。v2 包按 [CI/CD 交付手册 §4「阶段 B」](../deployment/CI-CD-交付手册.md#4-阶段-b部署-center-并生成-center-info) 部署。

```bash
bash tools/deploy_center.sh $V
# 或指定交付目录/部署根目录
```

- 保留旧 `center.yaml` 与 `data/`（数据库、`data/secret_key`、日志）；
- 升级前备份旧版本目录；
- 部署后 `/admin/login=200`、`/api/v1/admin/me=200`、容器 healthy；
- 不要手工删 `data/secret_key`：换掉会让所有已登录会话失效。

### 4.7 记录

- 更新 `docs/workflow/项目状态.md`（版本、已完成、未收口、下一步）；
- 交付/测试变更更新 `docs/delivery/`；
- 未收口项更新 `docs/workflow/未收口登记.md`；
- 只提交你改的文件，commit message 写清 scope。

---

## 5. 发布门禁（硬性）

| 项 | 要求 |
|---|---|
| 编译包 | client / edge 在本机（或目标平台）编译成功，`verify_pack` PASS |
| client | 从编译包实编后 `doctor` → `结论：ok`，17 工具；MCP `initialize/tools/list` 成功 |
| center amd64 | 部署包存在，`sha256sum -c` OK，容器 healthy，`/admin/login=200` |
| center arm64 | 部署包存在，`sha256sum -c` OK，镜像 `arm64`，QEMU/真机 `login=200` |
| admin | 包存在，token 已注入，`/api/v1/admin/me=200` |
| 回归 | `archive/tc-crip-003/tc-crip-003-client-checks.py` FAIL=0；`pytest -k crip` 全绿；`ruff`/`mypy` 全绿 |
| 文档 | `RELEASE.md`、`SHA256SUMS`、测试记录、状态页同步 |

历史值：当时现场验收 58 项（PASS 53 / FAIL 0 / BLOCKED 4 / SKIP 1），`pytest -k crip` 149 passed。项目状态 R20 章节中的单测 1137 passed 也是历史值。当前基线见[项目状态](项目状态.md)。

---

## 6. 历史交付物（1.3.3）

| 路径 | 内容 |
|---|---|
| `dist/1.3.3/center-deploy/CogLink-Center-1.3.3.zip` | center amd64 部署包（镜像 tar + compose + install/uninstall） |
| `dist/1.3.3/center-source/coglink-center-1.3.3.tar.gz` | center 源码包 |
| `dist/1.3.3-arm64/center-deploy/CogLink-Center-1.3.3-arm64.zip` | center arm64 部署包 |
| `dist/1.3.3/CogLink-Client-Build-1.3.3.zip` | client 编译包（已绑定发布节点） |
| `dist/1.3.3/CogLink-Edge-Build-1.3.3.zip` | edge 编译包 |
| `dist/1.3.3/coglink-admin-1.3.3.zip` | admin 包（已注入 token） |
| `dist/1.3.3/coglink-center-ca.crt` | center CA |
| `dist/coglink-client-1.3.3-linux-x86_64.zip` | 预编译 client（从编译包实编，45.9 MB） |
| `dist/coglink-edge-1.3.3-linux-x86_64.zip` | 预编译 edge（从编译包实编，86.9 MB） |

`dist/` 不进 git；`dist/<版本>/test/` 是编译工作目录（约 1.6 GB），按测试流程决定复用或清理。

---

## 7. 已知坑（CRIP / 交付）

### 7.1 CRIP API

- 本部署的 `/vam`、`/cb` 多数**无 `/v1`**；`/vam/v1/...` 会 `210014008`。以 `fields.md` 实测为准。
- `/cb/log/search` 无 `/v1`；带 `/v1` 是 404。
- 阈值写接口定位键是**复数**：`algorithm_ids: [id]` + `combination_ids: [uuid]`；传单数 `algorithm_id` 会 200 但**静默写全部组合**（已实测）。
- `threshold_v4` 是二次编码 JSON 字符串；写时保留其他键；`fields:["threshold_v4"]` 必带。
- `try_only_decode_idr: true` 会把帧率降到 ~0.18fps；改 false 时要列进 `fields`。
- `GET /vam/stream/job/check/{job_id}` 的 `video_allocations` 在 3.15.5 实测是**数组**；`run` 要 `demo_allocations: []`，allocations 原样抄。
- 平台 `analysis_service_metrics` 可能回 0 fps 而实际引擎在跑；以宿主机 `http://<center-host>:8123/api/getStatus` 的 `g_pushToInferenceTotal`/`g_InferenceFinishTotal` 为准。
- 添加视频流：`POST /usm/camera/add` 200 不代表流通；`online_status=1` 也不代表有帧。用 RTSP `DESCRIBE/PLAY` 或引擎计数验证。
- 登录失败真实形状是 HTTP 400 + `data.errorCode`（不是 200 顶层码）；错误码随失败次数变化，不要写死。
- `op=flow` 最多 8 步，失败即停不回滚；`${stepN...}` 只支持 body，path/query 不支持；不能循环/分支。

### 7.2 交付 / 部署

- `center.yaml.example` 的运行时路径必须全 `/data/*`，与 compose 的 `./data:/data` 匹配；裸机路径会导致容器启动失败。
- `tokens.client` 不能写成空串（长度校验失败）；install.sh 会自动生成，重复执行保留。
- `install.sh` 按 `uname -m` 选镜像 tar；ARM 包和 amd64 包不要混用。
- `install.sh` 在 `docker load` 前强制校验包根 `manifest.json` 与 `SHA256SUMS`；缺文件或哈希不符直接失败。
- compose 命令两种都支持；脚本自动探测，v1 不支持。
- GitHub Release 使用 site-first 命名；center / clients / test 的 tag 与标题见
  `docs/delivery/发布命名规范.md`，不要凭 zip 文件名判断站点归属。
- 默认管理员密码仍是固定值（见未收口登记 #5）；`edge_enroll` 由部署期脚本生成，部署后不要把它改回样例值。

---

## 8. 未收口事项

**2026-11-23 负责人确认：以下暂时不做，只登记。**
完整表、原因、捡起前置条件见 **`docs/workflow/未收口登记.md`**。

摘要：P 组 4 项 BLOCKED、edge enroll 未端到端、Windows 未编译、armv7 未出包、默认凭据安全、E-04 引擎验证、D-06/D-07/D-05 等旧项、2 条环境性测试失败、B 侧历史对象、pyserial。

> 不要把这些项写成“已修”；不要把 BLOCKED 当 FAIL；不要为了降低分母改判据。

---

## 9. 交接检查清单（新 Agent 第一次回复前）

- [ ] 能复述三层架构与 17 工具冻结
- [ ] 能说出当前版本、发布门禁（amd64+arm64 center）
- [ ] 能说出“暂不做”清单在哪个文件
- [ ] 能跑 `ruff` / `mypy` / `pytest -k crip`
- [ ] 知道 `dist/` 不进 git、`docs/refactor/` 只读
- [ ] 知道真实平台写操作/部署要授权与备份
- [ ] 只给下一步建议，未确认不动手

---

## 10. 一句话

**先读状态和未收口登记，再定位、立规格、改最小面、跑证据、按双架构门禁交付；不确定就停，不要“发挥”。**
