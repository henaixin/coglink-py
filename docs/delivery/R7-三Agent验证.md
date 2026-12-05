# R7 — 三 Agent 经 MCP 驱动 edge 验证

- 日期：2026-11-15（UTC）
- 交付版本：CogLink 1.0.0（`dist/1.0.0/`）
- center：`https://8.160.112.188:10083`（自签证书）
- 宿主 CLI：`pi`、`opencode`、`workbuddy`（均为宿主上的真实 CLI 进程，经 `host_agent` 调用）
- 结论：**失败（P0 交付物不自洽）**。三个 Agent 的 MCP 接入、`doctor`、`ljb_connect` 全部成功；
  但交付的 center 镜像只放行 `tcp_probe`，`exec` / `ssh_exec` / `http_request` 三个动作在 center 侧被拒，
  三个 Agent 全部一致失败。另发现 `ljb_devices` 恒返回空列表且标记 `stale: false`（客户端缺陷）。
  用当前源码另起一台对照 center 后，同一批 Agent、同一客户端/edge 二进制全部成功（见 §6），
  证明能力在 client/edge 侧是通的，缺陷在**交付的 center 包**。

---

## 1. 环境与产物

| 项 | 值 |
|---|---|
| 工作目录 | `/home/corerain/env/DevForge/products/coglink-py` |
| Python | `.venv/bin/python`（3.12.15，PyInstaller 6.22.3；容器的给定 PATH 里没有 `uv`） |
| 构建机 | 容器（8 核） |
| 运行 edge 的真实宿主机 | `corerain-Latitude-3420`，Ubuntu，kernel `7.0.0-43-generic` |
| 目标业务机 | `172.19.11.152`（`localhost.localdomain`，22 端口可达，`gpfas-proxy` 容器所在机） |

产物：

| 文件 | SHA256 | 大小 |
|---|---|---|
| `build/verify-r7/CogLink-Client-1.0.0-linux-x86_64.tar.gz` | `254ba606ccc7f13504bcd1d7a656b216eec9261026656b46deb225f5a9f4adc3` | 50,863,535 B |
| `build/verify-r7/CogLink-Edge-1.0.0-linux-x86_64.tar.gz` | `fbd0e93faa8f05f159f2974555887c87233caa333f3773fb9301cfa8f7be72f7` | 51,126,901 B |

> `build/verify-r7/` 是为了让容器 / 真实宿主两个命名空间都能取到产物而放的工作区副本；
> 原始构建目录（`/tmp/v/CogLink-*-Build-1.0.0`）已按收尾要求在验证结束后删除，产物以本目录为准。

### 1.1 编译

client 用题面给的原命令，一次通过（退出码 0）：

```
== [1/4] Checking environment
== [2/4] uv not found, using python3 with existing deps
== [3/4] Building coglink-client (PyInstaller onefile, 3-6 min)
[build] coglink-client 隐藏导入告警 141 条，详见 build/coglink-client/coglink-client/warn-coglink-client.txt
== [4/4] Packaging
== DONE: dist/CogLink-Client-1.0.0-linux-x86_64.tar.gz
```

edge 用同一套 PATH 时**直接失败**，原始输出：

```
== [1/4] Checking environment
uv not found
EXIT=1
```

换成 PATH 里带上 `/home/corerain/.local/bin`（该目录确实有 `uv 0.12.22`）后，仍在同一个地方失败：

```
== [1/4] Checking environment
== [3/4] Building coglink-edge (PyInstaller onefile, 3-6 min)
build-edge-linux.sh: line 27: RUN: unbound variable
EXIT=1
```

原因（读代码确认，未改脚本）：`build-edge-linux.sh` 第 14 行 `command -v uv || exit 1` 是硬要求，
而 client 脚本有 `python3 + PyInstaller` 回退；并且 edge 脚本从头到尾**没有给 `RUN` 赋值**
（client 脚本第 17/22 行有 `RUN="uv run python"` / `RUN="python3"`），在 `set -eu` 下第 24/27 行
`$RUN` 必然触发 unbound variable。即：**这个脚本即使装了 uv 也跑不过**。

为了让验证继续，做的是环境注入而不是改文件：

```
PATH=/home/corerain/.local/bin:<venv>/bin:/usr/bin:/bin RUN=python3 bash build-edge-linux.sh
```

