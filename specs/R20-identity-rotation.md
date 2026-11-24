# R20 · 凭据只在部署时生成，编译只按 yaml 打包（v2 修订）

**基线**：1.3.3（`6ab08eb`）｜**目标**：1.3.4（未发版）
**来源**：负责人两轮澄清后的最终口径（v1 把生成塞进编译链，方向错了，本版推翻重做）。

## 一、最终口径（原文，不得改写）

1. **编译的时候不会牵扯任何 token 密码**。
2. **只有 compose 的时候，才会从配置文件中读取**：配置文件的 client id 与 token、
   还有 edge 的 token，都是通过**部署脚本生成**写到里面的。
3. **安装脚本检测到正在运行容器则不会发生变化，如果没有则重新生成**。
4. **admin 的账号密码，安装的时候就指定好默认账号密码**。
5. **client 与 edge 编译的时候全部按着 yaml 里面的配置进行编译打包**。

推论（决定实现形态）：

- 编译链里**不存在** token 参数、token 文件、token 占位校验、地址注入。`ops/packaging/*.yaml`
  里写什么，产物里就是什么，逐字一致。
- token 的**唯一生成点**是 center 部署脚本；生成结果写进**配置文件**（`center.yaml` 的
  `tokens.*`，以及随部署包分发的 `client.yaml` / `edge.yaml`）。
- center 在 **compose 启动时**读 `tokens.*`，由 `tokens_sync` 落库成
  `principal(role='client')` 与 `edge_enroll_token`。这是既有机制，不改。
- 因此 `client.id` 必须是 center 认识的那个 id：`tokens` 段新增 `client_id`，
  `tokens_sync` 用它建行（旧配置不写时仍是 `config-client`，向后兼容）。

## 二、现状（actual，v1 留下的问题）

1. `tools/make_build_kit.py` 要求 `--token`（client token 与 edge token），并把它 / `--center-url`
   注入包内 yaml；`tools/build.py` 还认 `--edge-token` / `COGLINK_EDGE_TOKEN`。
   → 编译必须拿到 token，与口径 1 冲突。
2. `tools/make_bundle.py` 里 `_client_yaml()` 是**硬编码**（写死 `8.160.112.188`、固定
   `client.id`），`_edge_yaml()` 会清空 token、地址占位时直接失败。
   → 与口径 5 冲突（不是「按 yaml 打包」，而是「按脚本里写死的内容打包」）。
3. `tools/gen_identity.py` 提供「远程签发」模式（要 admin 令牌）与「写 center 配置」模式；
   还挂在 `build-*.sh|cmd` 上。→ 把凭据生成绑到了编译机上，口径里没有这一步。
4. center 的 `tokens.client` 只能对应固定身份 `config-client`，
   `ops/packaging/client.yaml` 的 `client.id` 无法按部署随机。
5. 部署包里没有 `client.yaml` / `edge.yaml`，部署脚本生成的值无处可写。

## 三、要做的（expected）

1. **配置模型**：`CenterTokens` 增加 `client_id: str | None`（1~64 字符，不含空白）。
   `tokens_sync` 用它作为 `principal.entity_id` / `kb_node.node_id`；
   未设置时保持 `config-client`。
2. **新增部署脚本** `ops/docker/center/gen-secrets.sh`（纯 bash，不依赖 python）：
   - 生成 ULID 形态的 `client_id`、`client-<32hex>`、`edge_enroll-<32hex>`；
   - 写 `center.yaml`：`tokens.client_id` / `tokens.client` / `tokens.edge_enroll`；
   - 写同目录 `client.yaml`：`client.id`、`knowledge.node_id`、`credentials.token`；
   - 写同目录 `edge.yaml`：`tokens.edge_token`；
   - 逐行替换、**保留注释**；文件不存在则跳过并说明（不悄悄创建空壳）。
