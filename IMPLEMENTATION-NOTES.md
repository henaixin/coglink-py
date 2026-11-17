# IMPLEMENTATION-NOTES

> 记录 `09` §九 要求的实现假设，以及 `09` §3.2「可自行决定」项的具体选择。
> 落点说明：`09` §九.2 写作 `docs/refactor/IMPLEMENTATION-NOTES.md`，但 `docs/refactor/` 在本轮是只读规格，
> 故按本轮约定落在仓库根。本文件不改变任何外部契约。

---

## 一、依赖（`09` §四 白名单外，已获批准）

| 依赖 | 用途 | 为什么不能不加 | 替代方案 | 维护风险 |
|---|---|---|---|---|
| `pyyaml` | 解析 `11` §2 的三份 YAML 配置样例 | 配置格式是 YAML（`client.yaml` / center / edge），换 TOML/JSON 等于改外部契约 | 手写 YAML 子集解析器 | 低：PyYAML 长期维护，`safe_load` 即可 |
| `keyring` | `11` §2.1 的 `token_store=keyring` 模式 | 三模式是契约值，缺 keyring 只能降级为内存，等于改契约 | 无安全存储时降级为内存 + `warnings`（仅作为运行时回退，不作为模式缺失的替代） | 低：无桌面会话时后端不可用，由 P1-03 的探测与回退覆盖 |

构建期依赖（非运行期，不进入 `uv.lock` 的运行依赖集）：`hatchling`，用于产出可安装包。
`09` §四 未列构建后端；选 `hatchling` 而非 `setuptools` 的理由：纯 Python、无需 `setup.py`、与 `src/` 布局直接对应。

本轮**未**引入：`mcp`（R2）、`jinja2`/htmx/`playwright`（R4）、`asyncssh`/`PyInstaller`（R5）。

## 二、P0-01 仓库骨架

1. **`migrations/` 建三个目录**（`center_admin` / `center_forward` / `center_knowledge`）。
   `07` §2.1 的目录树只画了后两个，但 `04` §三 与 `10` DB-001 都要求三个库，DB-001 还点名
   `edge_enroll_token` / `edge_enroll_event`（在 `forward.db`）。按 `07` §一.1「契约优先于目录树示意」取三个。
2. **CLEAN-001~005 的扫描范围**：`src/`、`migrations/`、`ops/`、`pyproject.toml`。
   `docs/` 与 `specs/` 是规格原文（其中 `legacy` / `v1_compat` 命中 11 个文件、旧产品名命中 5 个），
   属规格叙述而非实现残留。扫描实现还会拒绝「扫描根缺失」，避免目录不在时静默通过。
3. **`tests/` 不放 `__init__.py`**，靠 `testpaths` + 唯一文件名避免模块名冲突；夹具统一进 `tests/conftest.py`。
4. **mypy 关闭 `Any`**：`disallow_any_explicit = true` + `strict = true`，对应 `07` §2.3「公共接口不得 `Any`」。
5. **`pytest-asyncio` 的 `asyncio_default_fixture_loop_scope` 显式设为 `function`**，消除默认值变更告警。

## 三、P0-02 协议骨架

1. **`common/ids.py` 与 `common/time.py` 落在 P0-02**，虽然 `07` P0-02 只写 `protocol/`。
   理由：它们被 `07` §2.3 强制（ULID / UTC RFC 3339），而 P0-04 一旦建表就要落 `*_id` 与 `created_at`；
   等到那时再补会让 P0-04 反向依赖 P0-02 之外的东西。
   ULID 用标准库实现（Crockford Base32，48 位毫秒 + 80 位随机），**不引第三方 ULID 库**。
2. **WS 消息类型是 14 个取值**：`05` §二 是 13 行，其中 `ping` / `pong` 同行。
   表里写「13 类、14 个 type 值」，测试按 14 个取值断言。
3. **`ErrorObject.to_wire()` 统一 `exclude_none=True`。** `03` §1.2 把 `hint` / `details` 标为可选字段，
   可选的含义是「缺省时不出现」，而不是出现 `null`。MCP / WS / HTTP 三种包装都必须走这个方法，
   避免同一对象出现两种形状；`model_dump()` 仍可直接调用（P1-01 的映射逻辑会复用它）。
4. **`retryable` 由码表决定**：`ErrorObject` 在构造期校验 `retryable == RETRYABLE[code]`，
   传错值直接报错，不允许「同一个 code 两种 retryable」。
5. **路由常量保留原文写法**：`{path:path}` 与 `{id}` 按 `04` 原样保留（前者是 FastAPI 的路径转换器，
   后者是 `04` 表格里的原始参数名），不在常量层做统一改名。
6. **`protocol/` 无 handler 的守卫**：`tests/contract/test_tools_exist.py::test_no_handler_in_protocol_package`
   用 AST 断言 `protocol/` 内不存在 `handle_*` / `on_*` / `dispatch_*` 函数，也不 import
   `fastapi` / `starlette` / `uvicorn`。这是把 `specs/R1-P0P1.md` §3 的越界条款变成可执行断言。

## 四、P0-03 配置模型与启动校验

1. **必填 vs 默认**：`11` §2 的三份样例逐字段建模，**只有部署相关、猜错代价高的字段无默认值**
   （`client.id/name`、`center.ws_url/api_url`、`knowledge.node_id`、`server.public_url`、
   `storage` 四个路径、`logging.file` 或 `logging.dir`）；其余超时/上限/开关全部按样例值给默认值。
   依据 `09` §七.7「所有配置有默认值和启动校验；生产缺少必填项时拒绝启动」。
2. **`credentials` 段是必填**，且 `token_store` 必须与实际来源匹配（`keyring` → 需 `client_token_ref`，
   `inline` → 需 `token`）。理由：`09` §3.1「全系统只有两个 token」，控制端没有 token 无法注册 WS、
   也无法访问 `/api/v1/kb/*`，静默启动只会把错误推到第一次调用。
   `file` 模式的 `client.token` 读取与 `keyring` 探测属 P1-03，不在此处。
3. **`ConfigError` 不是 `CogLinkError`**：配置失败发生在进程启动期，此时还没有 `request_id`，
   也没有可回传的 MCP/WS/HTTP 调用方，因此不套用 `03` §1.2 的错误对象（该对象只描述工具调用结果）。
   它携带 `errors: tuple[(字段路径, 原因)]`，`str()` 直接给出 `字段 — 原因` 列表。
   码表里没有配置类错误码（`03` §五 只有 `E_INTERNAL` 兜底），故不新增码。
4. **校验先于一切副作用**：`load_*_config` 只读文件、不建目录、不碰数据库，因此 CFG-001 的
   「不产生半初始化数据库」由调用顺序保证（测试断言目标目录仍为空）。
5. **禁用键扫描在 pydantic 之前**：`device_id` / `device_secret` / `secret_ref` 若交给 `extra=forbid`，
   报错会是「未知字段」，无法满足 CFG-005「提示身份只在 `<state_dir>/device.json`」。
   故先对原始 mapping 递归扫描（含列表内的元素，报完整路径），命中即定向报错。
   `11` §2.1 的**控制端**旧字段（`client_secret_ref` / `node_token_ref` / `manage_token_ref` /
   `management_token` / `auto_sync` / `negative_cache_seconds`）按 `specs/R1-P0P1.md` §1 归 P1-03，
   复用同一张 `_FORBIDDEN_KEYS` 表追加即可。
6. **环境变量覆盖**：`COGLINK__SECTION__KEY` 只支持两段（段名 + 键名），段名与键名大小写不敏感
   （`WS_URL` → `ws_url`）。覆盖值先注入原始 mapping 再交给 pydantic，因此未知段/未知键会走
   `extra=forbid` 报错而不是被忽略；格式不合法的变量名（如 `COGLINK__LOG_LEVEL`）直接报错。
   分层优先级（默认值 < 文件 < env < 显式入参）与 `config show` 归 P1-05。
7. **`public_view()` 按字段名掩码**（`token` / `secret` / `device_secret` / `secret_hash` / `password` …），
   `client_token_ref` **不掩码**——它是 keyring 条目名，不是 secret 本体。
   加载成功时以 INFO 打印 `public_view()`，即 CFG-002 的「日志不回显 secret」。
   P1-02 做结构化日志时若需要统一的脱敏键集，应复用 `common/config.py::SENSITIVE_KEYS` 而不是再建一份。
8. **mypy 对 `yaml` 开 `ignore_missing_imports`**（`pyproject.toml` 的 overrides），
   因为 `types-PyYAML` 不在 `09` §四 白名单内，按硬约束 #3 不新增依赖。
   `yaml.safe_load` 的返回值在 `_read_raw()` 内立即用 `isinstance` 收窄为 `dict[str, object]`，
   不流向任何公共接口（无 `Any`）。
9. **样例文件落在 `ops/examples/`**：`client.yaml`、`center.yaml`、`agent.yaml`。
   `agent.yaml` 这个名字取自 `08` §六 的安装命令（`sudo install -m 0600 ops/examples/agent.yaml …`），
   `12` 的 `install.json` 示例里写的是 `/etc/coglink-edge/edge.yaml`，两者冲突；
   两份文档都只是示意路径，真正落点由部署文档决定，本轮只固定文件名并与 `08` 保持一致。

## 五、P0-04 三库 schema 与 DB 访问层

1. **DDL 逐字来自 `11` §3.1/3.2/3.3**，范围 = 这三节的**全量**表与索引；不含 §3.4（本地知识库库，P3 的
   client 侧）与 §3.5（edge outbox，本轮规格明确排除）。已用一次性脚本把三份 `.sql` 与文档代码块
   逐条比对（去注释、折叠空白后完全相同）：admin 8 条、forward 16 条、knowledge 13 条。
2. **`schema_meta` 由迁移器建立并维护**，迁移文件里不重复写。`11` §三 给的
   `CREATE TABLE schema_meta` + `INSERT ... '1'` 是「每个库最终包含这两样」的描述；
   若把 `INSERT` 放进迁移脚本，重复执行与版本回退都靠 `INSERT OR IGNORE` 兜着，反而容易写出
   既不幂等也说不清当前版本的东西。迁移器的做法是：同一事务内 `CREATE TABLE IF NOT EXISTS` +
   `INSERT OR IGNORE ... '0'` + 逐条应用 `version > current` 的脚本 + `UPDATE value`。
3. **迁移必须单事务，故不用 `executescript()`**：它会在执行前隐式 `COMMIT` 掉挂起事务，
   `ROLLBACK` 就落空，DB-003 直接失效。改用 `split_statements()` 按
   `sqlite3.complete_statement` 切分后逐条 `execute`——注释与字符串里的分号都不会切错
   （`test_split_statements_handles_comments_and_strings` 盯着这一点，含一个未闭合语句的负向用例）。
   变异自检：换回 `executescript` 后 14 个用例变红。
4. **`SingleWriter` 的读也走同一条队列**：`busy_timeout` 只是兜底，R1 规模（单团队、低并发）
   不需要为读再开第二条连接，而走队列能保证「读到自己刚写的行」。
   作业扔进默认线程池执行（`asyncio.to_thread`）以免长事务卡住事件循环；连接以
   `check_same_thread=False` 打开，串行化由队列而不是 SQLite 的锁保证。
5. **迁移不走 `SingleWriter`**：迁移发生在启动期、服务还没接客，用独立连接同步跑；
   把它塞进队列只会引入「谁来 start 消费者」的先后依赖。
6. **`busy_timeout = 5000` 与标准库默认值同值**：`sqlite3.connect()` 的 `timeout` 默认就是 5.0 秒，
   所以「删掉这条 PRAGMA」在观测上无差别（变异自检时确认了这点）。保留 PRAGMA 是防御性的
   （防止将来有人显式传 `timeout=0`），测试断言的是**连接上的实际值**，不是「PRAGMA 语句存在」。
7. **迁移目录按仓库布局解析**：`default_migrations_dir()` 取 `Path(__file__).parents[3]/migrations/<db>`。
   `07` §2.1 把 `migrations/` 放在仓库根，而 hatchling 只打 `src/coglink`，所以**发行包里
   迁移脚本的位置必须由 P6 的打包配置解决**。在解决之前，找不到目录时 `migrate()` 抛
   `ValueError`（带路径），不静默跳过——跳过迁移比起不来更危险。
8. **表集合用等值断言**（不是包含），索引集合用包含断言：`09` §3.2 允许自定索引，
   但不允许自行增删表。

## 六、P1-01 统一错误对象、错误映射、request_id

1. **分层**：`protocol/errors.py`（P0-02）仍是唯一契约面（码表、`retryable`、`ErrorObject`）。
   P1-01 只加落地层 `common/errors.py` 与 `common/request_id.py`，**没有**第二份码表或第二套模型。
2. **`CogLinkError` 不带 `source` / `request_id`**。这两个字段只有边界（HTTP 请求头、WS 帧）才知道，
   由 `to_object(source=..., request_id=...)` 补上。理由：抛错点上拿不到 `request_id`，
   若设为必填，实现者只能编一个假值——那正是「占位 token」。
3. **HTTP 状态码不是逐码发明的**：`03` §1.2 只给「十类 ↔ 十码」，
   因此先建 `CATEGORY: Mapping[ErrorCode, ErrorCategory]`（46 条全覆盖），再由 `HTTP_STATUS` 查表。
   归类依据是 `03` §五 每码的「含义」列。按 09 §九.2 记下语义不唯一的那些（HTTP 上多数不会出现）：
   - `E_CAPABILITY`→403（「对端能力不支持」归为不允许，而非参数错）、`E_SESSION_FOREIGN`→403；
   - `E_DEVICE_RESET` / `E_DEVICE_EVICTED` / `E_EDGE_TOKEN`→401（凭据已失效，不是「无权限」）；
   - `E_DEVICE_OFFLINE` / `E_BUSY` / `E_KB_SYNC_UNAVAILABLE` / `E_EDGE_NET`→503（依赖侧暂时不可用）；
   - `E_TASK_NOT_STARTED` / `E_KB_SYNC_TIMEOUT`→504（依赖超时）；
   - `E_TASK_UNKNOWN` / `E_TASK_FAILED` / `E_KB_HASH_MISMATCH` / `E_KB_INDEX_CORRUPT` /
     `E_EXTRACT_FAILED`→500（无更贴切类别，且这些码主要走 WS，HTTP 状态码仅作提示）。
   测试断言：每个用到的状态码都必须来自这十个，且 46 个码不能与状态码一一对应（防止「状态码 = 业务码」）。
4. **`from_http_body` 读侧宽容、写侧严格**：对端字段缺失、类型错、码不认识一律合成 `E_INTERNAL`
   并把原因放 `details.reason`（未知码另存 `details.original_code`，截断 64 字符），解析器本身不抛错。
   两条不宽容：`retryable` 一律取本地码表（不信任传输值）；`details` 非对象即丢弃
   （`ERR-003` 的过滤由 P1-02 的脱敏统一做，这里只挡类型）。
5. **`request_id` 格式**：`req-` + 26 位 Crockford Base32 ULID，与 `03` §1.2 示例的 `req-01J...` 一致。
   合法值**原样透传**（`05` §七.2「center 不得改写」）；缺失或格式非法按「未带」处理并生成新的
   （`05` §六），**不回显原值**，避免把调用方可控字符串带进错误对象与日志。这条文档没写校验规则，
   属 09 §九.2 的最简实现。
6. `common/ids.py` 里的 `new_request_id()` 保持唯一实现，`common/request_id.py` 复用它，不重复生成逻辑。

## 七、P1-03 凭据存储与 secret 哈希

1. **包顺序调整**：`P1-03` 提到 `P1-04` 之前做。原因：P1-04 的 WS 鉴权要用
   `verify_secret` 做恒定时间比对，若先做 P1-04 就得在 WS 层写一份临时哈希校验，
   P1-03 落地后再推翻——属重复实现。两包都只依赖 `P1-01` / `P0-02`，调换不影响 spec 的前置约束。
2. **`Secret` 打码是强制的**：`__repr__` / `__str__` / `__format__` 全部返回 `***`，
   取明文必须显式 `reveal()`——这样 `grep reveal(` 就能审计出所有使用点。
   `__eq__` 用 `hmac.compare_digest` 比较 UTF-8 字节（`compare_digest` 对非 ASCII `str` 会抛
   `TypeError`，不能直接比）。定义了 `__eq__` 后显式把 `__hash__` 置 `None`，禁止拿 Secret 当 dict 键。
3. **argon2id 参数写死**（`t=3, m=64MiB, p=4, hash_len=32, salt_len=16`）：参数会存进哈希串，
   老哈希照样能校验；写死是为了新哈希的强度不随依赖升级漂移。
4. **`verify_secret` 只返回 bool**，不抛异常：哈希串写坏、算法不认识都归 `False`。
   若这里抛异常，登录路径会变成 500，等于把「库里有脏数据」暴露成「服务不可用」。
5. **`keyring` 条目名映射文档未定义**：`11` §2.1 给的是一个整体 `coglink/client-token`，
   而 `keyring` 需要 `(service, user)`。按第一个 `/` 切分，无 `/` 时整串当 service、
   user 用固定值 `client-token`。属 09 §九.2 最简实现。
6. **钥匙串不可用时降级为进程内存储并 `warnings.warn`**（`11` §2.1「内存回退」）；
   `token_store=inline` 启动时同样告警（明文风险）。两者都是告警，不是错误——
   无桌面会话的机器不能因为没钥匙串就起不来。
7. `file` 模式固定读 `<config_dir>/client.token`（`11` §2.1），与 `client_token_ref` 无关；
   读取前检查权限必须是 `0600`（`stat` 走软链，检查的是目标文件），写入后用 `chmod` 再确权一次
   （umask 会削位）。
8. 旧字段（`client_secret_ref` / `node_token_ref` / `manage_token_ref` / `management_token`）
   的启动门禁归 P0-03 的 `_FORBIDDEN_KEYS`，本包未重复实现，验收命令把
   `tests/unit/test_config.py` 一并跑。
   *（R1 审核更正：P0-03 起初只为 `edge` 登记了禁用键，这四个只在 `extra=forbid` 下以
   「未知字段」报错；`client` 条目与 `11` §2.1 的定向提示见 §十三.5。）*

## 八、P1-04 WS 注册、心跳与错误帧

1. **「401」在 WS 上的落法**：`10` 的 TOK-001~003 判据写的是 401，但 WS 的凭据在首帧
   `register` 里，握手阶段没有可判的东西；`05` §3.2 自己的失败样例也是
   `{"type":"registered","ok":false,"error":{...}}`。因此拒绝口径定为
   `registered(ok=false, error.code=E_AUTH_UNAUTHORIZED)` + `close(1008)`，
   测试按这三点判定。没有为了凑 HTTP 401 去改协议（那才是改外部契约）。
2. **入口角色是硬约束**：`register.role` 必须等于端点角色（`/ws/v1/client` ↔ client，
   `/ws/v1/edge` ↔ edge），且 `principal` 查询用的是**端点角色**而不是消息里的 `role`。
   只做后者会被「自称 client、拿的却是 edge 凭据」绕过——`test_tok_001` 的第三个变体专治这一点。
3. **状态判定留给 P1-04c**：`reenroll_required_at` → `enabled`/`purge_reason` → `secret`
   的顺序（`05` §3.3 S22）不在本包实现，避免与那一包的 TOK-019/024a 判据互相覆盖。
   本包的 `authenticate()` 只做「版本 → 角色绑定 → 查表 → 恒定时间比对」，P1-04c 在这条链上插入状态检查。
4. **恒定时间与不枚举**：查不到身份时用 `_placeholder_hash()`（懒生成的一次性 argon2id 哈希）
   参与比对，而不是提前 return，避免靠响应时间区分「没这台设备」与「密码不对」；
   对外文案与 `hint` 两种情况完全一致（`test_unknown_entity_is_rejected_without_enumeration` 断言之）。
5. **帧级错误分类**（`_FrameError.close_code`）：坏 JSON / 非对象 → 回错误帧但**保留连接**
   （帧边界没丢，掐线只会让客户端更难排查）；超 1 MiB → `E_PAYLOAD_TOO_LARGE` + `1009`；
   二进制帧 → `E_INVALID_PARAMS` + `1003`；未注册就发别的类型 / 重复注册 → `1008`。
6. **`request_id` 必填**（`05` §一.4）：缺失时回 `E_INVALID_PARAMS`，**不替客户端编一个**
   再照常处理。错误对象自身仍需一个 `request_id`（`03` §1.2 必填），那是新生成的，不是回写。
7. **`heartbeat_interval_ms` 没有配置项**：`11` §2.2 的 center 配置里没有这个字段，
   `09` §3.3 又不许改默认超时，因此按 `05` §3.2 样例固定为常量 30000，**不新增配置键**。
   服务端主动发 ping 与超时判死不在本轮（无判据、无配置依据）。
8. **`last_seen_at` 在回执前落库**：注册成功时更新 `last_seen_at` / `capabilities_json` /
   `client_version`（`11` §3.2 列注释），走 `SingleWriter`；测试断言回执收到时库里已可见。
   **心跳也刷新这一列**（`11` §3.2 原文「每次 WS 注册与心跳刷新」）：`ping` 先落库再回 `pong`，
   否则一条挂过宽限期的长连接会停在注册时刻，被配额淘汰当成「最久未连」的那台误伤（§十三.4）。
9. **三库都在启动时建**：`CenterRuntime.start` 迁移 forward / admin / knowledge 三个库
   （`04` §8.6「空库首次启动执行 schema v1」）。knowledge 面本身属 P3，本轮只建库、
   不建写队列、不注册路由。*（本包当初只接 forward；R1 审核补齐第三库，见 §十三.8。）*
10. **`/openapi.json`、`/docs` 显式关闭**：FastAPI 默认会暴露它们，而 `specs` §3 把
    `/openapi.json` 划给 R4，故构造时 `openapi_url=None`。

## 九、P1-04b 设备登记 `POST /api/v1/edge/enroll`

`05` §3.1.1 的判定链在本包的落法，以及文档没写清、必须自己定口径的地方：

1. **`edge_enroll_token.token_hash` 用无盐 SHA-256，不是 argon2id。**
   `principal.secret_hash` 是先按 `(role, entity_id)` 定位行再校验，所以可以用带盐的 argon2id；
   enroll 相反——请求只带令牌明文，**必须先用哈希查到批次行**。带盐哈希每次结果都不同，
   在这条路径上根本定位不到行。令牌是 32 字节随机数（不是人选口令），无盐不构成暴力破解面。
   实现落在 `common.credentials.fingerprint_secret()`，与 `hash_secret()` 的分工写在函数文档里。