（`uv` 仅用于过第 14 行的存在性检查，`RUN=python3` 指向 `.venv/bin/python3`；`src/` 未改动。）
结果退出码 0：

```
== [3/4] Building coglink-edge (PyInstaller onefile, 3-6 min)
[build] coglink-edge 隐藏导入告警 147 条，详见 build/coglink-edge/coglink-edge/warn-coglink-edge.txt
== [4/4] Packaging
== DONE: dist/CogLink-Edge-1.0.0-linux-x86_64.tar.gz
```

两台产物各约 1 分钟（8 核），都远快于题面估的 3-6 分钟。

---

## 2. edge 注册与在线状态

`/tmp/v/edge` 下解压（真实宿主机），`setsid nohup ./start.sh &`。注册日志：

```json
{"ts":"2026-11-15T16:07:03.839Z","level":"warning","component":"edge","message":"已按配置关闭 center TLS 证书校验（center.tls_verify=false）"}
{"ts":"2026-11-15T16:07:04.048Z","level":"info","component":"edge","message":"edge 已注册","entity_id":"dev-b255456b132ed8083eb31073a4af6f79","ws_url":"wss://8.160.112.188:10083/ws/v1/edge"}
```

`state/device.json`（secret 已隐去）：

```json
{"center_url":"https://8.160.112.188:10083","device_code":"M95E-1PY1-3PAG","device_id":"dev-b255456b132ed8083eb31073a4af6f79","device_secret":"INPxBaEMIO...","enrolled_at":"2026-11-15T16:07:02.122Z"}
```

| 项 | 值 |
|---|---|
| **设备码** | `M95E-1PY1-3PAG` |
| entity_id / device_id | `dev-b255456b132ed8083eb31073a4af6f79` |
| 在线状态 | **online = true**（center 的 `peers` 快照，`online_total=1`） |
| capabilities（center 视角） | `["tcp_probe","exec","os=linux","arch=x86_64","agent_version=1.0.0"]` |
| registered_at / last_seen | `2026-11-15T16:07:02.122Z` / `2026-11-15T16:07:04.025Z` |
| 进程 | PyInstaller onefile 父子两个 PID（`108954`、`109169`），逻辑上是一台 edge |

> 注意 capabilities 只有 `tcp_probe`、`exec`，**没有** `ssh_exec` / `http_request`；但源码里两者都有实现，
> 见 §6 的实测（补充轮 `ssh_exec` 确实成功）。这是能力上报漏报，见缺陷 D4。

---

## 3. 三个 Agent 的接入方式

三个 CLI 都由 `host_agent` 启动，各自使用**独立 HOME**（`HOME=<workdir>/build/verify-r7/home-<agent>`，
内含各自一份 `client.yaml`），互不共享状态；Agent 自己起 `bin/coglink-client mcp`，按 stdio JSON-RPC
（`initialize` → `notifications/initialized` → `tools/list` → `tools/call`）调用，原始报文各自落盘。

三家的 `doctor` 一致通过（17 工具）：

```
  client_token：已配置
  center.ws_url：wss://8.160.112.188:10083/ws/v1/client
  MCP 工具面：17 个工具（5 + 7 + 5）：ljb_connect, ljb_disconnect, ljb_session, ljb_devices, ljb_call,
  kb_search, kb_outline, kb_read, kb_backlinks, kb_status, kb_extract, kb_reindex, sync_status,
  sync_submit, sync_download, sync_list_submissions, sync_get_submission
结论：ok
```

`tools/list` 也是 17 个，名称与 doctor 完全一致。`ljb_call` 的输入 schema 确认实参名是
**`args`**（required 仅 `action`），不是题面示例里的 `params`：

```json
{"properties":{"action":{...},"args":{"anyOf":[{"type":"object","additionalProperties":true},{"type":"null"}],"default":null},...},"required":["action"]}
```

> 环境说明（不是产品缺陷）：第一轮尝试时把包放在宿主机 `/tmp/v/client`，结果 `opencode` 看到的是容器的
> `/tmp`，`pi` / `workbuddy` 也各自落在容器命名空间，出现「文件不存在 / HOME 为空」，`opencode` 甚至自造了
> 一份指向 `127.0.0.1:1` 的假配置。改用工作区共享路径后三个 Agent 均正常。本节及以下数据全部来自
> **改用共享路径后的正式轮**。