3. **`ops/docker/center/install.sh`**：
   - 先探测容器：`dc ps -q center` + `docker inspect .State.Running`；
   - **在跑** → 打印「检测到容器正在运行，保留 center.yaml / data / 全部凭据」，不生成；
   - **没跑且首次**（`tokens.client` 或 `tokens.edge_enroll` 缺失）→ 调 `gen-secrets.sh`；
   - **没跑但已初始化** → 保留，提示 `ROTATE_CREDENTIALS=1` 可轮换；
   - admin 默认账号密码：`ADMIN_USER`（默认 `admin`）/ `ADMIN_PASSWORD`
     （默认 `Corerain@coglink2026`），首次创建后打印；
   - 把 client_id / client_token / edge_token / admin 账号密码写进
     `data/credentials.txt`（0600）。
4. **编译链彻底去 token**：
   - `tools/make_build_kit.py`：删 `--token` / `--center-url` / `--node-id` 与注入代码；
     `ops/packaging/*.yaml` 原样进包。
   - `tools/build.py`：删 `--edge-token` / `COGLINK_EDGE_TOKEN` / `_token_from_packaging_config`；
     `--add-data` 仍是这份 yaml，不做任何改写。
   - `tools/make_bundle.py`：`client.yaml` / `edge.yaml` 一律**逐字复制** `ops/packaging/*.yaml`。
   - 删除 `tools/gen_identity.py`、`src/coglink/common/identity.py`、
     `coglink-client identity` / `coglink-agent identity` 子命令，以及它们的测试。
5. **部署包内容**：`center-deploy` 增加 `gen-secrets.sh`、`client.yaml`、`edge.yaml`
   （后两者是待填模板，部署时被写入真实值）。

## 四、逐条可机验断言

| # | 场景 | 断言 |
|---|---|---|
| 1 | `make_build_kit.py --kind edge --version x` | 命令**不需要** `--token`；包内 `ops/packaging/edge.yaml` 与仓库文件 `cmp` 一致 |
| 2 | `make_bundle._client_yaml()` / `_edge_yaml()` | 返回值与 `ops/packaging/*.yaml` 逐字相等 |
| 3 | `build.py --only edge` | 不读 `COGLINK_EDGE_TOKEN`；`--add-data` 的 yaml 内容与仓库一致 |
| 4 | `ops/packaging/{client,edge}.yaml` 里 token 是占位值 | 仍能编译（不再直接失败） |
| 5 | `gen-secrets.sh --center-yaml c.yaml --client-yaml cl.yaml --edge-yaml e.yaml` | 三份文件都出现新值；`tokens.client_id` 与 `client.id`、`knowledge.node_id` 同值 |
| 6 | 同 #5 连跑两次 | 两次 `client_id` / token 都不同；注释未丢（首行 `#` 保留） |
| 7 | 同 #5 之后跑 `tokens_sync` | `principal.entity_id` / `kb_node.node_id` 等于新 `client_id`，行数不增 |
| 8 | install.sh：容器在跑 | 不调用 gen-secrets；`center.yaml` 与 `client.yaml` md5 不变 |
| 9 | install.sh：容器没跑且配置里已有 tokens | 保留（md5 不变），stdout 含 `ROTATE_CREDENTIALS=1` |
| 10 | install.sh：全新目录 | 调 gen-secrets；`data/credentials.txt` 存在且 0600，含 admin 账号与三枚凭据 |
| 11 | admin 初始化 | 默认账号 `admin` / `Corerain@coglink2026`，已存在时跳过 |
| 12 | 编译链静态检查 | `grep -rn "COGLINK_EDGE_TOKEN\|--edge-token" tools/build.py tools/make_bundle.py tools/make_build_kit.py` 为空 |

## 五、不做什么（负面清单）

- 不在编译期生成、校验、注入任何 token 或地址。
- 不新增 MCP 工具、错误码、WS 消息。
- 不改运行期配置优先级，不改 edge 的 `--add-data` 内嵌机制。
- 不改 center 启动时 `tokens_sync` 的落库语义（只增加 `client_id` 一个可选键）。
- 不动 `docs/refactor/`、不重新出 1.3.3 包。
- 不做「容器在跑还强行轮换」的隐式行为：轮换必须显式 `ROTATE_CREDENTIALS=1`。

## 六、实测（2026-11-23，v2 实现后）