2. **凭据位置：body 里的 `edge_token`，不是 `Authorization: Bearer`。**
   `05` §六 的通用约定写「认证：`Authorization: Bearer <token>`」，而 §3.1.1 的 enroll 请求样例
   把 `edge_token` 放在 body。两者冲突，取**具体样例**（§3.1.1 是该端点自己的契约）。
   按 §九.2 记在这里，不自行扩展成「两种都收」。
3. **限流放在令牌校验之后**（顺序：令牌 → 限流 → 幂等/换码/新建）。
   `edge_enroll_event.enroll_id` 是 `NOT NULL REFERENCES edge_enroll_token`（`11` §3.2），
   没有批次行就写不了留痕；先校验令牌才能保证「被拒也记」。代价是无效令牌不会进限流计数，
   但无效令牌本来就换不出设备，风险面是「批量刷设备」，那条路径必然带着有效令牌。
4. **`TOK-010` 的「写审计」= `edge_enroll_event(result='rejected')`，不写 `admin_audit`。**
   原先计划两条都写，实施时改判：`05` §3.1「登记事件全量留痕…冲突与被拒也记」与
    `04` §7.5「`GET /api/v1/admin/edge/enroll-events`：登记留痕」指向的是 enroll 自己的
   审计表；`admin_audit` 的 `actor_type` 只有 `user/token/system`，记的是**管理操作**。
   enroll 的每次尝试都写一行 `edge_enroll_event`，`result` 取 `registered` /
   `already_registered` / `rejected`（限流、批次用尽）/ `conflict`（8 次撞码）。
5. **被拒事件的 `device_id` 是「本次生成的候选 id」，从未写入 `principal`。**
   该列 `NOT NULL`，而限流/用尽发生在插入之前；用空串或占位符会污染审计，故为本次请求
   生成一个合法 `dev-…` 值。这一点在表里无法与真实设备区分，排查时按 `result != 'registered'`
   过滤即可。
6. **`max_uses` 只约束「新建」，不约束幂等重试与换码。**
   幂等重试是「响应丢了」的唯一自愈路径，卡住它等于让设备永久失联；
   换码是同一台机器换身份，不新增设备，也不该烧额度（否则 `--force-new` 几次就把批次用光）。
   `used_count` 在写事务里**带条件自增**（`AND (max_uses IS NULL OR used_count < max_uses)`），
   条件不满足即整体回滚，避免并发下超额。
7. **`used_count` 的「只加 1」口径**：TOK-007 的判据是「重复 enroll 不新增记录、
   `used_count` 只加 1」——即首次 +1、重试 +0，总数仍为 1。
8. **配额淘汰（`max_devices` / `eviction` / `eviction_grace_hours`）不在本包**，属 P1-04c，
   配置项已在 P0-03 就位但本轮不读。默认 `max_devices: 0`（不限制），故当前行为与判据一致。
9. **换码分支提前落在本包。** 本包只管「`rotate_identity=true` 不得被幂等吃掉」这条底线
   （否则就是「空成功」，硬约束 #3 明令禁止）；旧记录 `enabled=0` / `superseded_by` /
   `install_id=NULL` 的完整生命周期断言仍归 P1-04c 的 TOK-020/021，届时先写测试再复验。
10. **`install_id` 只做长度校验，不强制 UUID 格式。** `05` §3.1.1 说客户端生成 UUIDv4，
    但 center 不该因为客户端换了合法生成方式就判死；长度上限 64 只防超长写入。
11. **`X-Request-ID` 回写**：响应头必带（`05` §六），错误体里的 `request_id` 与之相同。
12. **进程内限流窗口**：`04` §8.4 的默认部署是单进程，进程内滑动窗口够用；多进程或反代之后
    必须在网关层做同一件事（按 IP），否则每个进程各放行 100 次/分钟。
13. **测试里把 argon2id 换成加盐 SHA-256**（`tests/conftest.py::fast_secret_hash`），只用于
    TOK-010（100 次）与 TOK-016（50 并发）：argon2id 在本机约 95 ms、64 MiB 一次，
    50 并发会到 3 GB 峰值。这两条用例判的是限流与撞码重生，不是 KDF 强度；
    被它写进 `secret_hash` 的值不会被任何用例拿去 `verify_secret`。
14. **开发机 `TMPDIR` 必须挪出 `/tmp`**：本机 `/tmp` 是 10 MB 的 tmpfs，而全量套件的
    `tmp_path`（含 SQLite WAL）约 19 MB，会在跑到一半时以 `OSError` 批量失败（不在 104 个用例里，
    是环境问题，不是代码问题）。复现稳定通过的命令：
    `TMPDIR=$PWD/.pytest-tmp uv run pytest -q`（`.pytest-tmp/` 已进 `.gitignore`）。
    CI 上磁盘充足，不需要这条。

## 十、P1-04c 身份作废、配额淘汰与 Admin 身份端点

判据：TOK-019~026、DB-010。文档写到「怎么做」的地方照抄，没写清的地方在这里定口径：

1. **`reset` 的「断开现有 WS」用 close(1008, reason)。** `05` §3.1.2 第 2 步写的
   `conn_close(reason=identity_reset)` 是**会话层**消息（`ConnCloseMessage` 必须带 `conn_id`），
   而 R1 没有会话概念（会话/任务属 R2）。本轮落成
   `WS close(code=1008, reason="identity_reset")`；设备侧看到的仍是「连接被关闭 → 退避重连 →
   注册拿到 `E_DEVICE_RESET`」这条文档写明的链路。R2 有 `conn_id` 后再补帧。
   连接登记表在 `center/forward/registry.py`（`entity_id → WebSocket 集合`），
   注册成功即登记、连接结束即注销（含异常路径）。
2. **`restore` 的响应体是我定的。** `11` 给了 `reset`（§6.5）和 `purge`（§6.6）的样例，
   没给 `restore`。取最小实现：`{device_id, device_code, state, note}`，
   `state` 复用 §6.6 的推导值（恢复后必为 `active`）。不返回 `device_secret`——它与 `reset` 无关。
   `restore` 只撤回 `reset` / `purge`：`superseded_by` 非空的记录（换码后的旧身份）直接
   `E_CONFLICT` 拒绝，否则旧 `device_secret` 会复活、同一台机器在活跃集里出现两条（§十三.3）。
3. **`purge.dry_run` 默认 `true`。** 文档要求「先 `dry_run` 看清单再确认执行」，
   却没给缺省值；缺省落在安全一侧（漏传只会多看一次清单，不会误清一批设备）。
4. **`purge` 的 `next_cursor` 回传位置是我定的。** `11` §6.6 的响应给了 `next_cursor`，
   但没说它从哪进来。本轮作为**可选请求字段** `cursor` 接收（值就是上一页最后一台的
   `device_id`，行值比较 `(activity_at, entity_id) >`）；不存在的游标返回 `E_INVALID_PARAMS`，
   不静默给空页。
5. **审计的 `action` 编码是我定的。** `04` §7.5 只给了中文动作名，`admin_audit.action` 却要一个
   字符串。本轮取 `edge.device.reset` / `edge.device.restore` / `edge.device.purge`，
   `resource_type='edge_device'`，`resource_id=device_id`（`purge` 为 NULL，影响的是多条）。
   `detail_json` 只放 `device_code` / `reason` / `affected` / `matched` / `skipped_online` /
   `older_than_days` / `dry_run` / `purged`，**不放**任何凭据与请求体原文。
6. **失败也写审计**（`result='error'` + `error_code`）。文档只说「全部写审计」，
   没区分成功与失败；只记成功会让「谁在什么时候试图越权重置」查不到。
7. **幂等键：无盐 SHA-256 存 `key_hash`，TTL 24 小时。** 与 enroll 批次、admin token 同口径
   （必须能按值查找）。TTL 文档未给，取 24 小时覆盖客户端重试窗口。
   同一键配不同请求体返回 `E_IDEMPOTENCY_CONFLICT`，不按旧结果糊过去。
8. **`admin_token.token_hash` 仍是 SHA-256。** DB-006 说的「只有 `principal.secret_hash` 一处」
   指的是**设备/控制端口令哈希**；`admin_token` 与 `edge_enroll_token` 都是「按值查找」的高熵令牌，
   带盐就查不到了。这条与 §九.1 是同一理由。
9. **本轮的 admin 鉴权只做「读 `admin_token` 校验角色」。** 没有登录、没有会话、没有签发，
   测试用夹具直接落库造 token（`specs/R1-P0P1.md` §1 的冻结口径）。`operator`/`viewer`
   调三个写端点一律 403，不是 401——凭据有效但角色不够，这两件事不能混。
10. **purge 淘汰的原因固定 `manual`，配额淘汰固定 `quota`**（`11` §3.2 的 CHECK 只有这两个值）。
11. **`E_EDGE_QUOTA` 有两种触发**：① 配额已满且没有「宽限期外、不在线、非本次」的候选；
    ② 需要淘汰的条数超过 `purge_batch_limit`（配额被大幅下调时会出现）。
    两者 `details` 都是 `{max_devices, current, evictable}`——`evictable` 在 ② 里给的是候选总数。
12. **配额的「当前台数」只数 `enabled=1 AND purged_at IS NULL`**（`05` §3.1.2(2) 的伪代码原样），
    所以 `reset` 过（`enabled=0`）与 `purge` 过的记录都不占名额。
13. **换码时先作废旧记录再查配额**：顺序反了的话，满配额下换码会把自己算进「已用」，
    于是「换一个身份」变成「挤掉一台别人」。
14. **淘汰与登记在同一事务**：候选不足即整体回滚（TOK-023 要求「`enabled=1` 仍为 100、
    没有一条 `purge_reason='quota'`」）。断连放在**提交之后**——回滚时不能留下
    「人已经被踢下线、库里什么都没改」的中间态。
15. **已淘汰设备重新 enroll 的口径**（文档只写了「冷却期内直接拒绝」）：
    `purge_reason='quota'` 且过了 `eviction_cooldown_hours` → 允许走**换码**分支（新设备码、
    重新参与配额）；`purge_reason='manual'` 一律拒绝，只能管理员 `restore`。
    前者若也永久拒绝，`eviction_cooldown_hours` 这个配置键就成了死键；后者是管理员明确做的
    决定，不该被设备自己撤销。`rotate_identity=true` 也不能救回已清理的记录（终态优先）。
    *这条必须有代码兜住*：只放行 `_purged_state` 而不强制换码，就会落进幂等分支返回
    「200 + 旧码」的空成功（§十三.1）。
16. **`state` 是推导值，SQL 里就是四行条件**（`11` §6.6）：`purged_at` → `reenroll_required_at`
    → `enabled`。没有新增列，也没有第二个真相来源。
17. **`skipped_online` 用「在线且命中筛选」统计**，页面清单用「不在线且命中筛选」——
    同一个在线集合要能从两个方向过滤，只写一个方向会让统计数永远等于另一半。
18. **purge 响应不按 `exclude_none` 输出**：`11` §6.6 的样例里 `last_seen_at` 与 `next_cursor`
    都显式给 `null`，抹掉会让页面分不清「没有下一页」与「字段缺失」；只有 `purged`
    是 `dry_run=false` 才出现的键。
19. **`tests/conftest.py` 增加 `admin_db` / `admin_headers` / `quota_center` / `seed_devices` /
    `query_db` 五个夹具**，`center` 夹具改为依赖 `admin_db`（app 启动时会迁移 admin 库，
    令牌必须在那之前落库）。
20. **TOK-019 的判别点**：判据原文是「用**正确的**旧 `device_secret` 注册 100 次」。密码正确时，
    「状态在前」与「密码在前」都会返回 `E_DEVICE_RESET`——这 100 次并不足以证明顺序。
    用例因此补了一条**错误**密码的注册：它也必须拿到 `E_DEVICE_RESET`，这一条才是 S22 的判别点
    （变异自检里交换顺序时，红的正是这一条）。
21. **本包的变异自检**（4 项，全部先红后还原）：删掉状态判定 → TOK-019 红；交换状态判定与
    密码比对顺序 → TOK-019 红（错密码那条）；配额候选改按 `created_at` 排序 → TOK-022 红
    （淘汰了 30 天前还连过的那台，而不是从未连过的僵尸）；候选不足时不回滚 → TOK-023 红。
    备份这次放在仓库内 `.mut-backup/`（上一包放 `/tmp` 跨会话被清空导致变异残留），
    还原后逐文件 `diff` + 关键行 `grep` 复核，随即删除备份目录。

## 十一、P1-02 结构化日志与脱敏（SEC-001）

`08` §八 只给了一张约定表，明细口径在这里：

1. **日志字段固定四恒有、四按需**。`ts`/`level`/`component`/`message` 恒有；
   `request_id`/`task_id`/`device_id`/`code` **有才写，没有就整键省略**，不写 `null`——
   `task_id` 只在任务链路存在，塞 `null` 会让「按字段存在与否」的检索失效。
2. **`ts` 用项目统一的 RFC3339 + `Z`**（`common.time.to_rfc3339`），不另造格式。
3. **级别名只认 `debug/info/warning/error`**，其余直接 `ValueError`，不做别名。
4. **上下文用 `ContextVar`**（`bind_context`）。HTTP 侧在最外层中间件按 `X-Request-ID`
   绑一次，WS 侧在注册成功后按 `device_id`/`role` 绑一次。用全局变量会在并发下串线。
5. **脱敏只有一份实现**（`common/redact.py`）：日志 formatter、`ErrorObject.details`、
   未来的 `config show` 都调它。两层判定——按字段名（`token`/`secret`/`password`/
   `authorization`/`set-cookie`/`*_secret`/`*_token`…）+ 按文本形态（`Bearer xxx`、
   `token=xxx`、`scheme://user:pw@host`）。反向坑也堵了：`token_store`、`client_token_ref`
   是「凭据的位置」，掩掉它们排障就瞎了，故列在 `_SAFE_KEYS`。
6. **错误 `details` 的过滤放在 `ErrorObject` 的 before-validator**，不放调用点：
   MCP/WS/HTTP/页面四条出口都从这里建对象，只加一条等于没加。**过滤而非拒绝**——
   拒绝会把「某个字段忘脱敏」这种实现疏漏升级成 500，比掩码更糟（`10` ERR-003 允许两者）。
7. **`configure_logging` 幂等**：只替换自己装的 handler（打 `_coglink_owned` 标记），
   重复调用不叠加；`propagate=True` 保留，否则 `caplog`/journald 之外的宿主 handler 收不到。
8. **文件出口按 `{component}.log` 命名**，轮转 20 MiB × 5（`08` §八 原文）。`log_dir` 为空
   表示只走 stderr / journald。
9. **日志与配置加载的先后**：`configure_logging` 在 `CenterRuntime.start()` 里、迁移之前调，
   因此「迁移到哪一版」这条能落文件；但 `load_center_config` 发生在 `start()` 之前，
   那条「配置已加载」只会到 stderr。要让它也进文件，需要先读一次 `logging.*`——
   那等于读两遍配置，本轮不做。
10. **新增的日志点**：配置加载、迁移完成、enroll 成功/被拒、WS 注册成功/被拒、
    管理操作留痕（成功与失败同一出口 `AdminAudit.record`）。登记成功那条**不含**
    `device_secret`——它是设备此后的唯一凭据。
11. **日志样例是本轮交付物**（`07` P1-02「日志样例与测试」），放 `ops/examples/logs/`
    的 `center.jsonl` / `client.jsonl`；两条用例校验它仍可解析、字段合规、凭据位置只有掩码。
12. **`mypy` 报过的坑**：`logging.Logger.log(exc_info=False)` 会把 `False` 原样写进
    `LogRecord.exc_info`，formatter 再 `formatException(record.exc_info)` 就
    `TypeError: 'bool' object is not subscriptable`。不记录堆栈时必须传 `None`。
13. **SEC-001 的判定方式**：让真实端点跑一遍（enroll / WS 注册 / reset / 被拒注册），
    再把 `logging.dir` 下所有文件按字节扫一遍，逐枚凭据断言 0 命中；同时断言日志非空、
    含 `code`/`device_id`/`request_id`，避免「日志是空的所以没泄漏」这种假绿。
14. **本包的变异自检**（5 项，全部先红后还原）：formatter 不脱敏 → 字段掩码用例红；
    删掉 `details` 过滤 → ERR-003 用例红；formatter 不读上下文 → 上下文用例红；
    中间件不绑 `request_id` → SEC-001 红；轮转阈值改 10 MiB → 轮转用例红。

## 十二、P1-05 配置分层（默认值 < 文件 < env）

1. **三层就是三层**：`ConfigSource.DEFAULT/FILE/ENV`，`LAYER_ORDER` 是**行为常量**而不是注释
   ——`_stronger()` 用它裁决「两层都给同一字段赋值时谁生效」，改层序会同时改值与来源记录。
2. **`LoadedConfig` 带 `origins`**：`load_*_layers()` 返回 `config + path + origins`，
   `origins.origin("edge.max_devices")` 直接答「这个值是谁给的」。这是给 `config show --origins`
   （P4）预留的，本轮只做数据面。
3. **`origin()` 校验路径存在**：未知路径抛 `KeyError`，不静默返回 `default`。
   实现靠 `field_paths(model)` 递归枚举模型叶子字段（`lru_cache`）。
4. **环境变量不做手工类型转换**：一律交给 pydantic 的 lax 模式按注解转 `int`/`bool`/`Literal`，
   转不过去就是启动失败。手写 `bool("false")` 那套只会让「false 变 True」重新出场。
5. **`extra=forbid` 不变**：分层不放宽校验，`COGLINK__EDGE__NOSUCH=1` 仍然启动失败（CFG-003 同理）。
6. **`load_*_config` 变成 `load_*_layers().config` 的薄壳**：两条入口不可能给出不同结果
   （有用例直接比对），P0-03 的既有用例全部原样通过。
7. **来源与值的一致性有用例兜底**：`test_origins_agree_with_the_effective_value` 断言
   「标成 env 的字段，值必须真的是 env 给的那个」。防的是「来源记录与合并逻辑各写一遍」——
   两边分叉比没有来源更糟。
8. **`MASK` 常量改由 `common/redact.py` 提供**（config 里 `MASK = _REDACT_MASK` 保持导出名），
   避免「配置掩码」与「日志掩码」两套字符串。
9. **本包的变异自检**（4 项，全部先红后还原）：`setdefault` 代替覆盖 → env 覆盖用例 +
   来源一致性用例红；`field_paths` 不递归 → 13 条红；`origin()` 不校验路径 → 未知路径用例红；
   反转 `LAYER_ORDER` → 层序/覆盖/来源一致性 3 条红。

## 十三、R1 代码审核问题单（`specs/.review-impl-R1-1.md`）整改

9 条全改（4 必须修 + 5 建议修）。共性是同一类错误：**把「状态看起来对」当成「设备能用」**。
每条都先补能红的用例，再改实现，最后做变异自检（9 项，全部被抓，见文末）。

1. **R1-01 配额淘汰后冷却期外重登**（`enroll.py`）。缺陷：`_purged_state` 放行后仍按
   `rotate_identity`/`reenroll_required_at` 决定分支，于是不带 `rotate_identity` 的重登落进
   `_refresh` → 200 `already_registered` + 旧码，库里仍 `enabled=0`、`purged_at` 非空
   （`09` §3.3 明令禁止的「空成功」）。
   修法：分流收敛到 `_continue` + `_needs_rotate`，判据加两条——`purged_at` 非空、`enabled=0`
   一律换码。`_find_by_install` 多取一列 `enabled`。
2. **R1-02 `install_id` 唯一冲突吞掉换码**。缺陷：并发兜底无条件 `_refresh`，
   `--force-new` 在并发窗口里拿回旧码、`superseded_by` 仍为 NULL。
   修法：兜底改调 `_continue`，与预查命中走完全相同的分流——「按重试处理」（`05` §3.1.1）
   指的是不报错，不是当幂等处理。
3. **R1-03 `restore` 复活已取代身份**。缺陷：`restore` 无条件 `enabled=1`，换码后的旧记录
   `install_id=NULL`、`superseded_by` 非空，被恢复后旧 `device_secret` 又能连 WS，
   违反 `05` §3.1.2(1) 第 6 步「永久 `enabled=0`」。
   修法：`superseded_by` 非空 → `E_CONFLICT`（`03` §五 没有更贴切的码，`E_DEVICE_NOT_FOUND`
   语义是「没有这台」且 `retryable=true`，不合适；不新增码）。失败照样写 `result=error` 审计。
4. **R1-04 `ping` 不刷新 `last_seen_at`**。缺陷：长连接挂过宽限期后该列停在注册时刻，
   下一次配额淘汰会把它当「最久未连」误踢（S23）。
   修法：`WsSession` 持有 `Principal`，`ping` 先 `Authenticator.touch()` 落库再回 `pong`
   （收到 pong 即意味着这一跳已记账）。
5. **R1-05 旧凭据字段没有定向提示**。缺陷：只靠 `extra=forbid` 报「未知字段」，与 `11` §2.1
   要求的「已合并为单一 `client_token`，请重新执行 `coglink-client init --token-file`」不符；
   §七.8 的表述与代码不一致，已一并更正。
   修法：`_FORBIDDEN_KEYS` 增 `client` 条目（四个旧字段），沿用同一张表、同一段扫描逻辑
   （顶层与任意嵌套都拦）；补 8 条参数化用例（顶层 4 + `credentials:` 段内 4）。
6. **R1-06 路由参数名漂移**。`/api/v1/kb/submissions/{submission_id}` 改回 `04` §五原文
   `{id}`，契约测试同步——原来测试跟着实现改名，反而成了漂移的挡箭牌。
7. **R1-07 配额淘汰的在线快照在事务外**。缺陷：`_online()` 在写事务前取一次，
   快照之后建立的连接会被当「不在线」淘汰，违反 S23「当前在线的一律不参与」。
   修法：快照移进 `_enforce_quota`（即写事务内）取；`ConnectionRegistry` 加 `threading.Lock`
   （临界区只有几次 dict 操作、不含 `await`），使写线程调用安全。
8. **R1-08 启动不建 knowledge 库**。缺陷：`CenterRuntime.start` 只迁移 forward/admin，
   `04` §8.6「空库首次启动执行 schema v1」对第三库不成立；`test_db_001` 逐库直调迁移器，
   产品启动少接一个库它照样绿。
   修法：启动建三库（knowledge 只建库、不建写队列，P3 接入）；补**启动级**用例，
   走真实 lifespan 断言三个文件都在、`schema_version=1`、表集合一致。