---

## 4. 主验证矩阵：交付 center（`https://8.160.112.188:10083`）

三个 Agent × 五个调用，全部实测：

| 调用 | pi | opencode | workbuddy |
|---|---|---|---|
| `doctor` 17 工具 / 结论 ok | ✅ | ✅ | ✅ |
| a. `ljb_devices`（`include_offline:true`） | ❌ 空列表 `total=0` `stale=false` | ❌ 同左 | ❌ 同左 |
| b. `ljb_connect`（`dev-b255…`） | ✅ `conn-01M7FZYVSXTQVJH3EF6BC1EJYK` | ✅ `conn-01M7FZZAP9GS3QA9CKK0TEMTS5` | ✅ `conn-01M7FZYS4XPXBJ0CMM3EHBMDFF` |
| c. `exec` | ❌ center 拒 | ❌ center 拒 | ❌ center 拒 |
| d. `ssh_exec`（`auth.password`） | ❌ center 拒 | ❌ center 拒 | ❌ center 拒 |
| d2. `ssh_exec`（顶层 `password`） | ❌ center 拒 | ❌ center 拒 | ❌ center 拒 |
| e. `http_request` | ❌ center 拒 | ❌ center 拒 | ❌ center 拒 |

- `ljb_devices` 三次的原始返回（结构一致，仅时间戳不同）：

```json
{"devices": [], "total": 0, "truncated": false, "fetched_at": "2026-11-15T16:17:01.731Z", "stale": false}
{"devices": [], "total": 0, "truncated": false, "fetched_at": "2026-11-15T16:17:16.766Z", "stale": false}
{"devices": [], "total": 0, "truncated": false, "fetched_at": "2026-11-15T16:16:58.959Z", "stale": false}
```

  注意 `stale: false`：客户端把「一份空快照」当成新鲜数据，Agent 无从判断是「真没设备」还是「枚举坏了」。
  三个 Agent 都因此查不到 `M95E-1PY1-3PAG`，最后都用 edge 注册日志里的 `device_id` 继续。

- `ljb_connect` 原始返回（pi）：

```json
{"conn_id": "conn-01M7FZYVSXTQVJH3EF6BC1EJYK", "device_id": "dev-b255456b132ed8083eb31073a4af6f79",
 "purpose": "", "credential": {"source": "memory", "persistent": false},
 "warnings": ["当前无系统安全存储，凭据仅保存在内存；客户端重启后需重新 ljb_connect"]}
```

- `exec` 原始错误（三个 Agent 一字不差，只有 request_id 不同）：

```json
{"error": {"code": "E_INVALID_PARAMS", "message": "本轮不支持的 action：exec", "retryable": false,
 "source": "center", "request_id": "req-01M7FZYVW898JQH3VZW0SN6Y0Q",
 "details": {"type": "task", "field": "action"}}}
```

  pi / opencode / workbuddy 的 request_id 分别为
  `req-01M7FZYVW898JQH3VZW0SN6Y0Q`、`req-01M7FZZARRN889K1WMK7XAT6GG`、`req-01M7FZYS79CNM4P39T8XPPQ96Q`。

- `ssh_exec`（`auth.password`）原始错误，同样被 center 白名单拒绝：

```json
{"error": {"code": "E_INVALID_PARAMS", "message": "本轮不支持的 action：ssh_exec", "retryable": false,
 "source": "center", "request_id": "req-01M7FZYWT4VR0DJHFE3CVQ4ZXY",
 "details": {"type": "task", "field": "action"}}}
```

- `ssh_exec`（顶层 `password`）原始错误，与上面完全相同（拒单发生在白名单校验，早于参数校验，
  所以**没能区分**两种密码写法哪种对）：

```json
{"error": {"code": "E_INVALID_PARAMS", "message": "本轮不支持的 action：ssh_exec", "retryable": false,
 "source": "center", "request_id": "req-01M7FZYWVD6A2HTY938DRR37PS",
 "details": {"type": "task", "field": "action"}}}
```

- `http_request` 原始错误：

```json
{"error": {"code": "E_INVALID_PARAMS", "message": "本轮不支持的 action：http_request", "retryable": false,
 "source": "center", "request_id": "req-01M7FZYWWN96KMQ8M8GZ30W02D",
 "details": {"type": "task", "field": "action"}}}
```

  **status 与 reachable 都没拿到**：请求根本没离开 center，谈不上「连不上」还是「连上了」。

