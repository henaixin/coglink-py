# CogLink

本地 MCP 控制端（`local-client`）、中心服务（`center`）与边缘执行器（`edge-agent`）的 Python 实现。

规格基线见 `docs/refactor/`（只读），本轮范围见 `specs/R1-P0P1.md`。

## 前置条件

- Python 3.12+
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
```

跑全量测试时建议给 pytest 一个工作区内的临时目录，避免沙箱 `/tmp` 太小：

```bash
TMPDIR=$PWD/.review-tmp/wb uv run pytest -q
```

## 起三端

三个入口都装成了 console script（`pyproject.toml` 的 `[project.scripts]`，依据 `08` §5/§六），
`python -m` 与脚本等价：

| 进程 | console script | 模块入口 |
|---|---|---|
| center | `coglink-center` | `python -m coglink.center` |
| edge-agent | `coglink-agent run` | `python -m coglink.edge run` |
| local-client | `coglink-client` | `python -m coglink.client` |

### 1. center

```bash
coglink-center --config ./center.yaml --host 127.0.0.1 --port 8181
```

`--config` 省略时默认 `/etc/coglink/config.yaml`；`--host` / `--port` 覆盖配置里的监听地址。
启动时会建齐三个库（`admin` / `forward` / `knowledge`）并执行 schema v1 迁移。
配置有误时会逐条打印哪个字段错在哪，退出码 `2`。

### 2. edge-agent

edge 的连接密码来自 **`<state_dir>/device.json` 的 `device_secret`**（`08` §六 的正式路径，
文件权限应为 `0600`）。正式流程由 enroll 写入；enroll 链路属 P5，本地联调时手写一份：

```json
{ "device_id": "edge-1", "device_secret": "change-me" }
```

```bash
coglink-agent run --config ./edge.yaml
```

`--config` 默认 `/etc/coglink-agent/config.yaml`。断线后按 `center.reconnect_min_ms` /
`center.reconnect_max_ms` 做指数退避重连（`08` §六）。**不补传**：断线期间的任务不缓存（`outbox` 属 P5）。

### 3. local-client（MCP）

```bash
coglink-client mcp          # stdio MCP server，给 MCP 宿主连
coglink-client doctor       # 自检：配置、凭据、能否连上 center
coglink-client run          # 前台跑，看日志
```

`mcp` 子命令在同一个事件循环里并发跑「读循环」和「stdio MCP server」，因此
`connect_response`、`result`、`error`、`ping` 都能被及时消费。

## 跑一次端到端

三端起齐之后，在 MCP 宿主里依次调用：

```jsonc
// 1) 建会话：conn_id 由 local-client 生成（05 §4.1），格式 conn-<ULID>
{"tool": "ljb_connect", "arguments": {"device_id": "edge-1", "password": "change-me", "purpose": "联调"}}
// → {"conn_id": "conn-01J...", "ok": true}

// 2) 探一个开着的端口：连得上是成功执行的动作结果
{"tool": "ljb_call", "arguments": {"action": "tcp_probe",
  "params": {"host": "127.0.0.1", "port": 22, "timeout_ms": 2000}}}
// → {"task_id": "task-01J...", "outcome": "succeeded", "data": {"connected": true, ...}}

// 3) 探一个没人监听的端口：仍然 outcome=succeeded，但 connected=false + error_code
//    （11 §8.4：连不上是动作结果，不是任务失败）
```

设备在不在线**以 center 的 `connect_response` 为准**：本地 `peers` 快照只作提示，
快照陈旧时不会误杀刚上线的设备。设备不存在时 `ljb_connect` 返回 `E_DEVICE_NOT_FOUND`。

这条链路有一个真三端的集成用例兜底（真 center + 真 edge + 真 client，不 mock transport）：

```bash
uv run pytest -q tests/integration/test_e2e_three_tier.py
```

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