9. **R1-09 并发兜底未被覆盖**。补两条：带 `rotate_identity` 时兜底必须换码；不带时兜底仍是
   幂等（反向守护，防止「一律换码」修过头）。复现方式是把**下一次**预查打成未命中——
   第一版夹具把「第一次」预查打成未命中，结果跳过的是前置请求，兜底分支根本没跑到，
   变异自检当场发现该用例抓不住 R1-02，已改为按需武装。

**变异自检（9 项 / 9 抓）**：`purged_at` 不参与换码判定 → R1-01 用例红；兜底无条件 `_refresh`
→ R1-02 红；兜底一律 `_rotate` → R1-09 反向用例红；`restore` 不查 `superseded_by` → R1-03 红；
`ping` 不 `touch` → R1-04 红；`client` 禁用键置空 → R1-05 红（4 条）；路由改回 `{submission_id}`
→ R1-06 红；事务内不看在线的 → R1-07 红；`start()` 不迁移 knowledge → R1-08 红。
备份仍放仓库内 `.mut-backup/`，逐文件 sha256 复核还原后删除。

## 十四、R1 第二轮代码审核问题单（`specs/.review-impl-R1-2.md`）整改

2 条全改（1 必须修 + 1 建议修）。这一轮的问题不再出在「状态算得对不对」，而出在
**「谁被允许自己决定重新入网」**和**「判定的时刻与生效的时刻是不是同一个」**。

1. **R2-01 管理员禁用的设备能自己绕过禁用重新入网**（`enroll.py`）。缺陷：`_needs_rotate`
   把裸 `enabled=0` 当成「该换码」，于是 `state=disabled`（`enabled=0`、`purged_at IS NULL`、
   `reenroll_required_at IS NULL`）的记录在 enroll 时走 `_rotate` 拿到新的 `enabled=1` 身份，
   旧记录被 `superseded_by` 指向新 id——设备可以自己绕过管理员的禁用重新入网，
   违反 `04` §7.5「禁用 → `E_DEVICE_EVICTED`、客户端停在 blocked、**不得自动 enroll**」。
   根因：三种语义被混成了一个布尔判据。`enabled=0` 既可能是「被 center 作废、该换码」
   （`reenroll_required_at` 非空），也可能是「被管理员禁用、不得自动入网」，
   只有 `reenroll_required_at` 能区分（`11` §6.6 的 state 推导顺序）。
   修法：`_purged_state` 改名 `_blocked_state` 并按 `11` §6.6 的顺序分三层判定——
   `purged_at` 非空（`manual` 永久拒绝，`quota` 过冷却期后放行带新身份回来）→
   `reenroll_required_at` 非空（**不是**阻断态，走强制换码）→ 两者都空而 `enabled=0`
   （管理员禁用，返回 `E_DEVICE_EVICTED`）。同时从 `_needs_rotate` 移除裸 `enabled=0`，
   只留三条明确判据（`rotate_identity` / `reenroll_required_at` / `purged_at`）。
   补两条用例：禁用设备带不带 `rotate_identity` 都拿不到新身份（且原记录
   `enabled`/`superseded_by`/`install_id` 不变、同一 `install_id` 持有人数仍为 1）；
   `restore` 之后可以正常登记、拿到同一 `device_id`。
2. **R2-02 上一轮的在线快照用例抓不住原始缺陷**（测试 + 实现）。
   上一轮补的 `test_online_device_is_never_evicted` 在 enroll **之前**就把 victim 挂上 WS，
   于是「快照在事务外取一次」和「快照在事务内取」两种实现**都能**看见它在线——
   那条用例只抓得住「把在线检查整个删掉」，抓不住「把快照移回事务外」，
   而后者才是 R1-07 的原始缺陷。
   修法分两半。
   **守护侧**补三条用例：
   - `test_online_snapshot_is_taken_inside_the_write_transaction`：用**写锁探针**分辨
     「快照在事务内」与「事务外」。`BEGIN IMMEDIATE` 会持有库级写锁，别的连接此时
     `BEGIN IMMEDIATE`（`timeout=0`）立刻抛 `database is locked`；在 `registry.online()`
     被调用的那一刻用另一条连接探一次写锁，就知道 center 此刻是否处在写事务里。
   - `test_device_connected_after_the_snapshot_is_not_evicted`：把连接**插进快照与
     UPDATE 之间的窗口**（打桩 `registry.online`，第一次返回 `{early}`、第二次起返回
     `{early, late}`），断言这期间连上来的设备不被淘汰。
     池子里特意留了第三台 `spare` 当**判别器**：只写「late 不许被淘汰」一条断言是不够的，
     「按快照淘汰」「把 late 从已选中行里剔掉」两种错修法都能满足它；加上「spare 应当
     被淘汰」才把「用新集合重选候选」这一条钉死。
   - `test_quota_rolls_back_when_the_only_candidate_came_online`：唯一够老的候选恰好在
     窗口里连上 → 只能整笔回滚报 `E_EDGE_QUOTA`，在线的设备一台都不许动。
   **实现侧**：`_enforce_quota` 在淘汰 `UPDATE` 之前**再取一次在线集合**，
   集合变了就**用新集合重选候选**（而不是把新在线的设备从已选中的行里剔掉——
   剔掉会让「本来能淘汰一台」变成「一台都淘汰不了」）；重选后仍不足则整笔回滚。
   这条实现改动是必要的，因为 `registry.add()` 在**事件循环线程**执行、**不经过写队列**，
   快照即使取在写事务内，它与淘汰 `UPDATE` 之间仍可能有新连接建立。

**变异自检（7 项 / 7 抓）**：
- 把裸 `enabled=0` 放回 `_needs_rotate` → 用例**仍绿**（`disabled` 记录在 `_continue` 里
  先被 `_blocked_state` 拦下，`_needs_rotate` 轮不到）。这说明 `_blocked_state` 才是
  第一道闸，单独恢复 `_needs_rotate` 的裸判据不构成缺陷复现——真正的原始缺陷要
  **两处同时**回退；
- 删掉 `_blocked_state` 的 `disabled` 分支 → R2-01 用例红（设备拿到 201 + 新身份，
  绕过禁用）；
- 把在线快照移到事务外（`online_snapshot` 在事务外取、带进写事务）→ 写锁探针用例红，
  `observed == [False, True]`；
- 删掉淘汰前的在线复核（只取一次快照）→ 「在线设备被误淘汰」语义断言红；
- 把「用新集合重选」改成「把新在线的设备从已选中行里剔掉」→ 变成 `E_EDGE_QUOTA`
  一台都淘汰不了，用例红；
- 复核后候选不足时**回退用旧快照继续淘汰** → 回滚用例红（201 而非 409）。
备份仍放仓库内 `.mut-backup/`，逐文件 `diff` + `grep MUTANT` 复核还原后删除。

**新增的可复用手法**：
- **SQLite 写锁探针**（`tests/integration/test_identity_lifecycle.py` 的 `_write_lock_held`）：
  用第二条连接 `BEGIN IMMEDIATE` + `timeout=0` 探测 center 此刻是否持有写锁，
  用来断言「某个读取确实发生在写事务内」。这是本机 `fs.copyFileSync` 报 EPERM 之外的
  又一个「沙箱里也能验证事务边界」的手段，值得在后续轮次复用。
- **类级 monkeypatch `ConnectionRegistry.online`** 作为注入点：`quota_center` 夹具不暴露
  registry 实例，但 `ConnectionRegistry` 由 `CenterRuntime` 持有、`create_app` 装配，
  打桩类方法即可在「快照与 UPDATE 之间」注入一个假连接。
- **语义断言优先于结构断言**：像「至少取两次在线集合」这种结构性断言放在最后，
  否则实现一旦退化，先红的是「调用次数不对」这种实现细节，而不是「在线设备被踢了」
  这个真实后果。R2-02 的用例按「`late` 不被淘汰 → `early` 不被淘汰 → `spare` 被淘汰
  → 调用次数」排序。

## 十五、R2-P2 / P2-01：转发面接线与 R1 契约的衔接

- **`peers` 的时机**：`05` §二 只给方向（center → local-client）与字段（`devices`），
  没有「请求快照」的帧，因此只能由 center 在 `role=client` 注册成功后主动下发全量
  `peers`；edge 上线 / 下线时向所有在线 client 下发 `peers_update`。`fetched_at` 按
  §5 第 3 条由 local-client 用本地收到时刻计时，**不进协议帧**；`os` / `arch` /
  `agent_version` 按 §5 第 2 条从 `principal.capabilities_json` 投影，不改表结构。
- **与 R1 契约用例的冲突及处理**：R1 的 `tests/contract/test_ws_register.py::_register`
  在注册后直接读 `pong` / `error`，R2 多出的这一帧会让 12 个用例读错帧。处理方式是只改
  那个辅助函数：对**成功的 client 注册**再读一帧并断言 `type == "peers"`、
  `devices` 是数组。这是新增断言，原有断言一条没动、没注释、没放宽。其余 R1 用例
  （edge 注册、注册失败、注册后不再读帧）不受影响。全量从 548 变为 558 passed。
- **帧分派位置**：`WsSession._serve` 只保留 `register` / `ping` 的 R1 逻辑，其余入站帧
  统一交给 `ForwardHub.dispatch`。P2-01 未接入的 `task` / `progress` / `result` /
  `control` 仍回 `E_INVALID_PARAMS`（`details.type` 保留），**不提前改成
  `E_UNAVAILABLE`**——R1 的 `test_known_but_unimplemented_or_unknown_type_gets_error_frame`
  就是按这个码写的，P2-02 补分支时只需改 hub、不动 `ws.py`。
- **`conn_id` 归属是进程内表**：`ConnectionRegistry` 扩出 `Session` / `PendingConnect`
  两张内存表（`conn_id → owner/device_id/两端 socket`），**不落库、不加迁移**；
  center 重启后在飞任务由 P2-03 的 watchdog 统一转 unknown。`add()` 新增可选 `role`
  参数，R1 的 `online()` / `disconnect()` / 旧调用语义不变。
- **`connect_response` 不加字段**：`ConnectRequestMessage.password` 是 `SecretStr`，
  `model_dump()` 会掩码，转发给 edge 时手工取 `get_secret_value()` 构造字典，密码明文
  只在这一跳出现、不落库、不写日志。成功回包用 `exclude_none=True`，`error=None` 不出现，
  因此 wire 上恰好 `{type, request_id, conn_id, ok}` 四个键（§3 禁止加 `env`）。
- **TASK-011 本轮判定的三个分句**：会话过期 → `E_SESSION_EXPIRED`、对端断开 →
  `E_SESSION_PEER_GONE`、被占用 → `E_SESSION_FOREIGN`（§5 第 9 条）。「服务重启」
  对应 `E_SESSION_SERVER_GONE` 本轮不判（无 `conn_close` 帧，§5 第 12 条）。
  `SESSION_IDLE_TIMEOUT = 30min` 取 `05` §4.1。
- **本包没有新增**：WS 消息类型、错误码、配置键、HTTP 路由、迁移、依赖。
  `E_TTL_EXCEED` 上限（1800000）与判死复核窗口（10s）分别在 P2-02 / P2-03 落成常量时
  再写入本文件，本包不预写。

## 十六、R2-P2 / P2-02：任务状态机与持久化

- **落点**：新增 `src/coglink/center/forward/tasks.py`（`TaskManager`）；`hub.py` 只加
  「角色 + 类型」四个分派分支；`app.py` 构造 `TaskManager` 注入 `ForwardHub`；`ws.py` 不动。
  `task` / `task_event` / `task_output` 是 R1 已建的表，**本包不新增迁移、不加列、不加索引**。
  所有写都经 `SingleWriter.transaction`（单个 `BEGIN IMMEDIATE`），这是 TASK-014「100 并发无
  `database is locked`」的实现面；实现里没有第二条直写连接。
- **`E_TTL_EXCEED` 上限落成常量**：`MAX_DEADLINE_MS = 1800000`（§5 第 4 条 / §2 注 6），
  取 `tasks.deadline_ms` 默认值，即「默认即上限」。`deadline_ms > 1800000` 在落库之前直接
  回 `E_TTL_EXCEED`（`retryable=false`）、不下发、不落任务行；**不新增配置键**。判死复核
  窗口（10s）仍留给 P2-03。
- **状态机严格按 `11` §4.1**：`task` 下发成功落 `dispatched`（+ `task_event(dispatched)`）；
  `progress` 把 `dispatched → running`（可选经过）并刷新 `started_at` / `last_progress_at`；
  `result` 按 `outcome` 一次写定终态。八个 status 之外没有迁移；`running` 不要求必经。
  `result.outcome → (status, outcome)`：`succeeded→(succeeded,succeeded)`、
  `failed→(failed,failed)`、`cancelled→(cancelled,cancelled)`、
  `unknown→(timeout_unknown,unknown)`、`busy→(failed,busy)`、
  `not_executed→(failed,not_executed)`。
- **终态只写一次 / 迟到结果**：`finalize_result` 在事务内先读 `status`，命中五个终态之一
  （`succeeded/failed/timeout_not_started/timeout_unknown/cancelled`）就只记
  `task_event(late_result)`、**不回写任务行**，但结果帧仍转发给 client（TASK-016a）。
  因此「canceled 后迟到结果」与「第二次 result」都不会覆盖 `status` / `outcome` / `finished_at`。
- **`E_TASK_UNKNOWN` 永不自动重试**：`unknown` → `status=timeout_unknown`，`error_code` 落
  `E_TASK_UNKNOWN`；`RETRYABLE` 码表为 False，契约测试与集成测试双向钉死（P6 自查 a）。
- **下发前失败与「status / error_code 可不一致」**（§5 第 10 条）分三种，码不混用：
  会话不存在或不属于本控制端 → `E_TASK_NOT_STARTED`；会话仍在但已被标 `lost`
  （对端断开后 `registry.mark_lost` 的结果）→ `E_SESSION_EXPIRED`；会话 ready 但
  edge 连接已不在 → `E_DEVICE_OFFLINE`。三者都 `retryable=true`、**都不是**
  `E_TASK_UNKNOWN`，并且都落一行 `status=timeout_not_started, outcome=not_executed,
  error_code=<真实原因>` 的监察行（TASK-001，`05` §五「任务不被静默删除」）。`status` 是
  结局、`error_code` 是原因，不强行归一。会话完全不存在时 `device_id` 无法解析，落空串
  并把 `conn_id` / `client_id` 保留在行里。
- **错误帧回到发帧的那一端**：`progress` / `result` 在库里找不到 `task_id` 时回
  `E_NOT_FOUND` 给**发帧的 edge**；若 `task_id` 存在但会话已不在，帧转发给源连接而不是
  静默丢弃（`05` §一.5 不静默忽略）。这两种情形都有用例钉住。
- **断线分界**：下发前失败走上面这条可重试路径；`task` 已转发给 edge 之后，本包不做判死，
  由 P2-03 watchdog 统一转 `E_TASK_UNKNOWN`（`05` §五）。两条路径在本包由「是否已
  `create_dispatched`」分开，不混用错误码。
- **持久化时序（P6 自查 d）**：center 侧 `on_task` 先 `create_dispatched`（写 `task` 行 +
  `dispatched` 事件）**再**转发给 edge，避免「结果早于任务行」。local-client 的
  `local_task` 发送前持久化属 P2-04，本包不碰。
- **取消（§5 第 5 条）**：`control(cancel)` 只 `UPDATE task SET cancel_requested_at`，并加
  `task_event(cancel_requested)`，**不改 status**；控制帧转发给 edge，终态由 edge 结果或
  watchdog 决定。本轮取消只由 watchdog 与测试夹具触发，MCP/Agent 侧无入口、不加
  `notifications/cancelled`。进程树终止属 P5-02，本包没有子进程可杀，不实现、不伪造测试。
- **本轮只有 `tcp_probe`**：`SUPPORTED_ACTIONS = {"tcp_probe"}`；非法 action 回
  `E_INVALID_PARAMS(details.field="action")`，缺 `host` / 非法 `port` / 非法 `timeout_ms`
  回 `E_INVALID_PARAMS(details.field="params.*")`，全部在落库之前明确失败、不落库为成功
  （TASK-017）。参数校验口径取 `11` §8.4。
- **输出与哈希**：`params_redacted_json` 走 `common/redact.sanitize`（与错误 `details` 同一
  口径），`params_md5` / `task_output.md5` 取规范 JSON 字节的 MD5（`11` §一：只用于完整性/
  去重，非签名）。`task_output` 只存首尾与 MD5/字节数，`OUTPUT_HEAD_BYTES` /
  `OUTPUT_TAIL_BYTES = 32768` 与 `11` §2.2 默认值一致，写成常量、**不新增配置键**。
- **与 R1 契约用例的衔接**：`tests/contract/test_ws_register.py` 的
  `test_known_but_unimplemented_or_unknown_type_gets_error_frame[task]` 现在会进入 `on_task`；
  Payload 缺必填字段，在 `TaskMessage.model_validate` 阶段就失败。为让那条 R1 断言
  `details.type == "task"` 继续成立，任务类帧的 `E_INVALID_PARAMS` 在 `details` 里同时带
  `type` 与 `field`——**没有注释、没有放宽任何一条 R1 断言**，只是新路径也提供同一个字段。
- **本包没有新增**：WS 消息类型、错误码、配置键、HTTP 路由、迁移、依赖。
  `peers` / `connect_*` 路径与 R1 契约测试全部保持原样。
- **覆盖率**：`center/forward/tasks.py` 94%（新增代码行门槛 85%），全量 `TOTAL` 见门禁输出。
  未覆盖的少数行是 `ValidationError.errors()` 为空的兜底分支与 `_send` 的断连异常分支——
  前者 pydantic 不会返回空列表、后者需要真实 socket 断开，都不为凑覆盖率去伪造。
- **已知限制（登记，不抢跑）**：① 进程组终止 / 子进程清理属 P5-02，本轮无 `exec` 类动作；
  ② 断线补传 `outbox` 属 P5-03，edge 断开后在飞任务只能等 P2-03 watchdog；③ `progress`
  只刷新 `last_progress_at`，不改 `expires_at`——「延长活跃截止」由 P2-03 watchdog 依据
  `last_progress_at` 判定，本包不提前引入判死逻辑；④ 真实 MCP 工具面与 `local_task` 分别
  在 P2-07 / P2-04；⑤ 会话完全不存在时 `task.device_id` 为空串（无法解析）。


## 十七、R2-P2 / P2-03：判死 watchdog 与重启恢复

- **不新增表、不新增列、不新增迁移**（关键，写在这里防回归）。`11` §3.2 的 `task` 表
  没有 `stale_ttl_ms` 列，也没有独立监察表——在飞状态本身就是监察行。第一版实现曾引入
  `JOIN task_meta` 取 `stale_ttl_ms`，属于偷偷加 schema，已整体重写。
- **判死阈值与扫描间隔是两个东西**，分开写：
  - `WATCHDOG_INTERVAL_SECONDS = 5`（`04` §2.1「每 5 秒」）只是**扫的节奏**，来自配置
    `center.tasks.watchdog_interval_seconds`（默认 5），循环读配置，不硬编码；
  - `REVIEW_WINDOW = timedelta(seconds=10)`（§5 第 7 条裁定）是**判死阈值**，是常量。
    旧系统的 `ttl / 6 × 2` 明确不复刻。
- **「最后一次活跃时刻」三列择一**：`last_progress_at` → `dispatched_at` → `created_at`。
  这就是「长任务有心跳不被误杀」的实现面（TASK-007）：判据是「距最后一次活跃多久」，
  不是「任务跑了多久」。`expires_at` 只表达 `created_at + deadline_ms` 的绝对上限，
  **不是判死判据**，本轮也未参与召回过滤。
- **S6 召回与复核分离**：`recall()` 只查「哪些还在飞」（`status IN (...)`），不在 SQL 里
  做时间过滤——三列择一是 `COALESCE`，放进 SQL 既走不了索引也表达不了「各自阈值」。
  判据留给 `review()`。**没有**为通过测试在 SQL 里加 `expires_at < now` 之类的粗筛。
- **S5 条件更新**：`UPDATE ... WHERE task_id = ? AND status IN (在飞三态)`，`rowcount == 0`
  就直接走开，不重复下发取消、不重复写审计（TASK-006 用同刻两次 `condemn()` 证明）。
- **四步顺序**（`01` §五/§13、`06` S4）：条件更新 → `control(cancel)` 下发 → 写审计 →
  收尾。`_audit()` 返回 `False` 时任务**不进** `sweep()` 的返回值，等于「本轮没算收尾」，
  行保留、下一轮重来（TASK-005）。
- **「删监察行」本轮的落法**：`task` 行本身是审计资产（`tasks.task_metadata_retention_days`
  默认 30 天），所以第 4 步**不物理删行**，而是把「审计已落」这件事记成
  `task_event(watchdog_audit)`；下一轮 `recall()` 天然查不到终态行，等于监察行已摘除。
  与 `04` §2.1 的字面「删监察行」语义对齐、实现上不删审计资产。`has_audit()` 提供幂等判据。
- **判死只由 watchdog 与测试夹具触发**（§5 第 2 条）：watchdog 不暴露任何 HTTP/MCP 入口；
  `sweep(now=...)` 的时间由调用方传入，测试因此断言的是「哪个时刻判死」而不是「等了多久」。
- **重启恢复走另一条事件名**：`recover_after_restart()` 写 `restart_unknown`，**不写**
  `verdict` / `watchdog_audit`、**不下发**取消。这样事后看审计能分清「被重启收敛」与
  「被 watchdog 判死」。收敛只认 `timeout_unknown + E_TASK_UNKNOWN`，**不标 failed、
  不自动重试**（`E_TASK_UNKNOWN` 的 `retryable` 恒为 `false`）。
- **接线位置（本轮裁定）**：接在 `center/app.py` 的 lifespan 里，顺序固定为
  `runtime.start()` → `recover_after_restart()` → `watchdog.start()` → `yield` →
  `watchdog.stop()` → `runtime.close()`。恢复必须早于扫描循环：否则第一轮 sweep 会把
  上一进程留下的行按「刚静默」重新计时。`run()` 不包含恢复逻辑，就为了不让两条路径混在一起。
- **循环的失败语义**：单个 `asyncio.Task`，`start()` 幂等（重复调用只有一个循环）；
  单轮 `sweep()` 抛任何异常只记日志、下一轮继续（否则一次库抖动会让整个进程再也不判死，
  所有在飞任务永久滞留、`unknown` 永远不会出现）；`stop()` 取消并 `contextlib.suppress`
  掉 `CancelledError`。一个任务一个 `transaction()`，不在写队列里 `await` 别的任务。
