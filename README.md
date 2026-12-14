# CogLink

本地 MCP 控制端（`local-client`）、中心服务（`center`）与边缘执行器（`edge-agent`）的 Python 实现。

从 [AGENTS.md](AGENTS.md) 接手。当前版本、验收基线与下一步见[项目状态](docs/workflow/项目状态.md)。历史设计规格见 `docs/refactor/`（只读）。

## 部署与升级（傻瓜教程）

不读源码、只照着敲命令，看 [`docs/quickstart/`](docs/quickstart/README.md)：

| 场景 | 文档 |
|---|---|
| center 全新部署 | [01-center-deploy.md](docs/quickstart/01-center-deploy.md) |
| client 安装并连上 center | [02-client-install.md](docs/quickstart/02-client-install.md) |
| edge 安装、换令牌、升级 | [03-edge-token-and-rebuild.md](docs/quickstart/03-edge-token-and-rebuild.md) |
| center 升级到 2.1.0 | [06-center-upgrade.md](docs/quickstart/06-center-upgrade.md) |
| client 换新 center / 新 CA | [07-client-upgrade.md](docs/quickstart/07-client-upgrade.md) |

设计与验收判据见 [`docs/refactor/08-部署与升级.md`](docs/refactor/08-部署与升级.md)。
下面的「起三端」是**开发调试**用法，不是装包流程。

## 前置条件