### 4.1 为什么被拒（根因，可复现）

运行中的 center 镜像里，动作白名单只有 `tcp_probe`：

```
$ docker exec coglink-center grep -n "SUPPORTED_ACTIONS: Final" /app/src/coglink/center/forward/tasks.py
51:SUPPORTED_ACTIONS: Final = frozenset({"tcp_probe"})
```

而工作区 `src/` 里是四个动作（`_validate_task` 里 `exec` / `ssh_exec` / `http_request` 都有校验分支）。
进一步查交付的 center 包：`dist/1.0.0/CogLink-Center-1.0.0.zip` 内的镜像
`images/coglink-center-1.0.0.tar`，解出的层里同样是 `frozenset({"tcp_probe"})`；包内
`packs/coglink-center-1.0.0/src/...` 也是旧的。也就是说：

- client / edge 的构建包（16:05 重新生成）→ 来自当前源码，支持 4 个动作；
- center 镜像与 center pack（img 构建于 13:46Z，pack 源 11:27）→ 来自 R7 之前的源码，只支持 1 个动作；
- `tools/release.py` 的 center 分支只做 `docker save coglink-center:1.0.0`，**不会重建镜像**，所以没人发现镜像没跟上。

三个 Agent 里 `pi` 还额外做了 `tcp_probe` 实测，作为「center 确实能通、只是白名单窄」的对照：

```json
{"task_id":"task-01M7G00NC32GPQ1TR1VYAJZ3NN","outcome":"succeeded","data":{"host":"172.19.11.152","port":8123,"connected":false,"latency_ms":65,"error_code":"E_UNAVAILABLE"}}
{"task_id":"task-01M7G00NNGF83H1DRCDW412PXN","outcome":"succeeded","data":{"host":"172.19.11.152","port":22,"connected":true,"latency_ms":64}}
```

---

## 5. gpfas 状态（原始输出）

主验证轮因为 center 拒绝 `ssh_exec`，**一个字节都没拿到**。以下原始输出来自补充轮的真实
`ssh_exec`（§6）以及旁路直连 SSH（§8 同一台机），都如实列出、不合并美化：

| 来源 | 命令 | 原始输出 |
|---|---|---|
| 补充轮 `ssh_exec`（pi-ref） | 题面给的复合命令 | `000inactive\nUp 31 seconds\n`，`exit_code=0` |
| 补充轮 `ssh_exec`（opencode-ref） | 同上 | `000inactive\nUp 53 seconds\n`，`exit_code=0` |
| 补充轮 `ssh_exec`（workbuddy-ref） | 同上 | `000inactive\nUp 39 seconds\n`，`exit_code=0` |
| 旁路直连 SSH | `curl -w '%{http_code}' http://127.0.0.1:8123/api/v1/status` | `http_code=000`，`curl_exit=56`（连接被重置） |
| 旁路直连 SSH | `systemctl is-active gpfas-proxy` | `inactive` |
| 旁路直连 SSH | `docker ps --filter name=gpfas` | `gpfas-proxy｜Up 3 minutes｜0.0.0.0:8123->8123/tcp` |
| `tcp_probe` 8123（pi） | — | `connected:false`，`error_code:E_UNAVAILABLE` |
| `tcp_probe` 22（pi） | — | `connected:true`，`latency_ms:64` |

解读（只陈述事实，不替业务下结论）：

- `gpfas-proxy` 容器**在跑，但反复重启**：三次 `ssh_exec` 分别看到 `Up 31 seconds` / `Up 39 seconds` /
  `Up 53 seconds`，直连那次看到 `Up 3 minutes`；每次都是「刚起来」。
- 8123 没有可用监听：`curl` 拿 `000`、`tcp_probe` 报 `E_UNAVAILABLE`。
- `systemctl is-active gpfas-proxy` = `inactive`，说明它不是 systemd 托管的服务，只有容器。
- 复合命令 `exit_code=0` 是「链尾 `docker ps` 成功」的退出码，**不代表前两条成功**；
  且 stdout 三条结果无分隔符拼接成 `000inactive`，容易读错（缺陷 D3）。

---

## 6. 补充验证矩阵：当前源码 center（`http://172.17.0.1:18083`）