- **本包没有新增**：WS 消息类型、错误码、配置键（`watchdog_interval_seconds` 早已存在）、
  HTTP 路由、迁移、依赖。取消不下发给 Agent 侧，也不加 `notifications/cancelled`。
- **已知限制（登记，不抢跑）**：① 判死后「设备侧进程是否真的停了」只能靠 `control(cancel)`
  请求，进程树终止属 P5-02；② 会话已不在时判死照常进行、只是无处下发取消；
  ③ 召回一次取全部在飞任务，未加分页/批量上限——在飞任务量级由 `tasks` 与 watchdog
  间隔共同约束，R2 不做；④ 进程崩溃前的 `running` 任务在重启后无法区分「已执行完成但
  回包丢失」与「未执行」，统一按 unknown 处理正是规格要求，不做推测性降级。

## 十八、R2-P2 / P2-04：local-client 连接、任务等待者与发送前持久化

- **`local_task` 落在 `state/tasks.db`，独立于 center 的三个库。** 迁移目录是
  `migrations/client_tasks/`，**没有**并入 `ALL_DATABASES`（那是 center 三库的字面量，
  加进去会让 `--only=knowledge` 之类的开关语义变形）。§5 第 6 条：只建这一张表，
  `11` §3.4 的其余表（`kb_meta` / `kb_mirror` / `kb_doc` / `kb_fts` / `kb_sync_state`）
  仍归 R3，属 `index.db` 那一面。
- **发送前持久化的顺序是硬要求**：`waiter.prepare()`（= `local_task.create` + 建在途槽）
  必须在 `send_task()` **之前**。TASK-004 的机制就一句话：槽先建好，结果无论多早到都能
  被记住；等待者进场先看槽、再挂起。**没有**用「先登记再发帧」以外的任何技巧，
  也没有靠 sleep / 事件排序去赌时序。
- **`SecretStr` 在线上必须发真值。** `model_dump(mode="json")` 会把 `SecretStr` 打成
  `"**********"`（那是给日志的掩码），直接发出去等于发了个错口令。`ClientWs._send()`
  统一把 `SecretStr` 字段按 `get_secret_value()` 写回；覆盖的两个字段是
  `register.secret` 与 `connect_request.password`，都只在本机内存出现、不进日志不落盘。
  这条踩过一次真实的「凭据无效」，测试里留了专门的断言（`test_register_sends_real_secret_not_mask`）。
- **socket 同步/异步都支持**：生产是 `websockets`（协程），测试是 Starlette 的
  `WebSocketTestSession`（同步方法）。`_send` 看返回值是不是 awaitable，`_recv` 看
  `iscoroutinefunction`；**同步分支不走 `asyncio.to_thread`**——测试的「等帧 3 秒超时」
  保护靠主线程的 `signal.setitimer`，搬到子线程会变成
  `ValueError: signal only works in main thread`。
- **TASK-001 的分界两边都要有实现**：
  - 客户端侧：`send_task()` 发现连接已关闭 → `E_TASK_NOT_STARTED`（`retryable=true`），
    **不发帧、不建 `local_task` 行**。行代表「可能已下发」，凭空留一行会污染崩溃恢复。
  - 服务端侧：会话不存在 / 已 `lost` / edge 不在线 → 三码分开，都是可重试（P2-02 已落）。
  - `test_dispatch_failures.py` 同时钉了这两侧，并用一条对照用例证明「帧已发出去再断开」
    必须是 `E_TASK_UNKNOWN` + `retryable=false`——同样的「断开」，位置不同结论相反。
- **断开收敛不 pop 在途槽**：`abandon_all()` 把 future 置成 `unknown` 结果但保留槽，
  等等待者取走时由 `wait()` 的 `finally` 清理。曾写成「先 pop 再置结果」，结果等待者
  进场时 `KeyError`——这正好说明「结果早到」是合法顺序，不能假设等待者一定已在等。
- **`request_id` 全链路复用**（ERR-002）：`abandon_all()` 与本地超时错误都用**该任务
  登记时那一个** `request_id`，不新造；只有「连入口都没走到」的传输层错误才新造。
- **崩溃后的口径**（`11` §3.4 末段）：`pending_after_crash()` 只捞出非终态行，
  **不改状态、不重试**，怎么收敛由调用方决定。
- **本包没有新增**：WS 消息类型、错误码、配置键、HTTP 路由、center 侧行为、依赖。
  `peers` 帧字段未动（§5 第 3 条：`fetched_at` 不进协议，本地记收到时刻）。
- **已知限制（登记，不抢跑）**：① 不重连、不补传（`outbox` 属 P5-03），reconnect 策略
  由调用方决定；② 本地超时只标记 `timeout_unknown`，不向 center 发取消——取消本轮只由
  watchdog 与测试夹具触发（§5 第 5 条）；③ `progress` 只回调、不刷新本地心跳时刻，
  「进度延寿」是 center 侧判据（P2-03）；④ MCP 工具面在 P2-07，本包只提供连接与等待底座。

## 十九、R2-P2 / P2-05：edge runner 双车道、背压与进度

- **车道划分是冻结表，不是启发式。** `LANE_BY_ACTION` 只有四项：
  `tcp_probe` / `http_request` → FAST（并发 8），`exec` / `ssh_exec` → SLOW（并发 2）。
  查不到的动作**没有车道**（`lane_of()` 返回 `None`），直接回 `not_executed`，
  **绝不**落到某个「默认车道」——默认降落是将来误执行未登记动作的入口。
- **背压是「立即 E_BUSY」，不是排队。** `LaneQueue.submit()` 用 `put_nowait()`，
  满就抛 `LaneBusy`；**没有** `await queue.put()`。这一行是 TASK-009 的全部实现：
  允许等待就等于把上限交给了调用方的耐心，慢车道被 `exec` 堵死时会连带拖住
  所有后续请求，而它们本来可以立刻拿到 `busy` 去别处重试。队列深度常量
  `DEFAULT_QUEUE_SIZE = 32`，与 `05` §五 一致。
- **快车道与慢车道互不占用槽位**：`test_task_008_fast_lane_survives_saturated_slow_lane`
  把慢车道塞满后用 `tcp_probe` 走通，`test_task_008_fast_lane_does_not_consume_slow_slots`
  反向证明快车道跑满时慢车道仍有额度。两条是同一个命题的两面，缺一条就会漏掉
  「共享一个线程池」这种看似能过、实则退化成单车道的写法。
- **`Runner.handle()` 从不抛异常。** 一切失败都折成 `ResultMessage`：
  未登记动作 → `not_executed` + `E_UNSUPPORTED_ACTION`；车道满 → `busy` + `E_BUSY`；
  handler 内部异常 → `failed` + `E_INTERNAL`。理由：这里是 edge 的最后一个兜底，
  抛出去会打断 WS 读循环，一次业务失败变成整条连接失效。
- **心跳与 handler 并行、随任务结束收尾。** `_execute()` 起 `_heartbeat` 任务，
  `finally` 里 cancel 并 `suppress(CancelledError)` await——不比 handler 活得久、
  不漏取消异常。`heartbeat_interval_ms <= 0` 时不起心跳（显式关掉，不假装在报）。
  心跳只报 `running` 进度，不动结果；handler 自己调 `sink.report()` 打里程碑是**叠加**
  而非替代（`test_handler_can_report_milestones_on_top_of_heartbeat`）。
- **edge WS 客户端落本包**（§5 第 8 条），不新增工作包：
  - 收到 `ping` 回 `pong`，`ts` 用 `utc_now_rfc3339()`（`PongMessage.ts` 必填）。
  - `task` 帧 → `Runner.handle()` → 回 `result`；`control` 帧**只记日志**——
    进程组终止属 P5-02，本轮不实现取消落点。
  - `send_progress()` 断连时**吞掉并记 warning**，不上抛：执行本身不能被「报不上去」
    打断，进度是观测不是业务。
- **覆盖率**：`edge/runner.py` 96%、`edge/ws.py` 92%（两处门槛均为 90%）。
  未覆盖的 6 行 `runner.py` 是 `LaneQueue.close()` 与若干防御分支；
  `ws.py` 剩余缺口集中在 `50->exit` / `52->exit` 这类异常收尾路径，
  已由 `test_edge_progress_failure_does_not_break_execution` 与
  `test_edge_error_frame_is_logged_not_raised` 覆盖主分支，未为凑数造用例。
- **本包没有新增**：WS 消息类型、错误码、配置键、依赖、HTTP 路由。
- **已知限制（登记，不抢跑）**：① 只有车道骨架与传输层，**没有实现任何 action**
  （`tcp_probe` 在 P2-06，`http_request` / `exec` / `ssh_exec` 属后续轮次）；
  ② 不重连、不补传（P5-03）；③ `control` 帧不执行取消（P5-02）；④ edge 侧不判
  `env` 分句（§5：`ljb_connect` 的 `env` 本轮不分句）。

## 二十、R2-P2 / P2-06：`tcp_probe` 动作

- **「连不上」是成功执行的动作结果，不是动作失败。** `11` §8.4 末句是这一包的总纲：
  「连接失败是成功执行的动作结果，不是 MCP 工具错误；除非参数非法或设备不可用」。
  因此分三类，判据写在 `outcome` 上而不是只看 `connected`：
  | 情形 | outcome | data / error |
  |---|---|---|
  | 握手成功 | `succeeded` | `{host, port, connected: true, latency_ms}` |
  | 握手失败（拒绝 / 不可达 / 名字解析失败 / 超时） | `succeeded` | `{…, connected: false, latency_ms, error_code}` |
  | 参数非法 | `failed` | `error.code = E_INVALID_PARAMS` |
  「只看 `connected`」的测试会漏掉把失败抛成异常的那类错误，每个分支都同时断言两者。
- **输出键只有三个（+host/port）**，`11` §8.4 写死，不夹带。`host`/`port` 是回显，
  让上层不用自己拼回去；`test_success_payload_has_exactly_the_three_keys` 钉住键集。
- **`timeout_ms` 与 `deadline_ms` 是两个不同的预算，没有混用。** 前者是我们给这一次
  握手的时间（默认 3000，上限 `MAX_TIMEOUT_MS = 60000`），超了结果是「不通」；
  后者是 center 给整个任务的期限，超了任务变 unknown（P2-03 watchdog 管）。
  handler **不读** `deadline_ms`——替它解释会把两层超时搅在一起。
- **`error_code` 复用已有码，不新增**（§3 越界清单）：超时 → `E_TTL_EXCEED`；
  名字解析失败 → `E_DEVICE_NOT_FOUND`；拒绝/不可达/其它 → `E_UNAVAILABLE`。
  这三条都只描述**原因类别**，连通与否由 `connected` 表达，两者不冲突。
- **超时必须有独立证据。** 最初只用黑洞地址判 `E_TTL_EXCEED`，但「快速不可达」
  和「真超时」会得到同一个码——等于没测到超时。实测本机两种地址的行为后
  （`192.0.2.1:80` / `10.255.255.1:80` 均 `TimeoutError` ≈150ms；
  `127.0.0.1:9` 为 `ConnectionRefusedError` ≈0.25ms），补了两条对照：
  `test_timeout_path_is_a_real_timeout_not_a_fast_refusal`（耗时下界 ≥190ms）与
  `test_refusal_path_is_fast_and_carries_a_different_code`（毫秒级 + 不同码）。
- **收尾失败不改结论**：`writer.wait_closed()` 在对端 RST 时抛 `OSError`，此时握手
  已成功，只记 debug 日志。`CancelledError` 不在 `OSError` 里，取消照常上抛
  （`test_cancellation_propagates`）。
- **只测握手**：连上就立刻 close，不发应用层数据、不做 TLS。`test_probe_closes_the_connection_immediately`
  用真实 server 从对端读到 EOF 来证明，而不是断言我们自己调了 `close()`。
- **handler 从不抛异常**（与 `Runner.handle()` 契约一致）；唯一例外是
  `CancelledError`，它属于取消语义，得让车道/runner 收尾。
- **覆盖率**：`actions/tcp_probe.py` 98%（门槛 85%；`protocol` / `knowledge` / `runner`
  才是 90%）。唯一未覆盖行 160 是 `_classify` 的 `return` 兜底分支（未知异常类型），
  由 `assert` 语义保证不可达时也有返回值，未为凑数造一个假异常类型。
- **本包没有新增**：错误码、WS 消息类型、配置键、依赖、HTTP 路由、车道表项
  （`tcp_probe` 在 P2-05 已登记 FAST）。**未实现** `http_request` / `exec` / `ssh_exec`
  ——`ActionRegistry` 里没有它们，调用会明确回 `E_TASK_NOT_STARTED`（TASK-017），
  不挂空壳。

## 二十一、R2-P2 / P2-07：local MCP 的 5 个 `ljb_*` 工具

- **只挂 5 个工具，不塞占位。** `build_server()` 恰好注册指令组 5 个；
  `kb_*`（7）与 `sync_*`（5）一个都不注册。`MCP-001`「恰好 17 个」本身已登记
  §4.1（需 R3 补齐才可判），用 12 个空壳把数字凑到 17 是**把验收线做假**，
  也违反「禁止占位 token / 空成功」。
- **`env` 本轮不返回，这是规格裁定，不是遗漏。** §5 第 1 条曾裁定「edge 回一帧自检」，
  但 `specs/R2-P2.md` §1 与注 9 第 1 条最终把它改成**延后**：`05` §二 的 14 个消息
  类型没有承载帧，加帧＝新增 WS 消息类型（§3 禁止）。因此 `ljb_connect` 直接**不含**
  `env` 键，测试 `test_ljb_connect_does_not_return_env` 把「缺字段」钉成明确行为。
  **没有**用 `capabilities` 里的 `os` 去猜 `shell`——猜错的后果是 Agent 在 Windows
  设备上写 bash 语法，比不返回更糟。
- **`ljb_session` 是复数，且禁止静默切换。** 这是本包最危险的一处，单独说明：
  - `sessions` 永远是数组，即使只查一条（传 `conn_id`）——Agent 只写一套解析逻辑。
  - `active_conn_id` 只是**缺省值**：最近一次 `connect` / `call` 决定它。
  - 活跃会话 `lost` 后，指针**原样保留**，`mark_lost()` 不碰它。`ljb_call` 用原会话
    报 `E_SESSION_PEER_GONE`，**不换设备重试**。偷偷切到另一台会让命令打到错的机器上，
    这是比失败更严重的一类错误。`test_ljb_call_on_a_lost_session_reports_the_original_session`
    同时断言「未调用执行器」与「活跃指针没动」。
- **凭据只以 `source` / `persistent` 暴露。** 会话对象里**没有** `secret` 字段——存进去
  就一定会漏出来。密码只在 `ljb_connect` 的形参里存在一次，不哈希比对（比对在 center），
  不进 `repr`、不进日志。`test_ljb_connect_never_echoes_the_password` 与
  `test_ljb_session_never_leaks_credentials` 分别钉两个出口。
- **`persistent=false` 必带 warning**（`11` §7.2 末段）。本轮默认 `memory` +
  `persistent=false`，所以每条 connect 都带一条「重启需重连」。反向用例
  `test_ljb_connect_with_persistent_credential_has_no_warning` 证明这个 warning
  是**有信息量**的，不是恒有。
- **`ljb_devices` 单台刻意不含执行环境。** `shell` / `encoding` / `disk_free` /
  `os_version` 四个键一个都不返回（`03` §2.3）：执行环境归 `ljb_connect`，重复提供
  会出现两份来源不一致；磁盘与内核随时变，快照值会被误当成实时值。
- **`total` 是过滤后的总数，不是全量。** 若返回全量，Agent 拿 `total` 与 `devices`
  长度一比就会把分页误判成丢数据。默认 `limit=20`、上限 100（超限判 `E_INVALID_PARAMS`，
  不静默截断）。
- **`fetched_at` 用收到快照的本地时刻**（注 9 第 3 条），5 分钟从收到起算；
  从未收到过快照时 `fetched_at=null` + `stale=true`，不假装有数据。
- **`ljb_call` 的执行出口是注入的**（`CallExecutor`），本包不重复实现传输。
  未注入时明确回 `E_INTERNAL` 并**不带 `outcome`**——`TASK-017` 判的就是「不落库为成功」，
  返回一个假的 `succeeded` 比报错更糟。参数校验（动作枚举、`args` 类型、会话解析、
  `lost` 拦截）都在下发**之前**完成，校验失败一个字节都不往 edge 发。
- **错误对象统一形状** `{"error": {...}}`（`03` §1.2），`retryable` 一律查
  `RETRYABLE` 码表得出、不手填。工具**不抛异常**给 MCP 层，而是返回 `CallToolResult`：
  **错误分支 `is_error=True`，成功分支 `is_error=False`**（见下面第二十三节的整改）。
- **依赖变更**：`pyproject.toml` 新增 `mcp>=1.2`，实际锁定 `mcp==2.3.0` +
  `mcp-types` / `httpx2` / `jsonschema` 等 13 个传递依赖，`uv.lock` 同步更新。
  注意 2.x 的 `MCPServer` 是泛型（`MCPServer[None]`），`ToolError` 在
  `mcp.server.mcpserver.exceptions`，`CallToolResult` 字段是 snake_case
  （`structured_content`）——这三处都与 1.x 文档不同。
- **覆盖率**：`client/mcp_server.py` 100%、`client/sessions.py` 100%。
- **本包没有新增**：WS 消息类型、错误码、配置键、HTTP 路由。
- **已知限制（登记，不抢跑）**：① `env` 不返回（§4.1）；② `exec` / `ssh_exec` /
  `http_request` 三种 action 只有枚举值没有实现（P5-01），`ljb_call` 传给执行器后
  由 edge 回 `E_TASK_NOT_STARTED`；③ `query` 不匹配「备注」（无列可落，§5 第 2 条）；
  ④ 会话纯内存，进程重启后 `ljb_session` 返回空数组，需重新 `connect`；
  ⑤ 未接入真实 `ClientWs` / `TaskWaiter`（P2-07 只交工具面与会话层，接线在后续轮次）。

## 二十二、R2-P2 / P2-08：任务审计与两条只读查询

- **只有两条路由，一条写端点都没有。** `GET /api/v1/admin/tasks` 与
  `GET /api/v1/admin/tasks/{task_id}`（`04` §7.3）。取消端点属 P4-02，
  `test_cancel_route_is_not_registered` 把「**不注册**」钉成断言：
  请求 `POST .../tasks/{id}/cancel` 必须落 404/405，防止后续轮次被顺手提前挂上。
- **不新增迁移、不加列、不加索引。** `TaskAudit` 只在 P2-02 / P2-03 已经写好的
  `task` 与 `task_event` 两张表上做**只读**查询。P2-08 是唯一一个「零 schema 变更」
  的工作包。
- **分页是 keyset，不是 `OFFSET`。** 排序键 `created_at DESC, task_id DESC`，
  游标是 `(created_at, task_id)` 的 JSON→base64url（去 `=` 填充）。
  带 `task_id` 是必须的：`created_at` 来自时钟，同一毫秒批量落库会撞车，
  只按时间翻页会**整段漏行**。`test_identical_timestamps_do_not_lose_rows`
  用 4 条同时间戳记录翻 2 页验证，断言收齐 `t-0..t-3`。
- **`limit` 不夹边界。** `normalize_limit()` 对 `0` / 负数 / `>200` 一律
  `E_INVALID_PARAMS`，只有缺省才取 50。夹到 200 会让调用方以为「我要了 1000 就拿到
  1000」，而实际只拿到 200 还当是全集。`bool` 单独的守卫（`True == 1`）也一并保留——
  HTTP 层因为声明 `limit: int | None` 在框架层就被拦成 422，走不到这里，
  所以那条守卫是给**内部调用方**的，用直连单测覆盖，不是死代码。
- **游标坏了一律报错，不猜。** 非 base64 / 非法字符 / 非 ASCII / 非 JSON /
  缺 `t` / 缺 `i` / 字段非字符串 / 空串，12 种形状全部 `E_INVALID_PARAMS`。
  「尽力而为地猜」猜歪会静默返回**另一段**数据，比报错难查得多（ADMIN-014）。
- **过滤参数只认 `status` / `device_id` 两个等值收窄**，九维过滤不在本轮（§5 第 11 条）。
  两个都**不静默降级**：空串 `device_id` 视为参数写错回 400（若当过滤条件会变成
  `device_id = ''` 返回 0 条，调用方会误判「这台设备没任务」）；未知 `status` 同样 400，
  不当作「不过滤」——静默降级会把拼写错误吞掉。
- **坏 `data_json` 不让端点 500。** `task_event.data` 反序列化失败时降级成
  `{"raw": 原文}` 继续返回，审计视图宁可字段难看也不能整页挂掉。
- **错误对象统一形状** `{"error": {...}}`（ERR-001a/002/003/005/006），
  鉴权复用同一个 `AdminAuthenticator`，**错误响应同样回写 `X-Request-ID`**——
  排障时出错的请求 ID 不能比成功的那条更难找。
- **`request_id` 非法值按「未带」处理且不回显原值**（`coerce_request_id`）。
  测试里最初写 `req-trace-0001` 被判为新生成，**那是产品行为正确、测试数据错了**：
  合法形态是 `req-` + 26 位 Crockford Base32 ULID，已改用
  `req-01JABCDEFGHJKMNPQRSTVWXYZ0` 一类值。
- **覆盖率**：`center/admin/tasks.py` 100%、`center/admin/tasks_api.py` 100%
  （门槛 85%）。
- **本包没有新增**：WS 消息类型、错误码、配置键、依赖、数据表。
  `protocol/routes.py` 只加两个**路径常量**（`ADMIN_TASKS_PATH` /
  `ADMIN_TASK_DETAIL_PATH`），路由总数从 R1 的既有集合 +2。
- **已知限制（登记，不抢跑）**：① 无取消、无重试、无导出（P4-02 / P4-03）；
  ② 无九维过滤与全文搜索（§5 第 11 条）；③ `next_cursor` 只在**恰好取满**时返回，
  最后一页不给（避免调用方多翻一次空页）；④ 审计只读，不校验任务归属设备是否仍在线。

## 二十三、R2 审核第 1 轮整改 / M-1：`isError` 改为按 MCP-003 置真

- **问题性质：实现与已签字判据的文字不同，不是理解分歧。**
  `specs/R2-P2.md` §2 的 `MCP-003` 判据原文是「`isError=true`，text JSON 为统一错误
  对象」；原实现错误分支返回 `dict`，框架包成 `CallToolResult(is_error=False)`，
  并在模块 docstring 第 10 行写了「`isError` 保持 false」的理由。
  该理由（「`isError=true` 表示工具调用本身出错」）是对 MCP 语义的个人解读，
  `03` §二 只要求失败返回统一错误对象，**没有**规定 `isError` 必须为 false。
  判据既已签字，实现方不得单方面改口径——要么按判据做，要么走规格变更。