- 开发与 CI 使用 Python 3.12。包元数据声明 `requires-python >=3.11`。
- [`uv`](https://docs.astral.sh/uv/)：本机装在 **`~/.local/bin/uv`**，不在默认 `PATH` 里。
  用之前先确认：

  ```bash
  export PATH="$HOME/.local/bin:$PATH"
  uv --version
  ```

  没装的话按官方脚本装一次即可（`curl -LsSf https://astral.sh/uv/install.sh | sh`）。

## 开发

```bash
uv sync --all-groups
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run pytest -q
# 并行跑单元 + 契约（pytest-xdist）：
uv run --frozen pytest -q -n 4 -m "not serial" tests/unit tests/contract
```

并行度按内存给，不是按核数：本仓库实测 8 核 / 15 GB 且 swap 已满，`-n 4` 是上限；
3 核机器用 `-n 2`。并行不安全的用例用 `@pytest.mark.serial` 标记，不会被上面的
`-m "not serial"` 选中，CI 另起一步串行执行（清单与原因见
[docs/delivery/测试流程.md](docs/delivery/测试流程.md) 的「五之八」）。

跑全量测试时建议给 pytest 一个工作区内的临时目录，避免沙箱 `/tmp` 太小：

```bash
TMPDIR=$PWD/.review-tmp/wb uv run pytest -q
```

## 起三端

有**两种**等价起法，按本机是否装了本包选一种即可：

- **装了包**（`uv sync --all-groups` 会把本包装进 `.venv`）：用 console script。
- **没装包**（例如手边这个 `.venv` 里没有 `coglink-*`，因为它没装过本包、也没有 pip）：
  用 `python -m`。这不是 `pyproject.toml` 的问题——`[project.scripts]` 已经声明好了，
  只是这个环境没执行过安装。

| 进程 | console script（装了包） | 模块入口（没装包） |
|---|---|---|
| center | `coglink-center` | `python -m coglink.center` |
| edge-agent | `coglink-agent run` | `python -m coglink.edge run` |
| local-client | `coglink-client` | `python -m coglink.client` |

脚本命名依据 `08` §5/§六（systemd 单元里写的是 `coglink-agent run`）。
装包的两条命令：

```bash
uv sync --all-groups          # 建 .venv 并安装本包 + 全部依赖
uv run coglink-center --help  # console script，等价于 .venv/bin/coglink-center
```

### 1. center

```bash
coglink-center --config ./center.yaml --host 127.0.0.1 --port 8181
# 没装包时：
python -m coglink.center --config ./center.yaml --host 127.0.0.1 --port 8181
```

`--config` 省略时默认 `/etc/coglink/config.yaml`；`--host` / `--port` 覆盖配置里的监听地址。
启动时会建齐三个库（`admin` / `forward` / `knowledge`）并执行 schema v1 迁移。
配置有误时会逐条打印哪个字段错在哪，退出码 `2`。

> Center v2 的首次部署见 [CI/CD 交付手册](docs/deployment/CI-CD-交付手册.md) §4。升级见[交付与部署手册](docs/deployment/交付与部署手册.md)。安装脚本支持 Compose v2 的 `docker compose` 和 `docker-compose` 两种命令。

### 2. edge-agent

edge 的连接密码来自 **`<state_dir>/device.json` 的 `device_secret`**（`08` §六 的正式路径，
文件权限应为 `0600`）。正式流程由 enroll 写入；enroll 链路属 P5，本地联调时手写一份：

```json
{ "device_id": "edge-1", "device_secret": "change-me" }
```

```bash
coglink-agent run --config ./edge.yaml
# 没装包时：
python -m coglink.edge run --config ./edge.yaml
```

打包版按 `--state-dir`、`COGLINK__AGENT__STATE_DIR`、exe 同级 `state/` 的顺序选择状态目录。
源码运行时，未显式覆盖的路径取配置文件中的 `agent.state_dir`。`status` 和 `status --json`
都会显示实际使用的目录。`--state-dir` 放在子命令后，指向已存在且可写的目录。

搬迁设备时一起复制 exe 与完整 `state/`。如旧版将状态写在其他目录，升级时用
`run --state-dir <旧目录>` 或环境变量可指定旧状态。显式加载外部配置时，若 exe 同级目录
没有设备身份，打包版会沿用配置中已有 `device.json` 的目录。Linux systemd 安装默认沿用系统
状态目录，并在注销或缺少身份时停止自动重启。`run` 缺少设备身份时会给出指引。
首次登记使用 `coglink-agent enroll --token <code>`。后台注销后，向管理员索取新令牌并用
`coglink-agent enroll --token <code> --replace` 显式替换身份。同一 `install_id` 换码不增加令牌用量。
打包版用 `coglink-edge` 执行同样的子命令。

#### systemd 首次登记与注销恢复

先执行 `sudo systemctl cat coglink-edge.service`。使用单元 `ExecStart` 中的二进制和外部
`--config` 参数（如果有），状态目录取单元的 `COGLINK__AGENT__STATE_DIR` 或启动日志所提示的
实际目录。以下例子使用 `/var/lib/coglink-edge`，请替换为服务的实际路径。首次安装后先登记，
再启动服务。将 `$EDGE_BINARY` 设为单元中二进制的绝对路径，`$ENROLL_TOKEN` 设为管理员发放的令牌。
如果单元使用外部配置，在登记命令后加同一份 `--config`。

```bash
sudo "$EDGE_BINARY" enroll --token "$ENROLL_TOKEN" --state-dir /var/lib/coglink-edge
sudo systemctl restart coglink-edge.service
```

后台注销后先停止服务，换用管理员发放的新令牌，在同一登记命令后加 `--replace`。保留原目录里的
`install_id` 和 `device.json`，登记成功后再重启服务。如果中心签发成功但本地提交失败，先修复
状态目录，再重跑原 `--replace` 命令。若 `device.json.pending` 已落盘，重试直接提交该文件。
待提交文件尚未落盘时，重试仍使用原 `install_id` 向中心请求换码。

配置优先级为子命令的 `--config`、`COGLINK_EDGE_CONFIG`、构建期内嵌配置。源码运行须显式指定配置路径。
断线后按 `center.reconnect_min_ms` /
`center.reconnect_max_ms` 做指数退避重连（`08` §六）。**不补传**：断线期间的任务不缓存（`outbox` 属 P5）。

### 3. local-client（MCP）

```bash
coglink-client mcp          # stdio MCP server，给 MCP 宿主连
coglink-client doctor       # 自检：配置、凭据、能否连上 center
coglink-client run          # 前台跑，看日志
# 没装包时把 coglink-client 换成 python -m coglink.client
```

`mcp` 子命令在同一个事件循环里并发跑「连接守护」和「stdio MCP server」，因此
`connect_response`、`result`、`error`、`ping` 都能被及时消费。

**断线会自己重连**：按 `center.reconnect_min_ms` / `center.reconnect_max_ms` 做有上限的
指数退避（`05` §七 第 6 条），重连成功后重新 `register`。断线那一刻在途任务落
`timeout_unknown`，重连后若 center 还能给出真实结果，会被修正成真实终态（D-2）。

**TLS**：`center.tls_verify: false` 只在 `wss://` 下生效——`ws://` 本就不加密，
`websockets` 对 `ws://` 传 `ssl=` 会直接抛 `ValueError`。所以本机联调（`ws://`）
可以放心写 `tls_verify: false`。

## 跑一次端到端

三端起齐之后，在 MCP 宿主里依次调用：

```jsonc
// 1) 建会话：conn_id 由 local-client 生成（05 §4.1），格式 conn-<ULID>
{"tool": "ljb_connect", "arguments": {"device_id": "edge-1", "password": "change-me", "purpose": "联调"}}
// → {"conn_id": "conn-01J...", "device_id": "edge-1", "purpose": "联调", ...}

// 2) 探一个开着的端口：连得上是成功执行的动作结果
//    注意工具入参是 args（不是 params）
{"tool": "ljb_call", "arguments": {"action": "tcp_probe",
  "args": {"host": "127.0.0.1", "port": 22, "timeout_ms": 2000}}}
// → {"task_id": "task-01J...", "outcome": "succeeded", "data": {"connected": true, ...}}

// 3) 探一个没人监听的端口：仍然 outcome=succeeded，但 connected=false + error_code
//    （11 §8.4：连不上是动作结果，不是任务失败）
```

设备在不在线**以 center 的 `connect_response` 为准**：本地 `peers` 快照只作提示，
快照陈旧时不会误杀刚上线的设备。设备不存在时 `ljb_connect` 返回 `E_DEVICE_NOT_FOUND`。

这条链路有真三端的集成用例兜底（真 center + 真 edge + 真 client，不 mock transport），
其中最后一条用**真实 MCP 客户端**（`mcp` SDK 的 stdio client）走一遍上面这个入口：

```bash
uv run pytest -q tests/integration/test_e2e_three_tier.py
```

9 条用例覆盖：`tcp_probe` 成功 / 连不上仍算执行完成 / center 入口拒绝（2 参）/
断线重连后对齐 / connect 到不存在的设备 / `ws://` + `tls_verify: false` /
center 重启后自动重连 / 真实 MCP session 调 `ljb_connect` + `ljb_call`。

## 目录

| 路径 | 用途 |
|---|---|
| `src/coglink/protocol/` | 17 工具名、错误码、WS 消息、HTTP 路由的常量与模型 |
| `src/coglink/common/` | 配置、日志、数据库访问层、ID 与时间 |
| `src/coglink/client/` | local-client（唯一 MCP 入口）；`runtime.py` 是装配层 |
| `src/coglink/center/` | center 的 `admin` / `forward` / `knowledge` 三面 |
| `src/coglink/edge/` | edge-agent |
| `migrations/` | 三个 SQLite 数据库的 schema v1 |
| `tests/` | unit / contract / integration / e2e |
