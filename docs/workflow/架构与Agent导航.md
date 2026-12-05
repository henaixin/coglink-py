# 架构与 Agent 导航

> 目标：让新 Agent 在改代码前知道**东西在哪、状态怎么流、哪些边界不能碰**。
> 深规格仍以 `docs/refactor/`（只读）和 `specs/` 为准；本页只做导航。
>
> 总览图：`docs/workflow/diagrams/coglink-architecture.svg`（同名 PNG，构建见同目录 `README.md`）。

## 1. 模块地图

| 层 | 位置 | 职责 |
|---|---|---|
| 协议 | `src/coglink/protocol/` | WS/HTTP 消息模型、冻结错误对象与码表 |
| 公共 | `src/coglink/common/` | 配置、SQLite/SingleWriter、凭据、ID/时间、日志、原子写 |
| center | `src/coglink/center/` | FastAPI 装配、WS 转发、enroll、admin、知识库、watchdog |
| center.forward | `center/forward/` | `auth` 注册、`enroll` 登记、`hub` 路由、`tasks` 状态、`watchdog` 判死 |
| center.admin | `center/admin/` | 登录/会话/角色、任务与设备、审计、token、页面、幂等 |
| center.knowledge | `center/knowledge/` | 提交、发布、bundle 构建/校验、KB 鉴权 |
| client | `src/coglink/client/` | MCP 17 工具、WS runtime、会话表、本地任务等待、KB 同步 |
| edge | `src/coglink/edge/` | WS 注册/收帧、runner、进程组、状态文件、GUI/命令 |
| 动作 | `src/coglink/actions/` | `exec`、`http_request`、CRIP、串口等动作实现 |
| 交付 | `ops/docker/center/`、`tools/` | 安装/升级、compose、打包、导出、校验 |

## 2. 关键状态机

### 任务（center `task.status`）

```text
pending / dispatched / running
  ├─ succeeded | failed
  ├─ timeout_not_started | timeout_unknown
  └─ cancelled
```

- 终态只写一次；迟到 progress/result 只记事件，不覆盖终态。
- `control(cancel)` 目前只记录请求；终态与实际进程终止的待决事项见[项目状态](项目状态.md) §三之十三。
- watchdog 判死窗口契约见[项目状态](项目状态.md) §三之十二。

### 会话（client `SessionState`）

```text
connecting → ready ⇄ degraded
      └────→ lost → ready
```