- **改法**：新增三个结果构造器，5 个包装函数统一走 `to_result()`。
  - `failure_result(payload)` → `CallToolResult(is_error=True, content=[TextContent(text=JSON)])`
  - `success_result(payload)` → `CallToolResult(is_error=False, content=[…], structured_content=payload)`
  - `to_result(payload)` → 判据**只有一处**：顶层有没有 `error` 键。
    不看 `code` / `message` 之类业务字段，避免某天业务数据里出现 `code`
    被误判成错误。
  - 抽成函数而不是在 5 个包装里各写一遍，正是因为原来 5 处各写一遍
    才容易出现「一处改了、另一处没改」的不一致。
- **错误分支不填 `structuredContent`**：§2 只规定了 `isError` 与 text 两件事，
  多塞一份结构体等于多一处可能与 text 打架的真相来源。测试
  `test_mcp_003_payload_classification_is_decided_by_the_error_key` 钉住这一点。
- **成功分支保留 `structuredContent`**：它是「人读 text、程序读结构体」的两份视图，
  由同一份 `payload` 序列化而来，`test_mcp_004_success_path_sets_is_error_false`
  断言二者相等，任何一边被单独改动都会红。
- **docstring 第 9~14 行重写**：删掉「`isError` 保持 false」的理由，改成
  「按 `MCP-003` 执行」，并写明 `03` §二 没有规定 `isError=false`，避免下一个人
  照旧注释又把口径改回去。
- **错误体字段数不是固定 7 个。** `ErrorObject.to_wire()` 用
  `exclude_none=True`，`hint` / `details` 不给就不出现。测试用
  `REQUIRED_ERROR_FIELDS`（5 个必填）断言「都在」，用 `ALLOWED_ERROR_FIELDS`
  断言「不越界」，而不是断言恒等于 7 键——后者会在 `details` 补上时误伤。
- **新增用例 4 条**（`tests/contract/test_mcp_ljb_tools.py`）：
  - `test_mcp_003_error_path_sets_is_error_true`：`ljb_connect` 未知设备，
    断言 `is_error is True`、text 能 `json.loads` 出 `{"error": {...}}`、必填字段齐全。
  - `test_mcp_003_every_tool_error_path_sets_is_error_true`：**5 个工具逐个**走一遍
    错误路径，防止某个包装函数漏改（本次的成因）。
  - `test_mcp_004_success_path_sets_is_error_false`：成功路径 `is_error is False`，
    结构与 `03` 一致，且 text 与 `structuredContent` 相等。
  - `test_mcp_003_payload_classification_is_decided_by_the_error_key`：直连单测分类函数。
- **先红后绿已验证**：把 `failure_result` 临时改回 `is_error=False`，3 条 MCP-003
  用例全红（MCP-004 不红，因为成功路径本来就对），还原后全绿。
  不是「写完就绿、从未证明能捕获回归」的测试。
- **未改动**：`LjbTools` 各方法仍返回 `dict`（解耦不变，测试可以直接调方法），
  口径转换只在 MCP 声明层做一次。错误码、WS 消息类型、配置键、依赖均未新增。

## 二十四、R2 盲验收整改：WS 运行依赖、参数错误统一错误体、disconnect 无会话改幂等

来源：`specs/.test-report-R2.md`（R2 盲验收，20 通过 / 0 失败 / 9 待人工）。
本节只记两条「必须修」的处置，以及一条「核对」的结论。

### 24.1 必须修 A：真 center 起不来 WebSocket

**故障**：真进程启动后 `/ws/v1/client`、`/ws/v1/edge` 全部 404，uvicorn 日志
`No supported WebSocket library detected`。`pyproject.toml` 只声明裸 `uvicorn>=0.30`，
`uv.lock` 里 `websockets` 出现 0 次。

**为什么 929 条测试全绿却没发现**：它们全部走 `starlette.testclient` 的进程内传输，
那层不经过 uvicorn 的协议栈，「缺 WS 库」对它完全不可见。**测试通过不能代表三端能连上。**

**处置**：
- `pyproject.toml`：`uvicorn>=0.30` → `uvicorn[standard]>=0.30`，并显式加 `websockets>=12`。
  两条并列是**故意的冗余**：`[standard]` 是 extras，将来若被谁改回裸 `uvicorn`，
  显式的 `websockets` 仍在；反过来 `websockets` 单独装也能让 uvicorn 的 auto 探测成功。
  `uv.lock` 随之新增 `websockets 17.4` + `httptools` / `uvloop` / `watchfiles` / `python-dotenv`。
- **不是新增技术栈**：`09` §四 的技术栈表写的是「HTTP/WS 服务 | fastapi、uvicorn」，
  WS 本就是 uvicorn 的职责范围，`[standard]` 是这个依赖项自带的 extras。
- 新增 `tests/integration/test_real_ws.py`（3 条）：`uvicorn.Server` 在随机空闲端口起真服务，
  `websockets` 异步客户端连 `/ws/v1/client` 与 `/ws/v1/edge` 各做一次 register，
  断言 `registered` 且 `ok=true`；第三条直查 `AutoWebSocketsProtocol` 非空。
  不 mock transport、不用 `TestClient`，单条约 1.6s（预算 15s）。
- **失败信息分两类**：`InvalidStatus` → 「WS 升级被 HTTP 拒绝，若 404 先查 pyproject」；
  `OSError` / `WebSocketException` / `TimeoutError` → 「握手失败，不是 404」。
  两者排查方向不同，混在一起会把人引错。
- **先红后绿已验证**：屏蔽 uvicorn 的 ws 协议模块后，3 条全红；还原后全绿。

### 24.2 必须修 B：参数错误绕过统一错误对象

**故障**：真 center 上 `GET /api/v1/admin/tasks?limit=abc` 返回 FastAPI 裸 422
`{"detail":[...]}`，且**不带 `X-Request-ID`**。违反 `03` §1（参数错误 400 + 统一错误对象）
与 ERR-002。

**根因**：`limit` 声明为 `int | None`，类型解析在**进入业务代码之前**由框架完成，
失败时抛 `RequestValidationError`，而 app 上没有任何 handler 接管它。
与 `limit=0` / `limit=201` 完全不同——那两条进了业务代码，由 `normalize_limit()` 报错，
所以一直是统一错误体。**同一条判据下两条路径，只测了一条。**

**处置**：
- `center/app.py` 注册 `@app.exception_handler(RequestValidationError)`，
  转成 `error_response(params_error(exc), request_id=request_id_of(request))`：
  status 400、body `{"error": {...}}`、`code=E_INVALID_PARAMS`、`details.field` 给完整路径。
- `request_id` 用 `request_id_of(request)` 而非 `new_request_id()`：与中间件绑定进日志的
  是同一个函数、同一份入参，因此值相同（ERR-002）；重新生成会让日志与响应体对不上。
- **不回显原始输入**：FastAPI 默认 422 带 `"input": "abc"`；对 query 无害，但对 body 参数
  就是泄漏面。统一入口一律不回显，比「按参数位置判断」可靠。
- `center/http.py` 的 `params_error()` 形参放宽为 `ValidationError | RequestValidationError`：
  FastAPI 那个在 mypy 眼里是独立声明，但两者都用 `.errors()` 给出同样的 `loc` 结构，
  没必要复制一份实现。
- **收紧了一条旧用例**：`test_admin_014_non_integer_limit_never_500s` 原来断言
  `status_code in (400, 422)`——那个「或」正是漏洞，它让裸 422 一路绿灯。
  改名为 `test_admin_014_non_integer_limit_is_a_unified_400`，只接受 400 + 统一错误体。
  这不是「放宽断言」，是**收紧**。
- 新增 4 条：入口 `request_id` 沿用、`details.field` 指出字段、不回显原始输入、
  另一条路由（`/admin/edge/devices/{id}/reset`）的缺参路径同样统一。
- **先红后绿已验证**：移除 handler 后 8 条全红，还原后全绿。

### 24.3 核对：`ljb_disconnect` 无会话返回 `E_TASK_NOT_STARTED`

**裁定：改为幂等成功，返回 `{"conn_id": null, "closed": false}`。已落地。**

起初我停下来交裁，理由与依据核查如下（保留备查）：

| 场景 | 整改前 | 整改后 |
|---|---|---|
| 无会话 + 未指定 `conn_id` | `E_TASK_NOT_STARTED`（retryable=true） | `{"conn_id": null, "closed": false}` |
| 指定一个不存在的 `conn_id` | `E_SESSION_FOREIGN` | `E_SESSION_FOREIGN`（不变） |
| 有会话，关闭后再断 | `E_TASK_NOT_STARTED` | `{"conn_id": null, "closed": false}` |

- `03` §2.2 对该工具只有一句行为描述「断开指定会话，缺省为当前活跃会话；清除自动重连状态」，
  **没有**规定无会话时的错误码。
- `11` §7.1 / §7.2 只给入参 `conn_id?: str` 与成功返回 `{"conn_id":…, "closed":true}`，
  同样没有错误码。
- `03` §5.2 的码表里 `E_TASK_NOT_STARTED` 的含义是「超时但确定未执行」，属**任务**层面；
  用它回答「没有会话可断」在语义上不贴切——而且它是 `retryable=true`，会诱导 Agent
  对着一个**永远不会成功**的操作反复重试。

**裁定依据**：`11` §7.2 成功返回里的 `closed` 布尔字段本身就把「到底关掉了一条没有」
编码进去了，不需要新增错误码来区分「没断成」与「本来就没得断」。断开天然幂等，
清理动作（`finally` 里兜底 disconnect）不该因为「本来就没连」而失败。
**不新增错误码、不改 `03`/`11`、不改 `specs/R2-P2.md` §2**，所以不需要重签。

实现要点：
- `SessionTable.close(conn_id)` 返回类型由 `str` 改为 `str | None`；`conn_id is None`
  且 `self.active() is None` 时返回 `None`，其余路径不动（`resolve` 仍抛
  `E_TASK_NOT_STARTED` / `E_SESSION_FOREIGN`，供 `ljb_call` 等其他调用方使用）。
- `ljb_disconnect` 收到 `None` 映射成 `{"conn_id": None, "closed": False}`，`conn_id`
  用 JSON `null`，**不编假 ID** 补位。
- 幂等只覆盖「手上没有任何会话」；点名一个不存在的 `conn_id` 仍报 `E_SESSION_FOREIGN`
  ——静默成功会把传错 `conn_id` 掩盖掉，两者语义不同。
- `close()` 的唯一调用点是 `mcp_server.py:289`，改动不波及别的路径。

## 二十五、R2 盲验收第二轮整改：D-1 明确拒绝不降级、D-2 断线不丢结论、D-3 三端接线

对应 `specs/.test-report-R2.md` §3 的 D-1 / D-2 / D-3。**D-4（`env` 分句）与 D-5
（SIGSTOP 下的 `E_TASK_NOT_STARTED`）经验收方裁定不是缺陷，未改动**；`uv` 不在 `PATH`
是环境问题，已写进 `README.md` 的「前置条件」。

### D-1 = F-1：本地把「center 明确拒绝」降级成 unknown

**原证据**：center 回 `E_INVALID_PARAMS`、`task` 表一行都没有，而本地落成
`timeout_unknown` + `E_TASK_UNKNOWN` + `retryable=false`。这抹掉了 `01` §五 的核心
不变式——「明确拒绝」和「不知道执没执行」是两件完全不同的事，后者要求人工去现场确认，
前者只要求改参数重发。

**根因**：`ClientWs.on_frame` 收到 `error` 帧只记一行 warning 就返回，等待者不知道
发生了明确失败，只能一直等到超时，超时路径的结论又只能是 unknown。

**对齐键**：`ErrorObject` 冻结的字段是 `code`/`message`/`retryable`/`source`/`request_id`
+ 可选 `hint`/`details`（`03` §1.2），**没有 `task_id`**——`task_id` 是 client 入口造的。
所以唯一双方都有的键是 `request_id`。为此在 `TaskWaiter` 里加了一张反向索引
`_by_request: request_id → task_id`，`prepare()` 时登记、`release()` 时清掉。

**实现**：
- `TaskWaiter.fail(task_id, error)`：查 `_STATUS_BY_ERROR_CODE` 得到本地终态 →
  `mark_status()` → 给等待者 `set_exception(_TaskFailed(error))`。`_TaskFailed` 是内部
  信号，**不把 error 帧伪装成 `ResultMessage`**——两者的字段集不同，硬套会丢失 `code`。
- `ClientWs._on_error_frame()`：解析 `ErrorObject` → `task_id_for_request()` 反查 →
  `waiter.fail()`。对不上任何在途任务时只记日志（可能是已收尾任务的迟到错误帧）。
- `_STATUS_BY_ERROR_CODE` 的映射按语义分两类：`E_TASK_NOT_STARTED`/`E_DEVICE_OFFLINE`/
  `E_SESSION_EXPIRED`/`E_SESSION_PEER_GONE` → `timeout_not_started`（确定没执行）；
  `E_INVALID_PARAMS`/`E_TTL_EXCEED`/`E_SESSION_FOREIGN`/`E_CONFLICT`/`E_BUSY` →
  `failed`。**没有任何一条映射到 `timeout_unknown`**——那正是要消除的降级。
- `retryable` 原样带回 center 的值，不在本地重算：同一个码在不同上下文可以有不同
  重试语义，center 比 client 更清楚。

### D-2 = F-2：断线重连后进度与最终结果永久丢失

**原证据**：center `succeeded`（断线后仍在写进度），local `timeout_unknown`，重连后
不补取、永久分裂。

**根因有两层**：
1. `wait()` 的 `finally` 里 `pop` 掉槽，槽一没了，迟到的 `result` 就找不到归属。
2. `local_task` 的 `timeout_unknown` 是**终态**（`TERMINAL_STATUSES`），`mark_status()`
   的 `WHERE status NOT IN (...)` 让它不可覆盖——这是契约层的设计，不能靠改它来绕过。

**实现（不新增任何 WS 帧）**：
- 槽生命周期拆开：`wait()` **不再** pop 槽，新增 `release(task_id)` 由调用方在拿到终态后
  显式收尾。`wait()` 用 `asyncio.shield(future)`，避免调用方超时把 future 一起取消
  （被取消的 future 再也收不到迟到结果）。
- `abandon_all()` 置 `slot.abandoned = True`，**不 pop 槽、不删 `_by_request` 索引**。
- `LocalTaskStore.revise_timeout_unknown()`：**唯一且极窄**的修正口子，`WHERE` 里写死
  `status = 'timeout_unknown'`。它修正不了任何其他终态——「终态只写一次」这条不变式
  对 `succeeded`/`failed` 依然成立，被修订的只可能是「本来就没结论」的那一格。
- `deliver()` 的顺序：先 `mark_status()`，写不进去**且**槽已 abandoned 时才走
  `revise_timeout_unknown()`。这样正常路径（槽活着）仍然恪守终态不可覆盖。

**为什么不需要新帧**：`result` 帧本来就带 `task_id`，重连后 center 按正常路径重投即可；
本地只要保留槽和 `local_task` 行就能接住。D-2 的缺口全在本地生命周期管理，不在协议。

### D-3 = F-3：三端没接线，也没有入口

四处缺口逐一补上：

1. **`ljb_connect` 真的发 `connect_request`**：`LjbTools` 新增 `connect_executor` 参数
   （`Callable[[conn_id, device_id, password, purpose], Awaitable[dict]]`），由
   `ClientRuntime._connect_over_ws` 实现：发帧 → 等 `connect_response` →
   校验 `conn_id` 一致 → `error` 原样带回 / `ok` 才成功。`connect_executor is None` 时
   明确失败（`E_INTERNAL`），**不再假装成功**。删除 `_counter` 与 `_next_conn_id()`。
2. **`ljb_call` 的 executor 不为 `None`**：`ClientRuntime._call_over_ws` 走
   `prepare()`（发送前持久化）→ `send_task()` → `wait()` → `release()`。
3. **edge 的 `on_connect_request` 实现**：`make_connect_handler(ws)` 解析
   `ConnectRequestMessage` → `ws.respond_connect(conn_id=原值, ok=True)`。
   `conn_id` **原样带回、不新造**（center 靠它配对）。
4. **可执行入口**：`08` §六 的 systemd 单元写的是 `coglink-agent run`，据此定名：
   `coglink-center` / `coglink-agent run` / `coglink-client {mcp,run,doctor}`，
   同时提供 `python -m coglink.center` / `.edge` / `.client`。命名依据记在
   `pyproject.toml` 的 `[project.scripts]` 注释里。

**`conn_id` 归属**（问答裁定）：由 local-client 生成，格式 `conn-<ULID>`（`05` §4.1
第 237 行），不是裸 ULID、不是 center 生成；`11` §7.2 的 `ljb_connect` 入参里没有它是
设计如此；`connect_response` 必须回同一个 `conn_id`，对不上按协议错误处理。

**设备在线判定**（问答裁定）：以 center 的 `connect_response` 为准，本地 `peers` 快照
**只作 hint**，不许用它做否定判断——快照是陈旧副本，会误杀刚上线的设备。

### 过程中修掉的三个真实产品缺陷

这三个都是「跑了真链路才暴露」的问题，单测和契约测试都盖不住：

1. **`ClientRuntime.connect()` 把裸 `websockets` 连接当 `FrameSocket` 用**。第一帧就炸
   `'ClientConnection' object has no attribute 'send_json'`。以前被 `# type: ignore[arg-type]`
   压住了，类型的错被忽略、运行时才现形。→ 新增 `client/ws.py` 的 `WebsocketsAdapter`
   + `JsonTransport` 协议，`socket` 参数收紧为 `FrameSocket`，去掉 `type: ignore`。
2. **读循环认不出 `connect_response`**。`start()` 起的是 `ws.receive_loop()`，只有
   `pump()` 认识 `connect_response`。于是 `connect_request` 发出去了、edge 也回了，
   应答却在本地被当成未知帧丢掉，`ljb_connect` 只能干等超时。→ `start()` 改起 `pump()`；
   `pump()` 的退出语义与 `receive_loop` 对齐（异常即断线，走 `mark_disconnected()`）。
3. **`_call_over_ws` 丢掉了 `ResultMessage.error`**。`abandon_all()` 明明把
   `local_timeout_error()` 塞进了 `error` 字段，调用方却只取 `task_id`/`outcome`/`data`，
   于是「结果未知」被当成一条成功返回：`outcome=unknown`、`data=None`、连 `error`
   都没有。→ 结果带 `error` 时按错误返回。这是 D-2 链路上的真漏点。

另有一处入口缺陷：`edge/__main__.py` **缺 `if __name__ == "__main__":` 守卫**，
`python -m coglink.edge` 静默什么都不做、退出码 0——entry point 最隐蔽的一种坏法。

### E2E 覆盖（问答裁定 5 条）

`tests/integration/test_e2e_three_tier.py`，真 center + 真 edge + 真 client，
不 mock transport、不用 `TestClient`、不替换 `tcp_probe`：

| 用例 | 内容 |
|---|---|
| E2E-1 | `tcp_probe` 成功，双库 `succeeded` |
| E2E-2 | `tcp_probe` 连不上 → `outcome=succeeded` + `connected=false` + `error_code`（`11` §8.4） |
| E2E-3（2 参） | center 入口拒绝，本地拿到同一个码、落 `failed`、center 无 task 行 |
| E2E-4 | 断线 → center 跑完 → 重连 → `timeout_unknown` 修正为 `succeeded` |
| E2E-5 | connect 到不存在的设备 → `E_DEVICE_NOT_FOUND`、`source=center` |

E2E-3 的参数用例必须挑**只有 center 才能判**的：`ljb_exec` 那种非法 action 在本地
`CALL_ACTIONS` 白名单就被挡掉了，`source` 会是 `local-client`，测不到 D-1。改用
`http_request`（本地放行、center 的 `SUPPORTED_ACTIONS` 拒绝）与 `port=0`（本地放行、
center 的 `_validate_probe_params` 拒绝）。

E2E-4 的任务要**够慢**：探本地监听端口会瞬间成功，断线时任务早已终态、
`abandon_all()` 收敛的是空集。改用 RFC 5737 的 TEST-NET-1（`192.0.2.1`）——保证
不可路由，SYN 石沉大海，一直挂到 `timeout_ms`。并用 `_await_inflight()` 等
「本地已落盘 **且** center 已收下」再断线，替代不可靠的固定 `sleep`。

## 二十六、R2 第三份盲验收整改：G-1 `ws://` + `tls_verify:false`、G-2 客户端重连

对应 `specs/.review-impl-R2-6.md` 的 G-1 / G-2。**F-1 未按「缺陷」处理**（见本节末）。

### G-1：`tls_verify: false` + `ws://` 直接崩

**原证据**：`client/runtime.py` 无条件把 `ssl=` 传给 `websockets.connect`，于是
`ValueError: ssl argument is incompatible with a ws:// URI`，进程崩在启动。本机联调用的
就是 `ws://`，而 `tls_verify: false` 是自签证书场景的标准配置——两者一撞就死。

**改法**：新增 `ssl_context_for(ws_url, tls_verify)`，把「一个 URL 该配什么 SSL 上下文」
收成一处纯函数：

| 组合 | 返回 | 理由 |
|---|---|---|
| `ws://` + 任意 `tls_verify` | `None` | 明文连接，`ssl=` 是 `websockets` 的非法组合 |
| `wss://` + `tls_verify: true` | `None` | 交给库默认校验（`05` §二 末条：默认不许关） |
| `wss://` + `tls_verify: false` | `CERT_NONE` 上下文 | 自签证书要能连；`check_hostname` 也置 `False` |

只关 `verify_mode` 不关 `check_hostname` 是「关了等于没关」的典型写法：`ssl` 会在握手
阶段抛 `ValueError: check_hostname requires server_hostname`。两个开关都显式关。

`ssl=None` 也不是可行替代：`websockets` 对 `ws://` 传 `ssl=` 就报错，无论值是什么。
所以是**不传这个关键字**，而不是传 `None`。

**用例**：`tests/unit/test_client_tls.py` 三条判定（`ws://` 两种都不给上下文、
`wss://` + true 交给库、`wss://` + false 真的关掉两个开关）+
`test_e2e_three_tier.py::test_e2e_6_ws_with_tls_verify_false_still_connects`
（真 center + 真 edge + 真 client，`ws://` + `tls_verify: false` 跑完一次 `tcp_probe`）。

