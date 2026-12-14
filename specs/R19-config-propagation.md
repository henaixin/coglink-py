# R19 · edge 配置可传播 + Windows 可运行

> CORE-76 更新了正式 Edge 交付。构建从 `CONFIG`、`CA_CRT` 和 `EDGE_ENROLL` 生成完整配置，
> 以 Base64 常量编入单个可执行文件。冻结版仅在内存解码，现场外部 YAML 的变更不会影响运行。
> 下文记录 R19 的历史实现。

**基线**：1.3.3（`6ab08eb`）｜**目标**：1.3.4（未发版，本轮只交代码与文档）
**来源**：现场反馈两条——
①「Windows 上改了 yaml 再编译，edge 的配置还是旧值」；
②「窗口一直停在连接中/等待注册，看不到原因」。
（client 侧现场验证正常，本轮不动。）

## 一、现象原文（actual）

1. 改 `ops/packaging/edge.yaml`（`center.ws_url` / `enroll_url` / `tokens.edge_token`）后重新编译，
   产物里的 edge 配置仍是旧值。
2. Windows 窗口版启动后一直显示「等待首次注册」或「当前离线：正在自动重连」，
   没有任何错误信息，看着就是“一直在连接中”。

## 二、根因（已核实）

1. `tools/make_bundle.py` 的 `_edge_yaml()` 是**硬编码字符串**
   （写死 `wss://8.160.112.188:10083/ws/v1/edge`、`edge-windows`/`edge-linux`、
   `state_dir: "./state"`），完全不读 `ops/packaging/edge.yaml`。
   仓库根目录的 `build-edge.cmd` 走的就是它 → **包内 `edge.yaml` 永远是旧值**，
   而二进制里内嵌的是 yaml 真值，两者不一致，现场看包内文件就会以为“没生效”。
2. `_read_token("edge")` 只认 `enroll-token.txt` / `COGLINK_EDGE_TOKEN`，不认 yaml 里的
   `tokens.edge_token`；但真正被内嵌的是 yaml → token 的唯一真实来源被跳过。
3. `ops/packaging/edge.yaml` 的 `state_dir: /var/lib/coglink-edge`、`logging.dir: /var/log/coglink-edge`
   在 Windows 上**不是绝对路径**（`PureWindowsPath("/var/lib").is_absolute()` 为 False）：
   `_expand_against` 会把它接到 onefile 的 `_MEIPASS` 临时目录下。结果是
   `device.json` 与日志随进程退出一起消失 → 每次启动都重新注册，窗口永远停在等待/重连。
4. `_run_gui` 的注册失败只 `print` 到 stderr，窗口版没有控制台；`runtime.json` 里其实记了
   `last_error`，但 `GuiState` 没带它，界面只显示“正在自动重连”。

（对照：client 的配置在运行期读取，安装后仍可改；现场验证正常。本轮**不改** client 生成逻辑，
避免把 `client.id` 从 `01M7FNRZ…` 改成仓库模板里的 `client-home` 造成 entity_id 不匹配。）

## 三、期望行为

1. 包内 `edge.yaml` **逐键来自** `ops/packaging/edge.yaml`（agent.name、center.* 等），
   不再出现硬编码地址与 `edge-windows`/`edge-linux` 覆盖用户改动。
2. `tokens.edge_token` 在包内副本里必须**脱敏为空**（原文 token 0 命中）；
   真正的 token 只允许存在于二进制（`verify_pack` 的既有门禁）。
3. `_read_token("edge")` 优先取 yaml 内非占位值；yaml 仍是占位 token 时**报错退出**，
   错误信息点名 `ops/packaging/edge.yaml`（不再静默用 env 编出“带占位 token 的二进制”）。
4. yaml 里仍是占位地址（`coglink.example.com`）时**直接失败**并点名文件：
   二进制会内嵌这份 yaml，静默兜底只会编出“连不上 center”的产物。
5. Windows 上 `agent.state_dir` / `logging.dir` 若是 POSIX 系统路径（`/var/...`、`/opt/...`），
   改落到 `%LOCALAPPDATA%\CogLink\edge\{state,logs}`；其它平台与相对路径不变。