**这是对照实验，不是交付物验证。** 目的：把「client/edge 能力缺失」和「交付 center 陈旧」分开。
做法：用工作区当前源码 `python -m coglink.center serve` 起一个独立实例（18083，数据是运行中
center `/data` 的副本快照），edge 用同一份 `device.json` 连过去，client 用配置副本指向它。
交付包、交付 center 均未被修改；该实例在收尾时已停掉（见 §10）。

| 调用 | pi-ref | opencode-ref | workbuddy-ref |
|---|---|---|---|
| `doctor` 17 工具 / ok | ✅ | ✅ | ✅ |
| a. `ljb_devices` | ❌ 空（`stale=false`） | ❌ 空 | ❌ 空 |
| b. `ljb_connect` | ✅ `conn-01M7G030HH74MPV8GB2G2C5QY5` | ✅ `conn-01M7G03P34GDD5E9S6BV9V314W` | ✅ `conn-01M7G038T5VZYER1Z02QB82355` |
| c. `exec` | ✅ `exit_code=0` | ✅ `exit_code=0` | ✅ `exit_code=0` |
| d. `ssh_exec`（`auth`） | ✅ `exit_code=0` → `000inactive\nUp 31 seconds\n` | ✅ `exit_code=0` → `000inactive\nUp 53 seconds\n` | ✅ `exit_code=0` → `000inactive\nUp 39 seconds\n` |
| d2. `ssh_exec`（顶层 password） | ⚠️ `outcome=succeeded` 但 `exit_code=255` | ⚠️ 同左 | ⚠️ 同左 |
| e. `http_request` | ❌ `E_TASK_FAILED` / `ConnectError` | ❌ 同左 | ❌ 同左 |

`exec` 原始返回（pi-ref，另外两家 stdout 完全一致）：

```json
{"task_id":"task-01M7G030HKQQYCD63KVHN4PAGN","outcome":"succeeded","data":{"exit_code":0,
 "stdout":"corerain-Latitude-3420\nLinux corerain-Latitude-3420 7.0.0-43-generic #43-Ubuntu SMP PREEMPT_DYNAMIC Fri Oct 23 13:25:25 UTC 2026 x86_64 GNU/Linux\n",
 "stderr":"","stdout_truncated":false,"stderr_truncated":false,"duration_ms":12,"timed_out":false}}
```

`ssh_exec`（`auth.password`）原始返回（pi-ref）：

```json
{"task_id":"task-01M7G030K84393KJC8C8712G3H","outcome":"succeeded","data":{"exit_code":0,
 "stdout":"000inactive\nUp 31 seconds\n","stderr":"","stdout_truncated":false,
 "stderr_truncated":false,"duration_ms":510,"timed_out":false}}
```

`ssh_exec`（顶层 `password`，即题面示例写法）原始返回（pi-ref）：

```json
{"task_id":"task-01M7G0313D731TPYTAKXEWAWGZ","outcome":"succeeded","data":{"exit_code":255,
 "stdout":"","stderr":"corerain@172.19.11.152: Permission denied (publickey,gssapi-keyex,gssapi-with-mic,password).\r\n",
 "stdout_truncated":false,"stderr_truncated":false,"duration_ms":404,"timed_out":false}}
```

→ 顶层 `password` 被**静默丢弃**（`ssh_exec` 只认 `args.auth.password`/`auth.private_key_path`），
不是参数错误，而是退化成无口令登录后报 Permission denied。且外层 `outcome` 仍是 `succeeded`。
这解释了为什么题面原样写法必然失败（缺陷 D3）。

`http_request` 原始返回（pi-ref；opencode-ref 为 `req-01M7G03PQ6BZ1RKA77VGZR0K8E`，
workbuddy-ref 为 `req-01M7G039D8KKB7HZX2W0WGTPSQ`）：

```json
{"error": {"code": "E_TASK_FAILED", "message": "请求执行失败", "retryable": false,
 "source": "edge-agent", "request_id": "req-01M7G031G95SMVJ9Q9HJNJPGS0",
 "details": {"reason": "ConnectError"}}}
```

**status：未取到（响应没有 `status` 字段）；reachable：未取到（没有布尔字段）**。
这是真实结果：`172.19.11.152:8123` 本来就没有监听，与 §5 的 `tcp_probe` / `curl` 结论一致。

---

## 7. 算法 ↔ 点位映射