### G-2：center 重启后客户端不重连

**原证据**：SIGKILL center 后重启，20 秒内 `/ws/v1/client` 一次都没再出现（对照：edge 会
重连）。`client/runtime.py` 的 docstring 还写着「不做的：不自动重连」——这是与 `05` §七
第 6 条（「WS 重连必须采用有上限的指数退避」）直接冲突的自我豁免，删掉。

**改法**：把「读循环」升级成「连接守护」。

- `start()` 注册成功后起**一个**守护任务 `_supervise()`；读循环、断线收敛、退避重连
  都在它里面。
- `pump()` 的语义从「跑读循环」改成「在守护上等待」。这同时消灭了一个真实隐患：
  以前 `start()` 起一条读循环、`mcp` 模式又起一条 `runtime.pump()`，两条 `recv()` 抢
  同一条连接，第二条一起就把 `closed` 置位带死整条连接。守护只有一个，调用方等几次
  都只有一条读循环。
- 退避：`center.reconnect_min_ms` 起步、逐次翻倍、上限 `center.reconnect_max_ms`。
  **连上不等于可用**，必须完成一次 `register` 才算回到「已注册」；注册被拒也继续退避
  且不重置计数——把「TCP 连上」当成功会让「注册一直被拒」变成每 `min_ms` 一次的忙轮询。
- 重连成功不新造任何帧。在途任务沿用 D-2 的槽（断线时已收敛成 `timeout_unknown`，
  重连后迟到的 `result` 会把它修正成真实终态）。`ClientWs.attach()` 只换 socket 与
  `closed` 标志，**不碰** `TaskWaiter`——在途任务属于「这次任务」，不属于「这条连接」。
- 连接工厂 `_open_socket(config)` 首次连接与每次重连共用一份实现，G-1 的 ssl 判定
  因此只有一份，不会被抄第二份。

**用例**：`test_e2e_7_client_reconnects_after_center_restart`（真 center + 真 edge + 真
client）：发起一条 20s 才出结论的任务 → 停掉 center（同端口）→ 断线立刻可见
（`ws.closed`、本地 `timeout_unknown`、`ljb_call` 回 `E_TASK_UNKNOWN`）→ 重启 center →
预算 10s 内 `ws.closed` 复位**且** center 的 `principal.last_seen_at` 前移（只有
`register` 与心跳写这一列，心跳间隔 30s，预算内不可能是心跳）→ 最后断言双库对这条任务
的结论一致（都是 `timeout_unknown`：center 是 `recover_after_restart()` 把上一进程的
在飞任务统一转 unknown，本地是断线那一刻的唯一诚实结论）。

**反向验证**：把 `connect()` 的 `connector` 临时改成 `None`（等于关掉重连）后重跑，
该用例在 10s 预算处失败；恢复后 2.18s 通过。这条用例不是空转的。

### F-1：不按缺陷改代码，但补了真实取证

验收的取证方式是「起子进程后直接观察」：`run_stdio_async()` 在 stdin 不是真 MCP 客户端
时会立刻 EOF，TaskGroup 收掉读循环、连接随之关闭——这是预期行为。按裁定**未为它改代码**。

按要求补了真实 MCP 客户端取证，并固化成用例
`test_e2e_8_formal_mcp_entry_serves_ljb_tools`：用 `mcp` SDK 的 stdio client 完成
`initialize` → `list_tools`（5 个 `ljb_*`）→ `tools/call ljb_connect`（拿到真
`conn-<ULID>`）→ `tools/call ljb_call(tcp_probe)`（`outcome=succeeded`）。

结论：**G-2 之前 F-1 的症状是真的**（双读循环互相踩死，`ljb_connect` 恒
`E_SESSION_PEER_GONE`），但根因在「谁拥有读循环」，与 G-2 是同一处代码。G-2 把读循环
收成单守护之后该症状消失——这不是「为 F-1 改的代码」，是结构改动的结果；用例留着
防它复发。

### 文档

`README.md` 的「起三端」改成两条路：装了包用 console script（`uv sync --all-groups`），
没装包用 `python -m coglink.center|edge|client`。并写明「`.venv` 里没有 `coglink-*`
是因为这个 venv 没装过本包（也没有 pip），不是 `pyproject.toml` 的问题」。
顺带修正端到端示例里的入参名：`ljb_call` 的第二个参数叫 `args`，不是 `params`。

## 二十七、R3-P3 / P3-01、P3-02：发布事务与版本规则

1. **版本模块落在 `coglink/kb/version.py`**，不放在 `center/`：同一套 `V<major>.<minor>`
   既被 center 的发布事务分配，也会被 local-client 的 `sync_status`/镜像比较复用。
   只接受两段十进制、拒绝前导零（`V01.0` 与 `V1.0` 不能成为两个版本）；分配规则是
   `current.minor + 1`，空库固定 `V1.0`，`major` 不自动提升。
2. **发布事务先取草稿快照、再进 `BEGIN IMMEDIATE`**。快照在事务外读，是为了让两个
   基于同一 base 的并发发布都拿到旧基线；进入事务后重新读取当前最大版本并比对，
   后提交的一方得到 `E_KB_BASE_VERSION_CONFLICT`（KB-005）。版本分配与清单写入在
   同一事务内完成，失败不占号（KB-004）。
3. **每个 release 存完整清单**，不是 changes；base 清单 + 草稿 add/modify/delete 得出
   目标清单。`manifest_md5` 只对 `files` 数组的规范 JSON 计算（key 排序、紧凑、UTF-8），
   不含 `version`，与 `11` §5.1 一致。
4. **发布清空草稿时只删除快照里的行**（path/action/blob_md5/size 四项都匹配）。
   快照之后到达的草稿改动保留，避免「发布同时编辑」丢内容（PUB-003）；没有剩余行时
   `revision` 重置为 1，有剩余行时保留编辑者已经加过的 revision。
5. **`kb_draft` 单例行由发布事务兜底创建**（`INSERT ... ON CONFLICT DO NOTHING`）。
   正常入口仍由 P3-03 维护草稿；这里只是让空库首发不依赖「草稿行一定先存在」。
6. **`CenterRuntime` 增加 `knowledge_writer`**。`04` §8.5 要求逐库单写者；knowledge 的
   发布事务不能借 forward 的队列，否则知识库写入会阻塞任务面。
7. **测试造草稿的方式**：P3-01 只交付发布事务，草稿状态机属 P3-03；集成测试用夹具
   直接落 `kb_draft` / `kb_draft_file` 行，`kb_blob` 仍经 `ReleaseService.store_blob`
   写入，保证测的是真实 blob 去重与引用关系。

## 二十八、R3-P3 / P3-03、P3-04：草稿、提交审核与同步 API

1. **服务入口按职责拆成四个模块**：`center/knowledge/draft.py`（草稿 CRUD/revision）、
   `submission.py`（提交、审核、apply-to-draft）、`auth.py`（`client_token` HTTP 鉴权）、
   `sync.py`（下载记录与 applied）。`api.py` 只做 HTTP 参数/响应投影，不写业务规则。
2. **草稿 revision 的口径**：`kb_draft` 单例行懒创建；首次编辑时 `base_version` 固定为当前
   最新发布版本，`revision=1`。每次 put/delete/apply 都在**同一个 `BEGIN IMMEDIATE`** 里
   校验 `expected_revision`、改行、`revision += 1`；冲突时不落任何行。发布由 P3-01 负责，
   发布后草稿行清空、`revision` 归 1。
3. **提交去重按文件级 key 计算**：`md5(path + "\0" + content_md5)`，比较范围是同节点且
   `status != 'rejected'` 的历史提交。`kb_submission.dedupe_key` 只有一列，单文件提交直接
   存该文件的 key；多文件存所有文件 key 排序后的 MD5。去重比较始终现场按文件 key 算，
   不依赖这列的聚合口径。命中只回 `{path, existing_submission_id}`，不合并、不改路径。
4. **审核意见上限取 2000 字符**。`03`/`11` 没有给数值，取能容纳完整评审说明、又不会撑爆
   一行的长度；超长是 `E_INVALID_PARAMS`，事务前拒绝，不截断后静默保存（SUB-006）。
5. **apply-to-draft 的基线检查**是 `submission.base_version == draft.base_version`；
   不相等返回 `E_KB_BASE_VERSION_CONFLICT`。`pending`/`rejected` 先判状态机，
   返回 `E_KB_SUBMISSION_STATE`（SUB-004）。
6. **P3-04 注册的 7 条路由**：`GET current`、`GET manifest`、`GET bundle`、
   `POST submissions`、`GET submissions`、`GET submissions/{id}`、`POST applied`。
   `GET nodes/{node_id}/status` 的常量保留，但读取面按工作包顺序留给 P3-06；本批不注册，
   避免出现「路由在了、状态口径还没定」的半成品。`GET submissions` 是提交列表，
   P3-12 的 `sync_list_submissions` 复用同一形状。
7. **HTTP 鉴权只有 `client_token`**：带 `node_id` 的端点（POST submissions / applied）
   按该节点查 `principal(role='client')` 再做 argon2id 校验；不带范围的轻查询遍历活跃
   client 身份。`edge_token`、admin token 调这些端点一律 401，不做「查到 principal 就放行」。
8. **applied 的证据链**：bundle 成功返回前写一行 `kb_sync_event(kind='download',
   to_version=...)`；applied 只接受「该节点最近一次下载的 to_version」。没有下载记录或版本
   不符都返回 `E_CONFLICT`（`details.reason` 分别为 `no_download_record` /
   `version_mismatch`）。重复上报同版本幂等。`kb_node` 在首次下载/上报时懒补一行逻辑身份，
   正式节点管理仍归 P3-06。
9. **bundle 本批固定 full**：ZIP 含 `manifest.json`、`changes.json`（全 add）、`files/<path>`。
   `GET manifest?from=` 的 delta 由 P3-03 的 `ReleaseService.diff` 提供；`from` 不存在时
   返回 full + `reason=base_unavailable`。delta 包生成与 full 降级阈值留给 P3-05，
   本批没有占位实现。
10. **已知限制**：`POST /api/v1/kb/submissions` 尚未消费 `Idempotency-Key`。04 §六要求写接口
    支持它，但本批的 SUB-001~007 没有对应判据，且新增幂等表会改动 11 §3.3 的固定 schema；
    当前重复提交会得到一份新提交并带 `duplicates` 标记，不会误合并。留待 P4 管理面或后续
    单独裁定。

## 二十九、R3-P3 / P3-05、P3-06：增量包、full 降级与分发状态

### 二十九.1 `GET /api/v1/kb/submissions` 的补登记（第 8 条路由）

`04` §五 的表只列了 7 条 local-client 同步路由，但 `03` §4.2 的只读提交工具表与
`10` §3.2 的 `sync_list_submissions` 行都要求「默认 pending / all / 分页 / 只返回本节点
提交 / `pending_total` 正确」。这需要一个「按节点列出提交」的 HTTP 面，`04` §五 漏了
`GET /api/v1/kb/submissions`（与 `POST` 同路径、不同方法）。

- **依据**：`03` §4.2 `sync_list_submissions`（收 `{items,next_cursor,pending_total}`）、
  `10` §3.2 的 SUB-003 场景列、`11` §6.3/§7 的提交查询形状。
- **为什么不能去掉**：去掉 `GET submissions` 后，`sync_list_submissions` 没有可调用的
  list 端点，`pending_total` 也无处计算；`sync_get_submission` 只能按 id 逐个取，无法完成
  「列出本节点待审提交」这一步，SUB-003 不可实现。
- **性质**：这是 `04` §五 **表格遗漏的补登记**，不是新契约。路由路径、方法、鉴权与响应
  形状均来自上述既有条款；`specs/` 未改动。

### 二十九.2 P3-05 的 mode 判定与包校验

1. **`mode=full` 的三条触发**按 `specs/R3-P3.md` §2 注 7 落实在
   `center/knowledge/bundle.py::BundleService.plan/build`：
   - `from` 不在 `kb_release` → `reason=base_unavailable`；
   - delta 变更文件数 `* 2 >` 目标文件数（严格大于 50%）→ `reason=delta_too_large`；
   - 生成的 delta 包字节数 `> max_bundle_mb` → 重建完整包，`reason=bundle_too_large`。
   `manifest?from=` 只适用前两条（不需要先生成包）；`bundle?from=` 三条都适用。
   `from` 缺省（没有 `from` 参数）固定 full，不参与 50% 判定。
2. **不新增配置键**：解压后总大小上限默认为 `knowledge.max_bundle_mb`，文件数上限用
   `knowledge.max_files`。`BundleService` 的构造参数只接受这三个值的注入，供测试缩小限额，
   没有新的 YAML/env 键。
3. **包内结构**沿用 `11` §5.2：`manifest.json`（目标完整清单）、`changes.json`
   （`from_version/to_version/mode/manifest_md5/changes`）、`files/<path>`（仅
   add/modify）。完整包把全部文件标成 `add`，与 P3-04 的 full 形状一致。
4. **包 MD5 走响应头**：`X-Bundle-MD5`、`X-Bundle-Mode`、`X-Bundle-Version`、
   `X-Manifest-MD5`。`04` §五 要求包内「至少包含包 MD5」，但把 ZIP 自身哈希写进 ZIP
   会自指；因此包哈希与目标版本通过响应头回传，ZIP 内仍保留 manifest 与每文件 MD5。
5. **校验入口**是 `verify_bundle` / `BundleService.verify`：先查路径与限额，再解析
   manifest/changes，再逐文件验证。任何一步失败都抛错、不返回部分结果；P3-09 的原子
   切换只消费成功返回值，因此 KB-008/009 的「不得部分切换」由「无中间结果」保证。
6. **错误码与 `details.reason`**（注 7 + SEC-006）：
   - `E_INVALID_PATH`：`traversal` / `absolute` / `nul` / `backslash` / `duplicate` /
     `symlink` / `unexpected_entry` / `empty` / `segment`；
   - `E_PAYLOAD_TOO_LARGE`：`bundle_size` / `file_count` / `unpacked_size`；
   - `E_KB_HASH_MISMATCH`：`package_md5` / `zip_corrupt` / `missing_metadata` /
     `manifest_json` / `manifest_md5` / `changes_json` / `changes_mismatch` /
     `file_size` / `file_md5` / `to_version` / `from_version`。
7. **安全告警落点**：`BundleService.verify_download` 在失败时写一行
   `kb_sync_event(kind='download', status='failed', error_code=...)`；成功时写
   `status='ok'` 并带真实 `mode`。`kb_sync_event` 没有详情列，`details.reason` 只出现在
   错误对象里；表内保留 `request_id`、`from_version`、`to_version`、`bytes`、`duration_ms`，
   足以按 `request_id` 与日志串联。
8. **已知限制**：完整包超过 `max_bundle_mb` 时仍会返回。注 7 只用该阈值触发「delta → full
   降级」，没有规定 full 也超限时怎么办；若直接拒绝，首次同步永远无法完成。客户端
   （P3-09）仍应按 `max_bundle_mb` 做下载上限，届时可在客户端侧明确失败，而不是在 center
   生成阶段制造一个无法自愈的版本。

### 二十九.3 P3-06 的分发状态与失败留痕

1. **`GET /api/v1/kb/nodes/{node_id}/status`** 只允许 `client_token` 且 `node_id` 必须与
   token 对应（与 `POST applied` 同一鉴权路径）。返回字段：
   `node_id`、`applied_version`、`latest_version`、`update_available`、`last_status`、
   `last_check_at`、`last_sync_at`、`last_error_code`、`last_error`、
   `bytes_downloaded`、`duration_ms`。
   `update_available` 用 `kb.version.version_key` 的 `(major, minor)` 比较，不使用字符串比较。
2. **下载成功**写 `kb_sync_event(kind='download', status='ok')`，并把
   `kb_node_applied.last_status` 置为 `pending`；`applied_version` / `last_sync_at` 不动，
   这样状态里能看出「已下载、待切换」。
3. **下载失败与 applied 失败都留痕**：`NodeSyncService.record_failure` 写
   `kb_sync_event(kind='download'|'apply', status='failed', error_code=...)`，并更新
   `kb_node_applied.last_status='failed'`、`last_error_code`。失败**不清空**最近一次成功的
   `applied_version` / `last_sync_at`；节点重新成功后 `last_error_code` 清空，历史失败仍可
   从 `kb_sync_event` 查到。
4. **applied 校验失败**（没有下载记录、上报版本与最近下载目标不符）由 `report_applied`
   捕获 `CogLinkError` 后在新写事务里调用 `record_failure`：原校验事务已经回滚，若在同一
   事务里写告警会一并回滚。
5. **未知节点**查询返回空状态（`applied_version=null`、`last_status=null`），不返回 404。
   节点身份由 `client_token` 决定；`kb_node_applied` 行只在首次下载/上报时懒创建，
   查询本身不写库。
6. **HTTP 面范围**：本轮只注册 `status` 这一条读取路由；`GET /api/v1/admin/kb/nodes`
   等 Admin 分发列表仍按 `specs/R3-P3.md` §4.1 留到 P4。

## 三十、R3-P3 / P3-07、P3-08、P3-09：本地扫描、索引与受管镜像

### 三十.1 P3-07 的路径、frontmatter 与工作区扫描

1. **路径安全只有一个入口**：`kb/paths.py::validate_kb_path` 拒绝空串、NUL、反斜杠、
   绝对路径、盘符前缀、`..` 段、空段/`.` 段、尾斜杠与超过 512 字节（按 UTF-8 字节计）；
   `ensure_within_root` 在其上再做一次真实路径判断，符号链接指向根外返回
   `E_INVALID_PATH` / `details.reason=symlink_escape`。扫描、镜像落盘、读取共用这一套，
   不在各模块各写一份。
2. **扫描范围照 `03` §3.4.1**：只收 `.md` 与 `.png .jpg .jpeg .gif .svg .pdf`；隐藏文件/
   目录、`.DS_Store`、`*.tmp`、`*.swp` 恒忽略，`ignore_file`（默认 `.coglinkignore`）支持
   注释、空行、`!` 反选、目录尾斜杠、`*`/`?` 通配与 `/` 锚定。目录符号链接不跟随，
   文件符号链接只允许指向根内；指向根外一律拒绝（`03` §3.4.1 的「符号链接逃逸」）。
3. **frontmatter 全可选**：缺整个块记 `frontmatter_missing`，缺 `title` 记
   `title_missing`，YAML 坏/未闭合记 `frontmatter_invalid`，`tags` 不是字符串数组记
   `tags_invalid`；四种情况都用文件名 stem 兜底标题，**不拒绝**（R3 注 7、KB-020）。
   正文与 frontmatter 原文不被改写；`read_workspace_text` 返回原字节解码结果，供 P3-11
   的 `kb_read` 直接使用。
4. **扫描不做时间戳判断**：本包只产出路径、大小、MD5、mtime 与元数据；「路径 + MD5 集合
   差异」与基线比较属 P3-10，本包不提前实现。上限按单文件 5 MiB、20,000 个文件、2 GB
   处理；超限给 `file_too_large` / `scan_truncated` warning，不静默丢文件。

### 三十.2 P3-08 的 FTS5 索引

1. **迁移目录**是 `migrations/client_knowledge/0001_v1.sql`，DDL 逐字取自 `11` §3.4，
   但**不含 `local_task`**——那张表归 R2 的 `tasks.db`，同一张库再建一次会与
   `migrations/client_tasks` 冲突。`common/db.py` 的 `DbName` 增加 `client_knowledge`
   以便 `default_migrations_dir` 可用；`ALL_DATABASES` 仍只有 center 三库，避免中心端启动
   时误迁本地库。
2. **中文预分词**：`kb/tokenizer.py` 入库 token 为「连续汉字原文 + 单字 + 双字 + 三字 +
   英文/数字词」，空格分隔；查询侧只取单字/双字（长查询取双字组合）。这样 `板卡`、`网络`
   直接命中，不依赖 trigram 的最短长度；查询 token 逐个加双引号，避免 FTS5 MATCH 语法
   注入。`body_tokens` 同时包含路径、标题与 tags 的分词，因此中文文件名/标题/tag 可检索。
3. **重建是全量的**：`KnowledgeIndex.rebuild` 在一个 `BEGIN IMMEDIATE` 里先删除并重建
   `kb_fts`（连 shadow table 一起重来），再清空 `kb_doc` 并逐篇写入；失败整体回滚。
   输入只有调用方给的本地正文，模块内没有 socket/http 调用；P3-11 的 `kb_reindex` 负责
   把工作区与当前 active 镜像的文件读出来交给它，不会联网。
4. **同路径冲突**：`SearchHit.conflict` 对同路径的 local/center 两条都置真，local 排在
   center 前；按路径分组后组间按最佳 bm25 得分排序，组内 local 优先。`03` §7.3 的
   `keys` 固定为 `path/title/tags/score/origin`，**没有 conflict 列**；P3-11 投影时把
   conflict 事实放进 `warnings`（不扩 keys），这是本包留下的待接线点。
5. **索引缺失与损坏**：`status().ready=false` 表示表不存在；`search` 返回
   `E_KB_INDEX_CORRUPT` / `details.reason=index_missing`，不自动创建、不联网。重建会
   先 `DROP TABLE IF EXISTS kb_fts` 再建，因此 FTS shadow table 损坏也能从正文恢复
   （KB-016）。
6. **`kb_mirror` / `kb_sync_state` 本包只建表不写**：它们的写入语义分别依赖 P3-12 的
   下载流程与 P3-10 的快照基线；本包不提前填半成品状态，避免出现两个来源不一致。

### 三十.3 P3-09 的受管镜像

1. **目录布局**照 `11` §3.4：`state/mirror/versions/<V>/`、`state/mirror/active.json`、
   `state/tmp/`。每个版本目录里的 `.coglink-manifest.json` 是**完成标记**：它最后写入，
   含 version、generation、manifest_md5 与文件清单；`active.json` 只有
   `{"version","generation"}` 两键，原子 rename 是唯一提交点。
2. **校验复用 P3-05 的 `verify_bundle`**：包哈希、manifest 规范哈希、每个文件大小/MD5、
   ZIP 路径/限额都在写暂存区之前完成；校验失败时连暂存目录都不创建。随后本地再按
   `max_file_mb` 查一次单文件上限，并把 delta 的基础版本文件与目标 manifest 逐字节复核，
   防止「旧版本本身已损坏」被 delta 带进新版本。
