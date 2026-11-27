# Agent 客户端 Kit（发送方）

> **可选**：当前默认交付不使用 kit 校验；只有发送方希望做防错层时才生成 kit。

本文件给**发送方**使用。接收端的安装步骤见
[agent-client-install.md](agent-client-install.md)；用户侧说明见
[client-使用说明.md](client-使用说明.md)。

一个 kit 只对应一个站点、一个 `center_id`、一个版本和一个 MCP 平台。

## 1. 目录布局

```text
site-a-kit/
├── CogLink-Client-MCP-1.4.1-linux-x86_64.zip
├── CogLink-Client-Skill-1.4.1.zip
├── agent-client-install.md
├── KIT-INFO.txt
└── KIT-SHA256SUMS
```

`KIT-INFO.txt` 固定四行：

```text
site=site-a
center_id=01M8AV2MB4JZNQM862ZEAX04A1
public_url=https://8.160.112.188:10083
version=1.4.1
```

`KIT-SHA256SUMS` 只覆盖两个 zip，按文件名排序，格式为小写 SHA-256 加两个空格：

```text
<sha256>  CogLink-Client-MCP-1.4.1-linux-x86_64.zip
<sha256>  CogLink-Client-Skill-1.4.1.zip
```

它不是 GitHub Release 的 `SHA256SUMS`。Release 校验文件覆盖 admin/edge 等全部资产，
不能直接放进只含两个 zip 的 kit。

## 2. 生成命令

在仓库根目录执行：

```bash
.venv/bin/python tools/make_client_kit.py \
  --mcp /secure/dist/CogLink-Client-MCP-1.4.1-linux-x86_64.zip \
  --skill /secure/dist/CogLink-Client-Skill-1.4.1.zip \
  --site site-a \
  --center-id 01M8AV2MB4JZNQM862ZEAX04A1 \
  --public-url https://8.160.112.188:10083 \
  --version 1.4.1 \
  --out /secure/kit/site-a
```

Windows 包把 `--mcp` 换成 `CogLink-Client-MCP-1.4.1-windows-x86_64.zip`；一个 kit
只放一个平台的 MCP 包。

工具会：

- 校验 `site`、`version`、`center_id`、`public_url`；
- 从两个 zip 各读取唯一顶层 `manifest.json`，核对 schema、component、version、
  `center_id`、MCP 平台和 `secrets.embedded=false`；MCP 还必须是
  `secrets.rotation=enrollment`；
- 原样复制两个 zip 与安装文档，不解压二进制；
- 生成 `KIT-INFO.txt` 和只含两个 zip 的 `KIT-SHA256SUMS`；
- 先在临时目录组装并校验，成功后整体替换 `--out`，失败不留下半成品。

`--install-doc` 默认是 `docs/deployment/agent-client-install.md`。`--out` 已存在且非空时
必须显式加 `--force`；相同输入重复生成会得到相同元数据。

## 3. 发送前检查

- [ ] kit 目录只有上面五个文件，没有解压出来的二进制或 `client.yaml`。
- [ ] `KIT-INFO.txt` 的 `center_id`、`public_url`、`version` 与本站点一致。
- [ ] `KIT-SHA256SUMS` 恰好两行，文件名是两个 zip，哈希与文件一致。
- [ ] 一次性登记 code 不在此目录、命令历史、聊天或回执中。
- [ ] 站点/center 不混用；不同 `center_id` 分别生成 kit。

接收端校验命令见
[agent-client-install.md](agent-client-install.md) 第 2 节。

## 4. 它和 site-a/site-b 构建是什么关系

site-a/site-b 构建决定包里的 **center_id、public_url、CA**，这是包的“身份”。
kit 不改变包内容，只是把某一站、某一平台的包 + 安装文档 + 校验清单装进一个交付目录。

所以：

- **center、admin、edge 必须区分站点**；它们的配置和凭据不同。
- **client 目前也必须按站点构建**，因为 `config/client.yaml` 内嵌了站点 URL、CA 和
  `center_id`。
- **kit 不能替代 site 构建**，也不能靠一个通用包让 kit 在部署时凭空区分站点。
- 只有一种未来方案可以做到“通用 client 二进制 + kit 只带站点配置”：把 client 拆成
  “二进制包”和“站点配置包”。那是另一项构建改造，不是当前 kit 的职责。

如果你的实际流程只有一两台可信终端，kit 是可选的交付防错层；
如果多站点、多平台、多个终端，建议保留 kit。