交付路径：`docs/probe/algorithm-point-mapping.csv`

- 行数：**21 行**（表头 1 行 + 数据 20 行）
- 表内总量：`vision_analysis_module.combination` 共 **330 行**（`select count(*)`）；
  CSV 按题面 SQL 的 `limit 20` 只导了前 20 行。
- 前 5 行（含表头）：

| combination_id | name | algorithm_id | camera_id |
|---|---|---|---|
| 4bbe2dfffb684be393167133611ed1b8 | 围栏缺失 | 4 | ed2975f66dce49d79b5e8cf4cfa1858e |
| 29ab83a20d4d4e96a1bfed0b9ff95902 | 围栏缺失 | 34 | ed2975f66dce49d79b5e8cf4cfa1858e |
| d4f625ab6c254c5cb8842483970a9fe6 | 围栏缺失 | 26 | ed2975f66dce49d79b5e8cf4cfa1858e |
| db412802a21a41fb845dc1c5dcbbcc40 | 煤量 | 7 | 4e29d0cacb614bd09aab6a6895ba9c42 |
| db87e7cf01be492e86890571dd3ac896 | 王磊鑫翻围栏 | 7 | adfce0bd670840ea995bfa69782592e5 |

**采集路径（必须如实说明）：不是经 `ssh_exec`。** 交付 center 拒绝 `ssh_exec`（§4），所以主验证轮
拿不到数据；补充轮虽然 `ssh_exec` 可用，但那份数据是对照 center 的产物。最终 CSV 是在宿主机上用
`sshpass` + `ssh corerain@172.19.11.152` 直连、再 `docker exec mysql mysql -uroot -p… -B -e "<题面 SQL>"`
采集的，属于**旁路取证**，不能算作 CogLink 产品链路验证通过。原样命令：

```
docker exec mysql mysql -uroot -pCORERAIN@mysql2024 -B -e "select c.combination_id, cam.name, c.algorithm_id, c.camera_id from vision_analysis_module.combination c left join universal_stream_manager.crCamera cam on cam.camera_id=c.camera_id limit 20"
```

（MySQL 客户端提示 `Using a password on the command line interface can be insecure.`，输出为
tab 分隔、共 21 行，已用 Python csv 模块转成标准 CSV。）

---

## 8. 缺陷与风险清单

| ID | 级别 | 问题 | 证据 | 影响 |
|---|---|---|---|---|
| D1 | **P0** | 交付 center 只放行 `tcp_probe`，与 client/edge 的 4 个动作不一致 | 运行镜像与被交付镜像 tar 内 `SUPPORTED_ACTIONS=frozenset({"tcp_probe"})`；三个 Agent 的 `E_INVALID_PARAMS / source=center` | `exec` / `ssh_exec` / `http_request` 全部不可用；R7 验收不通过 |
| D2 | **P0** | `ljb_devices` 恒返回空列表且 `stale:false` | 三个 Agent 三次 `total=0`；同一 device_id `ljb_connect` 成功；center `peers` 实际有 11 台设备 | Agent 无法发现设备，「先 devices 再 connect」的标准流程走不通，且空列表被标成新鲜数据，误导性强 |
| D3 | P1 | `ssh_exec` 参数层级无校验：顶层 `password` 被静默忽略，`outcome` 仍 `succeeded` | 顶层写法 `exit_code=255 / Permission denied`；`auth` 写法 `exit_code=0` | 用户按题面/直觉写法必然失败，且会被误读成「密码错」 |
| D4 | P2 | edge 注册 capabilities 漏报 `ssh_exec` / `http_request` | center peers 里该设备是 `["tcp_probe","exec","os=linux",...]`；补充轮 `ssh_exec` 实际成功 | 中心端/管理面按 capabilities 展示与选路会低估设备能力 |
| D5 | P1 | `build-edge-linux.sh` 双重缺陷：硬依赖 `uv`；`$RUN` 从未赋值 | 原始输出 `uv not found`；装上 uv 后 `line 27: RUN: unbound variable` | 交付包里的 edge 编译脚本按文档跑不通 |
| D6 | P2 | `http_request` 失败只有 `{"reason":"ConnectError"}`，无 status / reachable / URL / 底层异常 | 三份原始错误对象 | 无法区分「端口没开」「DNS 错」「TLS 错」「超时」 |
| D7 | P1 | 交付 center 包与源码脱节（release 流程只 `docker save`，不重建镜像） | pack 源 11:27、镜像 13:46，均来自 R7 前源码；工作区 src 已是 4 动作 | 同 D1 的根因；下次发版会重演 |