3. **delta 的构建方式**：先把当前 active 版本 `copytree` 到暂存目录，再按 `changes.json`
   写 add/modify、删 delete；full 则从空目录写全部文件。删除只作用于镜像，工作区从不
   被读取或写入——`MirrorStore` 只拿到 `state_dir`，没有 workspace 参数。
4. **失败不变式**：`apply_bundle` 的所有写操作都在 `tmp/mirror-<generation>` 内；任何异常
   都 `rmtree` 暂存并重抛，`active.json` 与旧版本目录保持原字节。KB-008/009 的「旧索引
   仍可用」由「本包完全不碰 index.db」保证，索引重建由调用方在切换成功后另行触发。
5. **回退与清理**：`active()` 发现 active 指向缺失/未完成版本时，选择版本号最大的完整
   目录并原子重写 `active.json`；成功切换后只保留新 active 与上一版，其余版本目录清理，
   非版本名目录不动（避免误删用户放进 mirror 的东西）。
6. **已知限制**：`active.json` 不带 manifest_md5（照 `11` §3.4 的两键形状），manifest
   哈希从版本目录的完成标记读取；`MirrorStore.apply_bundle` 只消费已下载的字节，HTTP
   下载与 `applied` 上报归 P3-12；索引与镜像的联动（切换成功后重建）归 P3-11/P3-12
   的编排层，本包不跨层写 index.db。

## 三十一、R3-P3 / P3-10：工作区快照与提交基线

1. **快照严格复用 P3-07 的扫描口径**：`take_snapshot` 调用 `scan_workspace`，只收
   `.md` 与受支持附件，忽略隐藏文件/目录、`.DS_Store`、`*.tmp`、`*.swp` 与
   `ignore_file`（配置键 `knowledge.ignore_file`，默认 `.coglinkignore`）。快照条目是
   `path / md5 / size`，按路径 UTF-8 字节排序；`taken_at` 为 RFC 3339 毫秒串。扫描的
   `truncated` 原样带进快照，超过 20,000 个文件或 2 GB 时不静默截断。
2. **差异只看「路径 + MD5」**：`diff_snapshot` 产出 added/modified/deleted，`touch`
   不产生变化，改一个字节一定产生变化。`03` §3.4.1 允许用 `(size, mtime_ns)` 做
   「跳过重哈希」的缓存键，但本包落盘的基线只有「路径 → MD5」（照 `11` §3.4 的
   `submit-baseline.json` 形状），没有时间戳可复用，因此每次快照都会全量重哈希；
   这是已知限制，等基线形状需要扩字段时再补缓存。
3. **基线文件**是 `state_dir/submit-baseline.json`：
   `{"baseline_at": "<RFC3339>", "files": {"<path>": "<md5>"}}`。文件不存在、JSON 损坏
   或形状不对时一律按空集处理——空集会让门禁先要求提交，方向是安全的；写入用同目录
   临时文件 + `os.replace`，失败不留下半个基线。
4. **更新只碰本次提交的文件**：`update_baseline(submitted=路径→提交时MD5, deleted=[...])`
   在旧基线上合并，未提交的条目原样保留；同一路径同时出现在两处时删除优先。两者都为空
   时直接返回原基线（时间戳不动）。提交被 rejected 时调用方不得调用本函数，基线因此
   自然不回滚。
5. **首次同步只提供判据**：`first_sync_blocked(local_version, snapshot)` 在
   `local_version is None` 且工作区非空时返回 True（§2 注 5）；它不抛
   `E_KB_UNCOMMITTED`，也不改 `sync_download` 的任何路径，门禁与下载编排归 P3-13。
6. **已知限制**：基线写入没有跨进程锁，依赖 P3-12/P3-13 的调用编排保证单写者；
   `truncated=true` 的快照可能把未扫到的文件误判为 deleted，P3-13 必须先看该标记再
   决定是否把差异当作未提交增量。

## 三十二、R3-P3 / P3-11：`kb_*` 7 个工具与零网络

### 32.1 依赖（`09` §四 白名单外，已获签字方批准 2026-11-13）

`kb_extract` 要解析 PDF/DOCX/PPTX，而标准库没有对应解析器；不引入库就只能支持
`.md/.txt/.html`，等于把 `03` §3.2.1 的支持格式清单砍掉一半。经签字方批准，只新增
下面三个**纯 Python**运行期依赖，且只允许 `kb_extract` 使用：

| 依赖 | 用途 | 为什么不能不加 | 为什么不用替代（无标准库方案） | 维护风险 |
|---|---|---|---|---|
| `pypdf>=4.0` | 读取 PDF 文本；识别加密 PDF | 标准库无 PDF 解析器 | 自写 PDF 解析要处理 xref/压缩流/加密，等于重写一个不完整的 PDF 库 | 中：纯 Python、无系统依赖；上游 API 在 4.x~7.x 有演进，读取文本的入口保持 `PdfReader.pages[].extract_text()` |
| `python-docx>=1.1` | 读取 DOCX 段落与表格单元格文本 | `docx` 是 ZIP+XML，但关系图、样式与表格结构自解析易漏内容 | 自写 OOXML 解析只能覆盖最简单文档，且会把「解析失败」伪装成「空文档」 | 低：纯 Python；上游稳定，主要风险是极端损坏文件抛异常，已统一转 `E_EXTRACT_FAILED` |
| `python-pptx>=0.6.23` | 读取 PPTX 幻灯片文本 | 同上，PPTX 的 shape/text frame 结构比 DOCX 更绕 | 自写只能按 XML 猜 text，容易把备注/占位符混进正文 | 低：纯 Python；上游稳定 |

这三个库会带入 `lxml` / `pillow` / `xlsxwriter` 等传递依赖（由 `uv.lock` 固定），
本轮**没有**在 `pyproject.toml` 里直接新增它们，也不允许业务代码直接 import。
维护风险的另一半是体积：安装包会比 R2 大；这是「支持 PDF/Office 抽取」的必然代价，
已在交付说明中注明。

### 32.2 零网络的落法

1. **物理隔离**：`kb_tools.py` 不 import 任何 WS/HTTP 客户端；唯一 import
   `urllib.request` 的函数是 `_extract_url`，且只在 `source` 以 `http://` / `https://`
   开头时进入。`kb_extract` 的本地型走 `Path.read_bytes()`，不经过该分支。
2. **`kb_status` 只读本地**：`index.db` 用 `sqlite3.connect("file:…?mode=ro", uri=True)`
   只读打开；`sync-audit.log` 只读尾部 8 KiB；**没有** `httpx` / `urllib` / center
   地址的引用。`last_sync` 只来自 `kb_sync_state` 与审计日志最后一行，缺表/缺文件时为
   `null`，不猜测中心版本。
3. **`kb_reindex` 不从网络补镜像**：输入只有 `scan_workspace()` 的本地正文与
   `MirrorStore.iter_active_files()` 的当前 active 版本；索引缺失/损坏时直接
   `KnowledgeIndex.rebuild()`（会 `DROP` 并重建 `kb_fts`），不会调用 P3-12 的下载路径。
4. **可测性**：`tests/integration/test_kb_tools.py::test_kb_021_local_tools_never_touch_the_network`
   把 `socket.socket` / `socket.create_connection` / `http.client.HTTPConnection` /
   `HTTPSConnection` 全部替换成「构造即抛 `AssertionError`」，逐个调用 6 个纯本地工具
   + `kb_extract` 本地型；任何一次触发都会让用例失败。KB-014 另有连续 5 次零命中的
   调用计数用例。

### 32.3 返回形状与字段选择

- **`kb_search`**：text 是 `{keys,rows,warnings?}`；`total/truncated/miss` 只在
  `structuredContent`。`keys` 固定五列（`path,title,tags,score,origin`），冲突事实
  不扩列，写进 `warnings`。
- **`kb_outline`**：text 是按目录分组的 Markdown；`structuredContent.dirs` 的
  `{path,files,origin}` 中 `files` 是**该目录下的文件路径列表**（不是数量），
  便于 Agent 直接拿路径去 `kb_read`。
- **`kb_read`**：text 是原文切片，frontmatter 原样保留；`returned_lines/total_lines/
  truncated` 只在 `structuredContent`，正文里不插任何分页提示。
- **`kb_backlinks`**：text 是 `{keys,rows}`；`in` 的 `from_path` 是「谁链接到我」，
  `out` 的 `from_path` 是「我链接到的目标」（解析不到时保留链接原文），`line` 为
  1 起始行号。`direction=both` 是两者并集，按 `(from_path,line,origin)` 去重。
- **`kb_status`**：单对象，含 `workspace`、`mirror`、`local_version`、`uncommitted`
  （`count/added/modified/deleted`）、`index`、`images`（`broken` 与
  `docs_with_broken_images`）、`last_sync`、`warnings`；**不含** `center_latest` /
  `center_version`。`uncommitted` 与 P3-10 的 `take_snapshot + diff_snapshot` 同源。
- **`kb_extract`**：text 是 Markdown；`structuredContent` 只放 `source_type/bytes/
  truncated`。`bytes` 是**截断前**的输出 UTF-8 字节数，便于判断是否被 64 KiB 上限截断。
- **`kb_reindex`**：`{status,version,markdown_files,links,index_schema}`；另带
  `documents` 作为本次重建的文档总数（内部诊断字段，不扩任何错误码/配置键）。
  不接 `version` 参数；方法签名没有该参数，调用方传了会在 Python 层直接失败。

### 32.4 `kb_extract` 的错误细分

| 场景 | 码 | `details.reason` |
|---|---|---|
| 扩展名不在 `.md/.txt/.html/.htm/.pdf/.docx/.pptx` | `E_EXTRACT_UNSUPPORTED` | 无（带 `extension`） |
| 非 http/https 的 URL scheme | `E_EXTRACT_UNSUPPORTED` | `scheme` |
| 本地文件不存在 | `E_EXTRACT_FAILED` | `not_found` |
| 本地文件 > 20 MiB | `E_PAYLOAD_TOO_LARGE` | `file_size` |
| URL 响应 > 10 MiB | `E_PAYLOAD_TOO_LARGE` | `file_size` |
| 加密 PDF | `E_EXTRACT_FAILED` | `encrypted` |
| 损坏/解析异常 | `E_EXTRACT_FAILED` | `parse_failed` |
| 非 UTF-8 文本 | `E_EXTRACT_FAILED` | `decode` |
| URL 4xx/5xx | `E_EXTRACT_FAILED` | `http_status` |
| URL 连接/读取超时 | `E_EXTRACT_FAILED` | `timeout` |
| 其他抓取失败 | `E_EXTRACT_FAILED` | `fetch_failed` |
| URL `content-type` 不是 HTML/PDF | `E_EXTRACT_FAILED` | `content_type` |

URL 抓取使用 `urllib.request`（标准库），超时 10 s、读取上限 10 MiB；只接受
`text/html`、`application/xhtml+xml`、`application/pdf`，其余在解析前拒绝。
HTML 转换只保留标题/段落/列表的纯文本结构，不还原表格、不提取图片；PDF/Office 识别
不出的内容按空文本返回，不静默截断文件内容（输出截断有 `truncated` 标记）。

### 32.5 已知限制

1. **MCP 框架对未知参数的宽容**：`mcp` 1.x 的参数模型 `extra=ignore`，因此从 MCP
   层给 `kb_reindex` 传 `version` 会被框架忽略，而不是返回 `E_INVALID_PARAMS`；
   `KbTools.kb_reindex` 本身没有该参数，直接调用/未来换传输层会立即失败。要把它变成
   协议级拒绝，需要给 MCP 框架加 `extra=forbid` 或自定义工具注册，属于工具框架改造，
   本轮不做（不改 `specs/`、不新增协议字段）。
2. **`kb_extract` 的本地路径按进程 CWD 解析**（`Path(source).expanduser()`），不是
   KB 工作区相对路径；这是与 `kb_read` 不同的语义，因为它的输入是「外部待导入文件」，
   通常不在工作区内。
3. **`kb_status.last_sync.audit`** 的形状由 `sync-audit.log` 的实际写入方决定：P3-12
   尚未实现，当前读取器对 JSON 行原样透传、对纯文本行包成 `{"line": …}`；P3-12 落地后
   应以它的写入口径为准复核。
4. **图片断链只解析 Markdown/HTML 相对引用**；外链、`data:`、绝对路径忽略，与
   `03` §3.2 的「相对路径」口径一致。符号链接逃逸按 `ensure_within_root` 视为无法解析。

## 三十三、R3-P3 / P3-12、P3-13：`sync_*` 5 个工具与下载门禁

### 33.1 接线与新增文件

| 文件 | 改动 |
|---|---|
| `src/coglink/client/sync_tools.py` | 新增 `SyncTools`：5 个工具、HTTP 出口、门禁、`discard_uncommitted` 审计 |
| `src/coglink/kb/sync_state.py` | 新增 `kb_sync_state` 的读写（`read_sync_state` / `write_sync_state` / `set_pending_report`） |
| `src/coglink/client/mcp_server.py` | `build_server` 增挂 5 个 `sync_*`，工具面 17 个 |
| `src/coglink/client/runtime.py` | 运行时持有 `sync_tools`，`close()` 一并释放 HTTP 客户端 |
| `src/coglink/client/__main__.py` | 把 `runtime.sync_tools` 传给 `build_server` |
| `src/coglink/client/tool_results.py` | `tool_error` 增加可选 `details`（仍是同一个统一错误对象） |
| `src/coglink/center/knowledge/submission.py` | 列表响应增加全局 `pending_total`；修正游标指向（见 33.4） |

`sync_*` 使用独立 `httpx.AsyncClient`，与 `ljb_*` 的 WS、`kb_*` 的本地文件系统
互不复用。`kb_*` 没有任何一个方法调用 `SyncTools`，`sync_*` 也不读索引做检索。

### 33.2 返回形状

- **`sync_status`**：`{node_id,local_version,applied_version,center_latest,
  update_available,uncommitted,can_download,blocked_reason,last_sync,pending_report,
  warnings}`。`uncommitted` 与 `kb_status` 的计数同源（`take_snapshot` +
  `diff_snapshot`），但这里额外给路径样本与 `baseline_at`。
- **`sync_submit`**：直接透传 `11` §6.3 回执（`submission_id/node_id/base_version/
  status/summary/file_count/files/duplicates`），不含正文/base64；成功后写
  `submit-baseline.json`，只合并本次涉及路径。
- **`sync_download`**：`{version,from_version,mode,changed_files,manifest_md5,
  applied,discarded}`；另给 `already_latest` 布尔，区分「真的下载并切换」与
  「本地已最新、未落字节」。`discarded` 为 `null` 或 `{count,paths_sample}`。
- **`sync_list_submissions`**：`{items,next_cursor,pending_total}`；`items` 是中心端
  `submissions` 的同一份元数据，作用域固定 self。
- **`sync_get_submission`**：中心端提交详情 + `diff` 数组 + `truncated`。每个 diff
  项是 `{path,action,bytes,md5,text,truncated}`；`text` 来自本地工作区与受管镜像的
  unified diff，不新增任何取正文的 center 路由。

### 33.3 决策字段与门禁

`blocked_reason` 的优先级按 `specs/R3-P3.md` §2 注 4 写死：

1. center 不可达 → `center_unreachable`（`center_latest=null`、
   `update_available=null`、warning 带 `E_KB_SYNC_UNAVAILABLE`，工具**不失败**）；
2. 有未提交增量 → `uncommitted_changes`；
3. 本地版本等于 center 最新 → `already_latest`；
4. 否则 `null`，`can_download=true`。

`sync_download` 的**执行**顺序按 `03` §3.4.1：先算增量并挡 `E_KB_UNCOMMITTED`
（首次同步工作区非空也走这条，且即使给了 `discard_uncommitted` 也不放行，见 §2 注 5），
再判 center 可达、目标版本、是否已最新。`E_KB_UNCOMMITTED.details` 给
`count/added/modified/deleted/paths_sample/baseline_at/truncated`，各路径列表最多 50 条，
`paths_sample` 最多 20 条。

`discard_uncommitted=true` 必须同时给 1..200 字的 `discard_reason`；反向也拒绝
（只给 reason 不给 flag）。放弃在**下载成功之后**才落基线并写
`state_dir/sync-audit.log`，每行含时间、理由、文件清单与各自 MD5；下载失败时既不放弃
也不留痕。`applied` 上报失败只把 `kb_sync_state.pending_report` 置 1，补报只发生在
下一次 `sync_download` 入口，`sync_status` 只展示、不补报。

### 33.4 两处契约外的必要修补

1. **全局 `pending_total`**：`sync_list_submissions` 要求「另给一个全局 pending 计数」，
   而 `GET /api/v1/kb/submissions` 原先只回当前页。给同一响应增加 `pending_total`
   字段（不新增路由、不新增错误码），它只统计 `status='pending'` 的行数，不泄露正文。
2. **游标指向修正**：原实现把 `next_cursor` 设为「下一页的第一条」，而查询条件是
   「早于游标」，下一页会把这条本身排除，固定丢一条边界记录。改为指向**本页最后一条**；
   `sync_list_submissions` 的分页用例覆盖了 `limit=2` 的三条记录场景。

### 33.5 已知限制

1. **`sync_get_submission` 的 diff 来自本地**：中心端没有「取提交正文」的路由（R3 不
   新增），因此 add/modify 的 after 取工作区、modify/delete 的 before 取当前受管镜像。
   文件在提交后被删除或改名时只能给空 diff（元数据仍完整），不猜内容。
2. **首次同步的基线是空集**：下载成功后基线仍为空，之后新建的文件会被算成 `added`
   而不是 `modified`；这是 `03` §3.4.1「基线只由 `sync_submit` 更新」的直接结果，
   KB-022 的造数因此先提交一次再修改文件。
3. **`discard_uncommitted` 的审计是追加写**，没有跨进程锁；同一 local-client 的
   `sync_submit` / `sync_download` 由进程内 `asyncio.Lock` 串行化，多进程同时操作
   同一 `state_dir` 不在本轮保证范围内。
4. **`sync_download` 的索引重建是「切换镜像后全量重建」**，不是与镜像同一事务的
   原子切换；镜像本身仍由 `MirrorStore` 的暂存 + rename 保证原子。重建失败不回滚镜像，
   下次 `kb_reindex` 会重建。

## 三十四、R4-P4 / P4-03、P4-04：任务页面与 Admin KB API

### 34.1 P4-03 任务列表/详情页

1. **页面入口不进 `routes.py`**（`specs/R4-P4.md` 注 2）：`GET /admin` 302 到
   `/admin/tasks`，另有 `GET /admin/tasks` 与 `GET /admin/tasks/{task_id}` 两条渲染路由。
   页面路径常量只出现在 `center/admin/pages.py` 与测试里。
2. **数据只从 Admin API 拿**：页面模块不含 SQL、不 import 数据库层；每次取数通过
   `httpx.ASGITransport` 对同进程的 `/api/v1/admin/tasks*` 发一次真实 ASGI 请求，并写
   一行 `管理页面取数` 日志（`path` / `status`）。ADMIN-010 的两条证据因此都可复现：
   源码 grep 无数据库痕迹，请求日志只出现 `/api/v1/admin/*`。
3. **没有模板引擎、没有新依赖**：HTML 全手写；唯一的动态插值出口是 `_e()`，
   内部 `html.escape(..., quote=True)`。任务 `action` / `device_id` 等自由文本一律转义
   （SEC-008）。
4. **未知结果页**：`status` 为 `timeout_unknown` / `timeout_not_started` 或
   `outcome=unknown` 时显示「命令可能已执行」，不渲染任何操作按钮；页面与代码里都不出现
   「重试」，也不存在 `/retry` 路由（ADMIN-007）。
5. **页面不展示自由文本正文**：详情只显示结构化字段、错误 `code` / `retryable`、
   输出摘要（`md5` / `size`）与事件类型；不把 `hint`、错误 `message`、任务输出正文
   拼进 HTML，既减少敏感信息面，也避免任意文本里出现「重试」字样。

### 34.2 P4-04 Admin KB API 的 19 条路由

19 条全部来自 `protocol.routes._ADMIN_KB_ROUTES`，本批只把字面量提成命名常量，路径与
方法未增删：

| 类别 | 方法与路径 |
|---|---|
| 版本 | `GET /api/v1/admin/kb/releases`、`GET .../releases/{version}`、`GET .../releases/{version}/diff?from=`、`POST .../releases` |
| 文档 | `GET .../documents?version=`、`GET .../documents/{path:path}?version=`、`GET .../search?q=&scope=` |
| 草稿 | `GET .../draft`、`GET / PUT / DELETE .../draft/files/{path:path}` |
| 提交 | `GET .../submissions`、`GET .../submissions/{id}`、`POST .../submissions/{id}/review`、`POST .../submissions/{id}/apply-to-draft` |
| 节点 | `GET .../nodes`、`POST .../nodes`、`GET .../nodes/{node_id}`、`DELETE .../nodes/{node_id}` |

**角色矩阵**（注 9，服务端判定；403 由 `AdminGate` 先写审计再抛）：

| 操作 | viewer | operator | admin |
|---|---|---|---|
| releases / documents / search / submissions / nodes 只读 | 200 | 200 | 200 |
| `GET draft` / `GET draft/files` | 403 | 200 | 200 |
| `PUT / DELETE draft/files`（改草稿） | 403 | 403 | 200 |
| `POST releases`（发布） | 403 | **403** | 201 |
| `review` / `apply-to-draft` | 403 | 200 | 200 |
| `POST / DELETE nodes` | 403 | 403 | 201 / 200 |

**实现取舍**：

1. **业务全部委托 R3 服务**：版本/草稿/提交/分发沿用 `ReleaseService`、
   `DraftService`、`SubmissionService`、`NodeSyncService`；管理面只新增聚合读
   （版本列表、文档列表、跨节点提交列表、节点列表）与节点身份管理。
2. **发布幂等**：`POST releases` 支持 `Idempotency-Key`，复用 `admin_idempotency`；
   同键同体重放首次响应，同键不同体返回 `E_IDEMPOTENCY_CONFLICT`。
3. **审计**：写操作成功与业务失败都写 `admin_audit`，动作名为
   `admin.kb.draft.put|delete`、`admin.kb.release`、`admin.kb.submission.review|apply`、
   `admin.kb.node.create|disable`；`detail_json` 至少含 `reason`、`target`、
   `source_ip`、`request_id`，发布额外记 `version`、`summary`、`file_count`。
   审计不写草稿正文、不写 `client_token`。
4. **建节点双 id 一致**（R3 401 的根因）：`POST /nodes` 只生成**一个** `node_id`，
   先写 `forward.principal(role='client', entity_id=node_id)`，再写
   `knowledge.kb_node(node_id=node_id)`；两个库没有共享事务，knowledge 写失败时把刚写
   的 principal **删除**作补偿（见 §三十五）。明文 `client_token` 只在 201 响应里出现一次，
   `principal.secret_hash` 存 argon2id 加盐哈希。