6. 窗口把 `runtime.json` 的 `last_error` 显示出来（离线/未注册两种情况都要有原因），
   不再只写“正在自动重连”。
7. client 生成逻辑、`install.ps1`、运行期配置优先级、edge 内嵌机制均不变。

## 四、逐条可机验断言

| # | 输入 | 断言 |
|---|---|---|
| 1 | 临时 `ops/packaging/edge.yaml` 改 `agent.name` / `center.ws_url` / `enroll_url` | `mb._edge_yaml()` 输出含改动值，不含 `8.160.112.188` |
| 2 | 同上（yaml 内有真实 `edge_token`） | 输出 `edge_token: ""`，原文 token 0 命中 |
| 3 | yaml 内真实 token + `enroll-token.txt` 写着别的值 | `mb._read_token("edge")` 返回 **yaml** 的值 |
| 4 | yaml 的 token 仍是占位值，且无 env | `mb._read_token("edge")` 抛 `SystemExit`，message 含 `edge.yaml` |
| 5 | yaml 地址仍是 `coglink.example.com` | `mb._edge_yaml()` 抛 `SystemExit`，message 含「占位地址」 |
| 6 | 任意 `ops/packaging/client.yaml` 内容 | `mb._client_yaml()` 仍产出 `01M7FNRZ…`（client 不被顺手改） |
| 7 | `client doctor` 任一来源 | 首行含配置绝对路径与来源标识（`--config` / `$COGLINK_CONFIG` / 包内 / 默认） |
| 8 | `platform="win32"` + `/var/lib/coglink-edge`、`/var/log/coglink-edge` | 落到 `<LOCALAPPDATA>/CogLink/edge/state`、`.../logs` |
| 9 | `platform="linux"` 或相对路径 `./state` | 原值不变 |
| 10 | `load_edge_layers` 在 win32 + `LOCALAPPDATA` 下读 `/var/...` 配置 | `agent.state_dir` / `logging.dir` 落在 LOCALAPPDATA 下 |

## 五、不做什么

- 不改 client 的包内配置生成逻辑（1.3.3 现场可用；要改另立规格，含 node_id 注入与回归）。
- 不改运行期解析优先级（`--config` > `$COGLINK_CONFIG` > 内嵌 > 默认），不支持“旁边放 yaml 就生效”。
- 不改 edge 的 `--add-data` 内嵌机制；不改错误码 / 工具 schema / WS 信封。
- 不改 `install.sh` / `start.cmd`；不改 GUI 视觉；不重做出包。
- 不动 1.3.3 交付目录。

## 六、验收方式

```bash
.venv/bin/ruff check .
.venv/bin/mypy src
.venv/bin/python -m pytest tests/unit/test_bundle_config.py -q
.venv/bin/python -m pytest tests/unit -q -k crip --ignore=tests/unit/test_edge_gui_style.py
```

Windows 侧人工确认（本轮无环境）：`build-edge.cmd` 后包内 `edge.yaml` 的 `center.*` 等于改动值、
`tokens.edge_token` 为空；`coglink-edge.exe status` 的 config 指纹等于
`sha256(ops/packaging/edge.yaml)` 前 12 位。

### 本轮实测（2026-11-23）

| 项 | 结果 |
|---|---|
| `ruff check .` | All checks passed |
| `mypy src` | Success（108 files） |
| `pytest tests/unit/test_bundle_config.py` | 7 passed |
| `pytest tests/unit/test_edge_windows_paths.py` | 5 passed |
| 配置相关 9 个文件合集 | 98 passed |
| `pytest -k crip` | 149 passed |
| `QT_QPA_PLATFORM=offscreen pytest test_edge_gui_style.py` | 3 passed |
| `test_edge_commands.py` | 5 passed / 1 failed —— `test_doctor_reports_unreachable_center_without_failing` 在**未改动**的 `config.py` 上同样失败（期望 `open_outbound`，实得 `run_enroll`），属既有问题，与本轮无关 |
| 全量 `tests/unit` | 本机未跑完（并发跑测试时 sqlite/state 冲突 + 单次 >25 分钟），故以“改动面相关集 + crip 回归”为准 |