### D2 的代码级定位（只读，未改动）

`src/coglink/client/runtime.py`：

- `_refresh_snapshot()`（L414）只在 `_register()`（L166）里调用一次，而 `ws.register()` 只读到
  `registered` 帧就返回，`peers` 帧这时还没进读循环 → 快照被写成 `[]`，`fetched_at` 却是当前时刻；
- `sync_snapshot()`（L422）的 docstring 明写「读循环收到新的 `peers_update` 后同步一次」，
  但**全仓库没有任何调用点**（`grep -rn "sync_snapshot" src/` 只有定义本身）；
- `_route()`（L272）对 `peers` / `peers_update` 只做 `ws.on_frame()`，没有回调工具面。

结果就是：center 明明推了 11 台设备（裸 WS 直连可以看到），工具面永远是注册瞬间那份空快照，
并且 `stale=false`。读循环在 `9413a66`（P2-04 重连改造）里被改成由 `_supervise()` 驱动，
此后 `peers` / `peers_update` 帧只更新 `ws` 内部状态、不再回灌工具面；没有做逐提交 bisect，
但「`sync_snapshot` 有定义、全仓库无调用」这一点是确定的。

---

## 9. 未验证 / 不能下结论的项

- 交付 center 下的 `exec` / `ssh_exec` / `http_request`：**0 次成功执行**，全部在 center 白名单被拒，
  没有任何执行侧数据可评。
- `172.19.11.152:8123` 的 HTTP 状态码与可达性：两次链路（交付 center、对照 center）都取不到
  status；只能给出「端口无监听」的旁证（`000` / `E_UNAVAILABLE` / `ConnectError`）。
- `ssh_exec` 的 `password` 与 `private_key_path` 在交付 center 上无法区分对错（拒单早于参数校验）。
- Windows 包未构建、未测。
- 对照 center 使用的是 `/data` 的**副本**（含明文 token 与设备密钥），只在 18083 临时运行，不代表
  交付 center 已升级；不能用它替交付物背书。

---

## 10. 收尾

- 已停止并清理：交付 center 上的 edge（`/tmp/v/edge`，PID 108954/109169）、对照 edge（`/tmp/v/edge-ref`）、
  对照 center（18083，`/tmp/v/refcenter`）、对照 center 数据副本、容器内 `/tmp/v` 临时构建目录、
  各 Agent 的临时 HOME。
- 保留（用于复核）：`build/verify-r7/` 下的两个 tar.gz、`build/verify-r7/logs/<agent>/raw.jsonl`
  三份原始 JSON-RPC 记录、`docs/probe/algorithm-point-mapping.csv`。
- **注意**：`build/verify-r7/logs/` 中的原始报文含明文测试口令（`r7pi` / `r7oc` / `r7wb` / `<SSH_PASSWORD>`）
  与设备 device_id；对外交付前需脱敏或删除。
- 未改动 `src/`、`specs/`、`tests/`，未改动交付包内任何文件。

---

## 11. 复现命令（最短路径）

```bash
# 1) client
mkdir -p /tmp/v && cd /tmp/v && unzip -q <client-build.zip> && cd CogLink-Client-Build-1.0.0
PATH=<venv>/bin:/usr/bin:/bin bash build-client-linux.sh

# 2) edge（脚本有 D5 缺陷，需注入 RUN）
PATH=/home/corerain/.local/bin:<venv>/bin:/usr/bin:/bin RUN=python3 bash build-edge-linux.sh

# 3) 起 edge（真实宿主机）
tar xzf dist/CogLink-Edge-1.0.0-linux-x86_64.tar.gz -C /tmp/v/edge
cd /tmp/v/edge/CogLink-Edge-1.0.0-linux-x86_64 && setsid nohup ./start.sh > edge.log 2>&1 &
grep "edge 已注册" logs/edge.log        # device_code 在同目录 state/device.json

# 4) Agent：HOME=<独立目录> bin/coglink-client doctor，然后 stdio JSON-RPC 调 mcp
#    注意 ljb_call 用 args（不是 params）；ssh_exec 的密码放 args.auth.password
```