5. **禁用节点**：`DELETE /nodes/{node_id}` 同时置 `principal.enabled=0` 与
   `kb_node.enabled=0`，并断开该节点现有 WS 连接；任一库写失败时恢复 forward 侧。
6. **读接口边界**：`documents` 默认取最新发布版本；`search` 的 `scope=release|draft`
   只返回路径、命中次数与片段，不返回整篇正文；`submissions` 默认 `status=pending`
   （`04` §7.3），`pending_total` 照 R3 口径统计全局 pending 数。
7. **脱敏/转义位置**：Admin KB 响应不回显任何 secret/hash；节点列表与详情不查询
   `secret_hash`；审计出口走 `AdminAudit.record` 的 `sanitize`（按名 + 按值）；
   页面出口走 `pages._e()` 的 `html.escape`。

### 34.3 R3 §4.3 承接项，已复跑

`specs/R3-P3.md` §4.1 登记的三组「HTTP 契约面留 P4」，本轮用真 HTTP 复跑，判据沿用
R3 §2 原文；用例在 `tests/contract/test_admin_kb_r3_debts.py`：

| R3 判据 | 本轮 HTTP 用例 | 结果 |
|---|---|---|
| KB-001 | `test_kb_001_http_first_release_has_complete_manifest` | 通过 |
| KB-002 | `test_kb_002_http_continuous_releases_do_not_skip_or_reuse` | 通过 |
| KB-004 / PUB-002 | `test_kb_004_and_pub_002_http_failed_release_leaves_no_partial_version` | 通过 |
| KB-005 | `test_kb_005_http_base_conflict` | 通过 |
| PUB-001 | `test_pub_001_http_publish_creates_version_and_clears_draft` | 通过 |
| PUB-003 | `test_pub_003_http_publish_is_a_consistent_snapshot` | 通过 |
| SUB-004 | `test_sub_004_http_pending_cannot_be_applied` | 通过 |
| SUB-005 | `test_sub_005_http_accepted_cannot_be_rejected` | 通过 |
| SUB-006 | `test_sub_006_http_overlong_review_comment_is_rejected` | 通过 |
| SUB-007 | `test_sub_007_http_stale_draft_revision_conflicts` | 通过 |
| SUB-008 后半句 | `test_sub_008_publish_only_via_admin_release` | 通过 |
| P3-06 HTTP 面 | `test_p3_06_admin_nodes_http_face`、`test_p3_06_admin_nodes_hides_token` | 通过 |

- **SUB-008**：`POST /api/v1/admin/kb/releases` 存在且可发布；`POST /api/v1/kb/publish`
  与任何其它 `publish` 路由都不存在。
- **P3-06**：先用节点自己的 `client_token` 走 `current → bundle → applied`，再从
  `GET /api/v1/admin/kb/nodes` 读到同一个 `applied_version`，证明管理面看到的是真实
  下载/applied 链的结果，不是另算一份。

### 34.4 本批验收映射与测试输出

| 验收项 | 用例 |
|---|---|
| ADMIN-003 | `test_admin_kb_api.py::test_admin_003_operator_cannot_publish` |
| ADMIN-004 | `test_admin_kb_api.py::test_admin_004_admin_publish_succeeds_and_audits` |
| ADMIN-007 | `test_admin_pages.py::test_admin_007_unknown_task_is_marked_without_retry` |
| ADMIN-010 | `test_admin_pages.py::test_admin_010_page_module_has_no_database_access`、`test_admin_010_data_requests_only_hit_admin_api` |
| ADMIN-012 | `test_admin_kb_api.py::test_admin_012_review_draft_publish_closed_loop` |
| SEC-008（页面） | `test_admin_pages.py::test_sec_008_task_fields_are_escaped` |

统一环境：`TMPDIR=$PWD/.review-tmp/r4 .venv/bin/python -m pytest -q ...`。
本批三个文件的输出：`28 passed in 36.54s`；全量回归：`1409 passed, 3 warnings in 593.23s`。
`ruff check .` / `ruff format --check .` / `mypy src` 均全绿（`Success: no issues found in
84 source files`）。

## 三十五、R4-P4 / P4-06 修复：审计与业务写同一事务（S5）

注 10 要求「审计与业务写同一事务，业务成功审计失败则整体回滚」。修复前的
`AdminAudit.record()` 自己走一条 admin 写事务，调用点都在业务事务提交之后；审计失败时
业务已经落库。修复后的口径如下。

1. **同库路径用 `record(conn=...)`**：`AdminAudit.record()` 新增可选 `conn`，传入时
   委托给已有的同步 `insert()`，由调用方的业务事务负责提交/回滚。登录失败、登出、
   token 创建/吊销本来就走 `AdminAudit.insert(conn, ...)`，本次未改。
2. **跨库路径用「提交前审计」**：`SingleWriter.transaction(work, before_commit=...)`
   把业务语句执行完、事务仍打开时 `await` 审计钩子（审计库是另一个文件，不能放进同一个
   SQLite 事务）。钩子抛错即回滚业务事务，因此「业务成功、审计失败」不会发生。
   钩子执行期间消费者不取下一个作业，连接上的事务边界不会被插队。覆盖的调用点：
   `admin/kb.py` 的发布、审核、apply-to-draft、草稿文件增删、节点禁用；
   `admin/identity.py` 的 reset / restore / purge；`admin/api.py` 的任务取消。
   `delete_node` 的 `ws_disconnected` 在审计钩子内求值，以满足 detail 的既有字段。
3. **`close_connection` 没有数据库事务**：它的业务写是进程内连接表，审计仍在关闭后
   落库；这条路径不存在「业务已提交」的库状态。
4. **跨库限制（create_node / delete_node）**：forward 与 knowledge 是两个库文件，
   无法共享事务。审计绑定在**最后一笔**业务写（knowledge）的事务里，因此成功审计
   一定对应最终状态已提交；若 knowledge 失败，再补偿删除/恢复 forward 侧（create_node
   删除刚插入的 principal，delete_node 把 principal 重新置 `enabled=1`），并写一条
   `result=error` 审计。仍有一个窗口：forward 已提交、knowledge 尚未提交时进程崩溃，
   会留下一条孤立 principal；这是跨库写无法消除的限制。
5. **审计先于业务 COMMIT 落库**：两个库文件之间做不到原子两阶段提交，所以极端情况下
   （审计已提交、业务 COMMIT 失败）可能留下一条 `result=ok` 的审计而没有对应业务行。
   本次只解决注 10 明确要求的反方向（审计失败 → 业务回滚），该窗口记在此处备查。
6. **回归用例**：`test_admin_kb_api.py::test_publish_rolls_back_business_when_audit_fails`
   与 `test_admin_identity.py::test_reset_rolls_back_business_when_audit_fails`：
   注入 `AdminAudit.record` 异常后，分别断言 knowledge 的版本/草稿与 forward 的设备状态
   没有变化。

## 八、R4 create-user 补位

- **已实现**：`coglink-center create-user --username <name> --role viewer|operator|admin`。
  口令交互不回显；非交互（无 tty）或 `--password-stdin` 从 stdin 读取；强度校验复用
  `src/coglink/common/credentials.py` 的 `validate_admin_password`；重复用户名明确报错并返回
  非 0；成功仅输出 `user_id` 与 `role`；落审计 `actor_type=cli`、`action=create_user`、
  `target=username`（CLI 写审计使用 `actor_type='system'`、`actor_id='coglink-center'`，不扩展冻结枚举）。
- **未实现（R5 补）**：`create-client-token` / `create-enroll-token` 属部署链路（P5-08），
  R4 不留半成品。

## 三十六、R5-P5-PKG-01：资源定位与 `migrations/` 入包

1. **统一入口**：`common/resources.py::resource_root()` 按「`COGLINK_RESOURCE_ROOT` →
   `sys._MEIPASS` → 包内 `coglink/migrations` → 仓库 `parents[3]`」四级返回资源根；
   `default_migrations_dir()` 只做 `resource_root() / "migrations" / <db>`，center 三库与
   client 两库共用同一份判定。
2. **不改源码布局，构建期映射**：`migrations/` 的源目录仍在仓库根。`pyproject.toml` 的
   `[tool.hatch.build.targets.wheel.force-include]` 把 `migrations` 映射到
   `coglink/migrations`。理由：移动目录会改写既有测试夹具与开发路径，收益只是目录好看；
   hatch 的 `force-include` 已能保证 wheel 内布局，且 `python -m` 直接从源码树运行时仍走
   第四级回退，开发体验不变。
3. **验证**：wheel 产物内实际存在 `coglink/migrations/<五个库>/...`；把 wheel 装到临时
   目录后从该目录导入，`resource_root()` 命中包内资源，`Database(...).migrate()` 返回
   `schema_version=2`（`center_admin`），不依赖仓库位置。

## 三十七、R5-P5-PKG-03/04：edge / client 的 onefile 产物

1. **依赖变化（注 5 登记的例外）**：`pyinstaller>=6.22.3` 只进
   `[dependency-groups].dev`，不进 `[project].dependencies`。理由是它只在
   `tools/build.py` 里被调用（构建期），运行时不 import。`09` §四「仅 edge 用
   PyInstaller」的例外按 `R5-P5.md` 注 5 扩大为 **edge + client**：client 要交付
   一个不要求目标机装 Python 的可执行文件，与 edge 是同一个交付形态。
2. **构建口径**：两个 target 都用 `--onefile`，`--add-data migrations:migrations`
   把仓库根的五个迁移库带到解包根；`common/resources.py` 的四态判定未改，打包形态
   自然命中第二优先级 `sys._MEIPASS`。
3. **可重复性**：同一 commit 产出同名文件与同一份 `dist/manifest.json`，但 onefile
   的字节不承诺一致（自解压头与 C 扩展的构建期信息），因此清单固定写
   `reproducible: false`（`R5-P5.md` §3、`12` §9.7）。
4. **验证**：打包后 `coglink-edge enroll` 对假 center 成功并写出 0600 的
   `device.json`；`coglink-client mcp` 真启动并列出 17 个工具，启动期
   `tasks.db` 迁移成功（证明 `resource_root()` 命中的是 `_MEIPASS/migrations`）；
   `ldd` 无 `libpython3.12`；两个产物对 `device_secret` / `client_token` 与测试
   secret 值均 0 命中。


## 三十八、R5-P5-PKG-07/09/10：安装器、清单三件套与安装落点

1. **前缀口径**：root 用 `/opt/coglink-<kind>`，非 root 用
   `~/.local/lib/coglink-<kind>`（`R5-P5.md` §1 / PKG-005 要求无 root 可用）。
   `12` §4.4 的 `user_prefix` 原写 `~/.local/opt/...`，本批按已签规格取
   `~/.local/lib/...`；`install.json` 同步登记这个值。安装时另在
   `~/.local/bin/coglink-<kind>` 建软链接，让「装完就能敲命令」成立。
2. **配置落点**：edge 的 root 口径严格按 `12` §4.4——配置
   `/etc/coglink-edge/edge.yaml`、state `/var/lib/coglink-edge`。非 root 不能写
   `/etc`，因此回退到 `~/.config/coglink-edge/edge.yaml` 与
   `~/.local/state/coglink-edge`；回执里的 `config` / `state_dir` 给的是**实际**
   路径，不假装写进了 `/etc`。client 始终是 `~/.config/coglink/client.yaml`。
3. **包内布局 = 安装后布局**：`bin/`、`config/`、三件套、`install.sh` 原样复制到
   `$prefix`，这样 `checksums.txt` 里的相对路径在包目录与安装目录下都能直接校验，
   `--verify` 不需要第二套路径映射。
4. **三件套的职责边界**：`checksums.txt` 覆盖 payload（二进制、安装器、配置样例、
   `install.json`）；`manifest.json` 的文件清单 = payload + `checksums.txt`，不含
   自身（自哈希不可解）；zip 内文件 = `manifest.json` + 清单文件，因此「解压后
   文件集合 == manifest.json + 其 files」可机械比对。摘要只用 MD5（`12` §9.6）。
5. **`install.json` 的 `error_codes`**：按 `R5-P5.md` 的要求，每一项是
   `{next_action, message}`，`next_action` 只能取 `12` §4.3 的五个枚举值；
   生成时断言，越界直接构建失败。
6. **本批不做 A/B 布局与回滚**：`12` §4.5 的 `versions/<ver>/` + `current` 软链、
   `--rollback` / `--uninstall` 不在本批范围（规格 §3 与评审建议 S-2），
   `install.json` 的 `rollback` / `uninstall` 记 `null`，回执
   `rollback_available: false`，不提供假入口。
7. **服务**：默认只在 root + 有 `systemctl` 时写 unit 并 enable；否则装文件并在
   回执 `warnings` / `next_steps` 里给出手动动作。`--no-service` 永远不写 unit。
8. **不自动 enroll**：本批安装器只负责「装文件 + 配置 + 校验」，不读取也不索取
   任何令牌；回执 `enroll.attempted=false`。自动注册与内置令牌属后续批次。
9. **edge 默认配置路径**：`/etc/coglink-edge/edge.yaml`；旧路径
   `/etc/coglink-agent/config.yaml` 仅在「旧存在且新不存在」时读取，并在 stderr
   打 `DEPRECATED` 警告，不静默回退。


## 三十九、R5-P5-PKG-04/09：client 的 MCP 条目合并与 admin 包

1. **MCP 合并只改 `mcpServers.coglink` 一段文本**：先用 `json.loads` / `tomllib`
   校验，再用只识别对象成员位置的小扫描器替换该值的字节区间；不重新序列化整个
   文件，因此其它条目的缩进、键顺序与写法逐字节保留（MCPI-001）。替换后再解析一次
   自检，解析失败或顶层键变化即拒绝（MCPI-002，原文件不动、非零退出）。
2. **分派表**（`12` §7.1 / §7.3）：WorkBuddy → `~/.workbuddy/mcp.json`、
   Claude Code → `~/.claude.json`、Claude Desktop →
   `~/.config/Claude/claude_desktop_config.json`、Cursor → `~/.cursor/mcp.json`、
   Codex CLI → `~/.codex/config.toml`（TOML）、Pi Agent → `~/.pi/agent/mcp.json`
   （`timeout=3600` 秒 + `exposure=direct`）、TRAE Work → `~/.trae/mcp.json`
   （只合并不存在的全局文件绝不创建，改出 `trae-work.snippet.json`）。显式
   `--mcp-target` / `--mcp-config` 优先；`COGLINK_MCP_CONFIG` 次之；都没有则探测
   已存在的文件。一个都没探测到或目录不在表里：只写
   `<prefix>/share/coglink/mcp/`，`targets.kind=snippet`，回执给手动路径（MCPI-004/005）。
3. **`command` 不含空格**：安装前缀含空格（如用户名 `zhang san`）时，在
   `/opt/coglink/bin` 或 `/tmp/coglink-<uid>-<hash>/bin` 建无空格软链接，把软链接
   写进 `command`，并在 `next_actions` / `warnings` 说明（MCPI-006）。绝不加引号。
4. **`next_actions` 永远含「去 Settings > MCP 打开开关」**（MCPI-007）；TRAE 另给
   「Settings > MCP > Add > Create Manually → 粘贴 → Confirm」三步。
5. **`coglink-client init --token-file`**：唯一写 `client_token` 的入口。读文件后写入
   `~/.config/coglink/client.yaml`（`token_store=inline`、0600、原子替换），成功后
   删除临时文件；`--token <明文>` 直接拒绝且错误信息不回显值。配置文件不存在时从
   包内 `config/client.example.yaml` 生成。
6. **admin 包**（`12` §6）：`ops/packaging/admin/` 是纯内容树——`skills/coglink-admin/SKILL.md`
   （frontmatter 带 `name`）、`skills/_shared/sync-flow.md`、`connect/coglink-admin.json`
   （API base + 凭据引用，无 `mcpServers`）、`connect/targets.json`、`openapi/`、
   `prompts/`、README/INSTALL。没有二进制、没有 `mcp/`、没有 MCP 子命令。
7. **统一安装器**：同一份 `install.sh` 按 `install.json.kind` 分派。admin 的默认
   前缀 root 为 `/opt/coglink-admin`、普通用户为 `~/.local/share/coglink/admin`；
   `--check` / `--verify` / 清单三件套与其它包同口径。
8. **包内模板**：client 包带 `mcp/` 片段模板（`coglink.mcp.json` / `.toml` /
   `trae-work.snippet.json` / `targets.json`）；安装时由 `install-mcp` 用真实
   绝对路径重写 `share/coglink/mcp/` 下的片段。


## 四十、R5 打包（P5-PKG-08）

### 40.1 产物清单

`tools/build.py` 当前产出的交付物（字节数与 sha256 按本机这次构建的实际文件）：

| 文件 | 字节 | sha256 |
|---|---:|---|
| `dist/coglink-edge` | 40,924,528 | `ec249c2237e3c8c8ab45743f032fc5b1187f45b35d1620d6e56c7ed2e042f563` |
| `dist/coglink-client` | 51,109,176 | `b79aa792bceb7de2a535e7770436e84da6c01bb06701475c3edf410dfca6fc2d` |
| `dist/coglink-edge-1.0.0-linux-x86_64.zip` | 40,493,319 | `22fcdae8cad304c0394d8776999e576b1aef019a1be5b72eff6ccd5416f3f192` |
| `dist/coglink-client-1.0.0-linux-x86_64.zip` | 50,593,676 | `90f74e6f2430dbeede50c590a015685d8cf1591981c454aa36992692631db668` |
| `dist/coglink-admin-1.0.0.zip` | 11,337 | `7fd14b107ac59fa7fac7ce2b2c1437ae849ede79dda811f7959f8e5098dce4d6` |

每个 zip 另有同名 `.zip.md5`（MD5 是 `12` §9.6 要求的包内摘要；sha256 只用于本表
标识构建产物）。`coglink-admin` 是纯 Skill + HTTP 连接配置目录包，没有二进制；
`coglink-edge` / `coglink-client` 是 PyInstaller onefile 可执行文件。

### 40.2 构建与验证命令

```sh
# 完整构建：两个 onefile 产物 + 三个包的组装、zip 与 .zip.md5
.venv/bin/python tools/build.py

# 只打某一侧 / 复用 dist 里已有的二进制重新组装
.venv/bin/python tools/build.py --only edge
.venv/bin/python tools/build.py --assemble-only

# P5-PKG-08：对 dist/ 已有产物做真解压、真安装、真注册验证
.venv/bin/python tools/verify_packages.py
.venv/bin/python tools/verify_packages.py --only edge --only client
.venv/bin/python tools/verify_packages.py --json dist/verify-report.json
```

验证脚本默认在临时目录自起一个真 center（签发 enroll token 后停掉），不依赖
`172.17.0.1:8080`；也可以 `--center <base> --center-config <path>` 复用已运行的
center（两者必须指向同一个数据库）。JSON 报告默认写 `dist/verify-report.json`，
stdout 同时打印按包分组的可读摘要；任一检查失败进程退出码为 1。

### 40.3 已知限制

1. **onefile 不可重复构建**：同一 commit 只保证文件名与 `manifest.json` 清单同源，
   不保证二进制字节一致（PyInstaller 自解压头、C 扩展构建期信息）；包内
   `manifest.json` 固定写 `reproducible: false`（`R5-P5.md` §3、`12` §9.7）。
2. **center 镜像需要 docker**：`ops/packaging/center/Dockerfile` + `compose.yaml`
   已产出，但本机无 docker/podman，`docker build` 未执行，镜像构建记「未验证」；
   center 的服务行为用同一份源码在本机真跑来验证。
3. **systemd 不做注册与自启**：本机无 systemd，安装器一律走 `--no-service`，
   只装文件与配置；AGT-008 的「服务照装」分句登记为环境缺口（`R5-P5.md` 注 8）。
4. **admin 包无代码、无 MCP**：只有 Skill、连接配置样例、OpenAPI 与提示词；
   `--version` 对它不适用，验证脚本明确跳过并记为通过。
5. **验证脚本不替代真机验收**：Windows/macOS/ARM64、glibc 2.17、无 Python 目标机、
   真断电与 500 台在线压测仍需真机或专门环境。

## 四十一、R6-05：任务列表排序索引

1. **迁移文件**：`migrations/center_forward/0003_p6_task_index.sql`，只新增
   `idx_task_created_at ON task(created_at DESC, task_id DESC)`，与
   `TaskAudit.list_tasks` 的 `ORDER BY created_at DESC, task_id DESC` 同向。
   0001 的表定义、既有索引与数据都不改。
2. **幂等**：索引使用 `CREATE INDEX IF NOT EXISTS`；迁移器只应用 `version > current`
   的脚本，重复启动不会重复建索引。`tests/integration/test_migrations.py::test_db_002`
   连续三次 `migrate()` 断言表/索引无重复。
3. **回滚**：本迁移只加索引，回滚不需要改数据，执行
   `DROP INDEX IF EXISTS idx_task_created_at;` 并把 `schema_meta.schema_version`
   回退到 `2` 即可。降级后查询仍能返回正确结果，只是重新回到
   `SCAN task` + 临时 B-Tree 排序。
4. **验证**：`tests/performance/test_perf.py::test_perf_006` 断言
   `EXPLAIN QUERY PLAN` 不含 `SCAN task` 且包含 `USING INDEX`。

## 四十二、R10 决策：缺省路由的适用范围

1. **范围。** `ljb_call` 缺省 `target` 时的两条规则——「只放行 GET」与「无会话回落
   本机」——**只对 `crip_call` / `crip_scan` 生效**。其它 action（`tcp_probe` /
   `exec` / `ssh_exec` / `http_request`）完全沿用原有语义：无会话即
   `E_TASK_NOT_STARTED`，不会落到本机；显式 `target=edge` / `target=client` 对所有
   action 保持原样（edge 无会话报错不回落，client 本机执行）。
2. **与 `03` §2.5 的关系。** 这是**范围澄清**，不是例外：`03` §2.5「不提供自动落到
   本机」约束的是 `ljb_connect`（不得自动创建本机会话），并不约束 `ljb_call` 的路由；
   本机路由仍要求内核已接线，未接线时 `run_local` 返回 `E_TASK_NOT_STARTED`，不会
   假装本机已执行。
3. **待办。** 下一轮把上述澄清补进 `docs/refactor/03-工具契约.md` §2.5；本次不改，
   因为 `docs/refactor/` 在本轮为禁区。