- `lost` 表示连接已断；不得在 `lost` 上继续下发任务。
- client 断线后，已建立的会话可能短暂保持 `ready`。历史记录见[审计台账对照表](审计台账.md#旧编号与项目状态对照)。

### 设备身份

```text
enroll → active(enabled=1)
  ├─ reset(reenroll_required_at) → 旧 secret 拒绝，重领新身份
  ├─ disable/restore(enabled)
  └─ purge(purged_at)
```

- `client_token`、`edge_enroll_token`、`device_secret`、admin token 四类凭据不可混用。
- enroll token 用可检索的 SHA-256 指纹；principal 用带盐哈希，注册时先按身份查行再校验。

## 3. 不可破坏的不变量

1. MCP 工具固定 17 个；不新增/删除，扩展走 action 参数。
2. 错误码固定 46 个；不改枚举，靠 message/hint/details 区分。
3. WS 信封不新增消息类型。
4. 配置模型 `extra=forbid`；改键必须同步示例、部署脚本与手册。
5. 三库各自 `SingleWriter`；业务写不能绕过写队列。
6. 任务终态只写一次；结果落库与转发顺序不能反过来。
7. 秘密只存哈希或以 `Secret`/`SecretStr` 承载；日志、错误、页面、审计不得出现明文。
8. 发布包先校验 `SHA256SUMS` + `manifest.json`，再 `docker load`。
9. `docs/refactor/` 只读；变更写 `specs/`、`docs/delivery/`、`docs/workflow/`。

## 4. 安全边界

| 边界 | 入口 | 校验 |
|---|---|---|
| client WS | `/ws/v1/client` | `client_token` → `principal(role=client)` |
| edge WS | `/ws/v1/edge` | `device_secret` → `principal(role=edge)` + 生命周期状态 |
| edge enroll | `POST /api/v1/edge/enroll` | enroll token 指纹、批次限额/时效/吊销、IP 限流 |
| KB HTTP | `/api/v1/kb/*` | `client_token` + `X-CogLink-Node-Id`；缺少身份头时默认只校验第一个启用的 client（[项目状态](项目状态.md) A3 / R22）。多 client 扫描由 `knowledge.compat_client_scan` 控制，关闭条件见[审核决定 #8](收口待定项-20261205.md) |
| admin API/page | `/api/v1/admin/*`、`/admin/*` | Bearer/cookie 会话 + 角色门 + CSRF |
| 本机秘密 | `data/`、`~/.config`、token 文件 | 目录/文件权限、原子写、不打印 |
| TLS | 部署层反向代理 | compose 内仍是 HTTP；生产必须由 nginx/证书终结 |

## 5. 改功能去哪里

| 需求 | 首选位置 | 同时检查 |
|---|---|---|
| 新动作能力 | `src/coglink/actions/` + edge runner | 不新增 MCP 工具；参数校验与错误码复用 |
| 任务/进度/结果字段 | `protocol/ws.py` + center tasks + edge runner | 契约冻结；客户端 waiter、审计、watchdog |
| 配置键 | `common/config.py` | `center.yaml.example`、部署脚本、测试、手册 |
| 管理 API | `center/admin/*` | 角色矩阵、审计、幂等、页面是否需要入口 |
| KB 同步/发布 | `center/knowledge/` + `client/sync_tools.py` | bundle/hash、原子 mirror、pending report、`sync_*` 工具 |
| 凭据/轮换 | `common/credentials.py`、`tokens_sync`、部署脚本 | 哈希查询方式、撤销语义、0600、重启行为 |
| 安装/升级 | v2 见 [CI/CD 交付手册](../deployment/CI-CD-交付手册.md) 阶段 B；v1 使用 `tools/deploy_center.sh` | SHA/manifest、双架构、备份/回滚、v2 包名 |
| 新 Agent 工作流 | `docs/workflow/项目接管-新Agent.md` | 审计台账、未收口登记、测试流程 |

## 6. 测试矩阵

| 范围 | 命令 / 位置 | 适用改动 |
|---|---|---|
| 快速定向 | 改动文件旁的 `tests/unit/test_*.py` | 任何修复先跑最小集 |
| 单测 + 契约 | `uv run --frozen pytest -q tests/unit tests/contract` | 常规合并门禁 |
| 集成 | `tests/integration/` | WS、enroll、KB、重启恢复 |
| center 脚本 | `bash ops/docker/center/verify.sh` | 安装/部署脚本 |
| 全量回归 | `docs/delivery/测试流程.md` | 发版前，含双架构与真机项 |
| 格式/类型 | `.venv/bin/ruff check .`、`.venv/bin/mypy src` | Python 改动 |

测试环境陷阱：历史文档要求清掉 `http_proxy` 与 `DISPLAY`，否则 `doctor`/edge GUI 用例可能假红或挂起。

## 7. 已知陷阱

- watchdog 默认 heartbeat 为 30s，复核窗口为 10s，长任务可能误判。见[项目状态](项目状态.md) §三之十二。
- `tokens_sync` 的撤销与轮换语义见[项目状态](项目状态.md) §三之十二和 R22。
- 管理端同一幂等 key 的并发请求可能重复执行。见[项目状态](项目状态.md) §三之十三。
- 默认管理员密码与 8080 暴露策略的历史记录见[审计台账对照表](审计台账.md#旧编号与项目状态对照)，当前默认密码状态见[项目状态](项目状态.md) §五。
- 测试若从源码树直接跑 center 安装脚本，它要求真实包内 `manifest.json`/`SHA256SUMS`；用交付包夹具测试。

## 8. 审计入口

1. 先读[项目状态](项目状态.md)确认现行审计编号和结论。历史编号查[审计台账对照表](审计台账.md#旧编号与项目状态对照)。
2. 对本页的“已知陷阱”先找现有失败用例/规格，不要直接改。
3. 修完在项目状态记录处理结果、验证证据、残余风险和下一步负责人。
4. 代码只 `git add` 本次改的文件，不 `git add -A`。
