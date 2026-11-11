# CogLink

本地 MCP 控制端（`local-client`）、中心服务（`center`）与边缘执行器（`edge-agent`）的 Python 实现。

规格基线见 `docs/refactor/`（只读），本轮范围见 `specs/R1-P0P1.md`。

## 开发

```bash
uv sync --all-groups
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run pytest -q
```

## 目录

| 路径 | 用途 |
|---|---|
| `src/coglink/protocol/` | 17 工具名、错误码、WS 消息、HTTP 路由的常量与模型 |
| `src/coglink/common/` | 配置、日志、数据库访问层、ID 与时间 |
| `src/coglink/client/` | local-client（唯一 MCP 入口） |
| `src/coglink/center/` | center 的 `admin` / `forward` / `knowledge` 三面 |
| `src/coglink/edge/` | edge-agent |
| `migrations/` | 三个 SQLite 数据库的 schema v1 |
| `tests/` | unit / contract / integration / e2e |