环境：本机 Linux 沙箱；`TMPDIR=$PWD/.pytest-tmp`；**必须**同时清代理与显示环境
（`http_proxy` 会劫持 `127.0.0.1:1` 造成假红；`DISPLAY=:0` 会让 `edge run` 进 GUI 分支挂死）。

### 6.1 断言逐条对照

| # | 证据 |
|---|---|
| 1 | `make_build_kit.py --kind edge --version 1.3.4-dry` 不带 `--token` 成功；包内 `ops/packaging/edge.yaml` 与仓库文件 `diff` 为空 |
| 2 | `test_bundle_config.py::test_client_yaml_is_verbatim` / `test_edge_yaml_keeps_everything_but_token` 通过（edge 仅 `edge_token` 一行脱敏） |
| 3 | `test_no_token_reader_left` 通过；`tools/build.py` / `make_bundle.py` / `make_build_kit.py` 内 `COGLINK_EDGE_TOKEN`、`--edge-token` 零命中 |
| 4 | `test_placeholder_values_are_not_blocking` 通过（占位 token 仍能编译） |
| 5 | `gen-secrets.sh` 实跑：三份 yaml 同时写入，`client_id` = `client.yaml` 的 `client.id` = `knowledge.node_id`（实测 `01M84J2X81ZDGQAGKAKXWJ768B`） |
| 6 | `test_deploy_secrets.py::test_rerun_rotates_and_keeps_comments` 通过（两次值不同、首行注释保留） |
| 7 | `test_center_tokens_sync.py`（6 passed）：`principal.entity_id` / `kb_node.node_id` 等于新 `client_id`，轮换就地 UPDATE |
| 8–10 | `test_deploy_secrets.py` 用桩 `docker` 跑真实 `install.sh`：容器在跑 → 两文件 md5 不变；已初始化未跑 → 保留并提示 `ROTATE_CREDENTIALS=1`；全新目录 → 生成 + `credentials.txt` 0600 |
| 11 | `ADMIN_USER`/`ADMIN_PASSWORD` 默认值写入 `credentials.txt`；管理员已存在时跳过 |
| 12 | 静态检查为空（见 #3） |

### 6.2 回归

| 项 | 结果 |
|---|---|
| `ruff check .` | All checks passed |
| `mypy src` | 109 files，无问题 |
| `pytest tests/unit -q`（清环境） | **1137 passed / 1 failed**；唯一失败 `test_release_yaml_sources_exist_or_are_generated`（缺 `dist/coglink-client`，需先完整构建，环境性） |
| `pytest tests/unit -q -k crip` | 149 passed |
| `pytest tests/contract -q` | 55 passed |
| `bash ops/docker/center/verify.sh` | 全部通过（含 `gen-secrets.sh` 存在/可执行/`bash -n`） |

### 6.3 实测中发现的坑（已写进 `项目接管-新Agent.md` §4.4）

1. `http_proxy` 生效时 `doctor` 的 `outbound_center` 会假通过（代理对 `127.0.0.1:1` 返回 502），
   `test_edge_commands` 因此变红；清代理后 6 passed。
2. `DISPLAY=:0` 时 `coglink-edge run` 走 GUI 分支永久阻塞，`test_edge_identity.py` 两条用例挂死；
   清显示环境后 4 passed。这两条都是历史用例与当前运行形态的错配，不是 v2 引入的回归。

### 6.4 未覆盖

- 未出包：`dist/` 下没有 1.3.4 的 center/编译包，发版前需按门禁重跑一遍（amd64 + arm64）。
- 真机：`install.sh` 只在桩 `docker` 下验证分支，未在真实宿主机上首装。
- `verify_pack` 的 token 扫描门禁在「编译不接触 token」后只能跳过（无真值可比对），
  现以「包内 yaml 与仓库 yaml 逐字一致」替代，见断言 #1。

## 七、修订记录

- v1（同日早些时候）：生成放进编译链（`build-*.cmd` 环境变量钩子 + `identity` 子命令 +
  远程签发）。负责人指出与「编译不牵扯 token / 由部署脚本生成」冲突，v2 全部推翻。
