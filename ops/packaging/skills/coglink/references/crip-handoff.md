# CogLink 调用 CRIP 前的按需加载

> 本文件只说明“何时加载、按什么顺序加载、加载失败怎么办”。
> CRIP 的路径、字段、枚举与 playbook 一律以 crip Skill 自己的文档为准；
> 本文件不复制任何字段表，也不另立第二份口径。

## 何时触发

在 coglink 四步流程里，只要出现以下任一情况，就在第一次 `crip_scan` / `crip_call` 前走本门禁：

- 需要执行 `crip_scan` 或 `crip_call`；
- 需要登录客户平台，或操作平台摄像头、任务、阈值、告警；
- 需要判断平台写入是否生效（引擎二次验证）。

纯 CRIP 请求仍应直接走 `/crip`，不要用 coglink 绕行；只有任务同时跨查库、远程或沉淀时，
才由 coglink 编排并按需加载 crip。

## 加载顺序

1. 首选宿主 skill loader：`skill(name="crip")`；能加载就只依赖它。
2. 无 loader 时读 crip 入口：相对 coglink Skill 根目录 `../crip/SKILL.md`
   （从本文件出发是 `../../crip/SKILL.md`）。
3. 只有当前任务需要路径/字段时，再读 crip 的 `references/fields.md`
   （从本文件出发是 `../../crip/references/fields.md`）。
4. `playbooks.md` / `scenarios.md` / `troubleshooting.md` 只在对应写操作、场景分诊或排障时
   按需补读。

不要默认加载 crip 全部 references；不要复制字段表、端点清单或 playbook 到 coglink。

## 加载失败

loader 不可用且文件也读不到时，停止所有 CRIP 动作，告诉用户改用 `/crip`。
不得凭记忆猜 CRIP 路径、字段、枚举或确认参数，不得用 `http_request` 绕过平台登录态。

## 必须保留的 crip 不变量

- **通道分层**：平台业务只走 `crip_scan` / `crip_call`；宿主机、容器、端口与引擎指标走
  宿主通道 action。不得用 `http_request` / `curl` 绕过登录态直打平台业务接口。
- **R0/R1/R2**：R0 只读；R1 可逆写带 `confirmed=true`；R2 不可逆写先取 `plan`、
  向用户念 `impact`，确认后带 `confirm_token` 执行。
- **确认**：写操作按 crip 的档位要求带 `confirmed` / `confirm_token`，不得跳过用户确认。
- **执行位置**：汇报必须回显 `executed_on`（`client` / `edge`），区分本机与客户内网。
- **引擎验证**：`verified=true` 只代表库回读一致；阈值、解码、抽帧等引擎参数必须再做
  引擎侧二次验证，否则只能说“写入成功但引擎未生效”。
- **单一事实源**：路径与字段只认 crip 的 `references/fields.md`，本文件不复制表格。
