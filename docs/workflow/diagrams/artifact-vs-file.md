# Artifact MCP vs 直接出 PNG/SVG 文件

> 对照对象：本轮「CogLink 架构图」的两种交付方式。
> 结论先行：**给人看、要缩放/聚焦、还会改 → 用 Artifact；要入库、随版本发布、离线可读 → 落盘文件。**
> 两者不互斥：同一份 `build-diagram.py` 同时产出 `coglink-architecture.svg` / `.png` 与内联 SVG 的 `coglink-architecture.html`，Artifact 只是后者的发布通道。

## 一、这次实际发布了什么

| 项 | 值 |
|---|---|
| Artifact id | `gz3wvzvu5euxmgvihrt7hjcp6u` |
| 地址 | `http://127.0.0.1:3425/a/gz3wvzvu5euxmgvihrt7hjcp6u/` |
| 当前版本 | v3（v1 首次发布；v2 增加 `#layer=` 分层深链；v3 区分「图版本」与 artifact 版本） |
| 页面源文件 | `docs/workflow/diagrams/coglink-architecture.html`（内联 SVG，72,849 字节，无外部依赖） |
| 服务端注入后 | 212,690 字节（magpie 页面 runtime 注入 `<head>`，CSP `sandbox allow-scripts`） |
| 描述 | CogLink 三层架构图（内联 SVG，支持缩放/拖动/分层聚焦/深链/导出） |

页面 = 原 SVG（2640×1740、186 个 `<text>`、57 个 `<rect>`）+ 以下增强：

- **缩放/平移**：`适应 / 100% / ±`，拖动平移，`Ctrl`（触控板捏合）+ 滚轮以指针为中心缩放；
- **分层聚焦**：客户端层 / 中心层 / 边缘层 / 基础设施四个按钮，用遮罩压暗其余区域并自动滚到该层，`Esc` 取消；
- **深链**：`#layer=center` 等，可直接把某一层发给别人；
- **导出**：页面内重新序列化 SVG 下载；canvas 重绘 2640×1740 PNG 下载；打印样式（去工具栏，按原尺寸输出）；
- **可读性**：线型图例、冻结边界（17 工具 / 46 错误码）与一次 `ljb_call` ①–⑥ 路径摘要。

## 二、两条路线对照

| 维度 | Artifact MCP + HTML | 直接写 SVG + Chrome 截图 PNG |
|---|---|---|
| 用户拿到什么 | 一个 **地址**，浏览器打开即用 | 仓库里的 **文件**：`coglink-architecture.svg`（53 KB）、`.png`（625 KB） |
| 打开方式 | 点地址；`open_artifact` 直接拉起浏览器 | 文件管理器 / 编辑器 / 看图软件；PNG 可嵌文档 |
| 交互 | 缩放、平移、分层聚焦、深链、导出、打印 | PNG 全静态；SVG 仅浏览器自带缩放，无分层/深链 |
| 信息密度 | 2640×1740 全图在 56% 下可总览，聚焦时 99% 可读细节 | 全图 1:1 需要 2640px 宽；缩略图看不清小字 |
| 版本 | 服务端保留 v1/v2…，同地址可回看/回滚；`version` 参数防覆盖 | 覆盖写文件；历史只在 git |
| 更新闭环 | 改 HTML → `publish_artifact(id=…)`，秒级生效 | 改脚本 → 重出 SVG → 重截 PNG → 提交 |
| 可移植性 | **本机私有**（127.0.0.1，需 magpie 在跑）；分享要用户在 magpie 里操作 | 任意机器、离线、CI、Release、PR 附件都能用 |
| 适合放进 | 评审、演示、给人“用”的图 | 入库、随版本交付、文档引用、给 Agent 读 |

## 三、工作量与失败点（本轮实测）

**顺利的部分**

- 工具发现：`publish_artifact` 等是 deferred 工具，先 `ToolSearch select:…` 一次拿全 schema，后续调用无阻碍。
- 发布本身一次成功：v1 `Published … version 1`，v2 带 `id` + `version:1` 发布成功，无权限弹窗。
- 渲染：`google-chrome --headless=new --timeout=10000 --screenshot` 对 artifact 地址出图正常，中文、配色、箭头、图例均正确，无重叠。

**踩到的坑（可复用结论）**

1. **`read_artifact` 会把整页 HTML 回显**（本次 69,589 tokens 超限），结果被落到
   `…/tool-results/mcp-…read_artifact-*.txt`；校验版本要读文件头（`id: …, version 1 of 1`），不要指望它只回元数据。
2. **`--virtual-time-budget` 截 artifact 会挂住**（页面 runtime 有长连接/挂起请求，Chrome 等到超时被杀）。
   改用 `--timeout=10000` 正常出图。对普通本地 HTML，`--virtual-time-budget` 仍可用。
3. **复用默认 profile 会与已打开的 Chrome 打架**：`open_artifact` 已用默认 profile 打开了页面，headless 再启动只 attach 到现有实例、不截图。
   必须 `--user-data-dir=/tmp/chrome-…` 独立 profile。
4. **Artifact 内容在 magpie viewer 的 iframe 里**。CDP 直连 page target 只能看到 viewer 外壳（元素全是 null）；
   要操作页面得连 `type=iframe` 的 target，而 `Page.captureScreenshot` 只允许在 top-level target 上执行——
   即“**在一个 target 里操作、回另一个 target 截图**”。iframe 的 URL 可能带 `#layer=…`，按 URL 选 target 时要忽略 hash。
5. 交互验证结果（CDP 实测，视口 1680×1400、viewer 内 stage 1626×1005）：
   初始 56%（全图完整可见）→ 连点两次放大 81%（`scrollWidth 2143 > clientWidth 1626`，横向可滚）→
   点「中心层」99%、遮罩显示、`scrollLeft=301 / scrollTop=79`、hash `#layer=center` → 点「全部」回到 56%、遮罩消失、hash 清空。
6. **刚发布后首屏可能截到空白**：v3 发布后立刻用 `--timeout=10000` 截图，只得到 viewer 外壳（13 KB 白图）；
   隔一会儿用 `--timeout=20000` 重截即正常（402 KB）。验证发布结果时给页面留加载时间，别把首帧当失败。
7. 静态文件路线的失败点更“传统”：SVG 必须与截图 `--window-size` 严格一致，否则 PNG 留白/裁切；改图要人肉肉眼验收（本轮 README 已把这条写成约定）。

## 四、怎么选：判断依据

**应该用 Artifact（却没用就是选错）**

- 交付物是“给人看的页面”，且对方就在这台机器/能打开浏览器；
- 图/表需要**缩放、聚焦、筛选、下钻、展开**，静态图会丢信息；
- 需要反复评审、快速改版，地址不变、版本可回看；
- 需要把“某一层/某个视图”直接发链接（本轮 `#layer=`）。

**应该落盘文件（硬塞 Artifact 反而添乱）**

- 产物要进 git / PR / Release / 交付包，或给 CI、其他 Agent 读；
- 需要离线、跨机器、长期归档（Artifact 是 127.0.0.1 私有页面，magpie 不在就没有）；
- 需要被 Markdown/文档直接引用（`![](…png)`），或作为附件下载；
- 对外分享——Artifact 的分享要用户自己在 magpie 里操作，不适合当交付渠道。

**一句话**：Artifact 是**展示与交互层**，文件是**资产与交付层**。最佳实践是单一源（`build-diagram.py`）生成两种形态：
评审看 Artifact，入库发文件；不要把 Artifact 地址写进交付文档，也不要把 2640px 大图硬塞进聊天窗口。

## 五、产物与证据

- 页面源：`docs/workflow/diagrams/coglink-architecture.html`
- 静态图：`docs/workflow/diagrams/coglink-architecture.svg` / `.png`，`build-diagram.py`，`README.md`
- 截图（本轮验证，临时目录）：
  - `/tmp/artifact-shot/live.png` —— artifact 地址整页（1680×1400，56% 适配，全图完整）
  - `/tmp/artifact-shot/live-v3.png` —— v3 发布后复验（「图版本 v1」标注生效）
  - `/tmp/artifact-shot/focus-center.png` —— 点击「中心层」后（99%，遮罩 + toast）
  - `/tmp/artifact-shot/file.png` —— 落盘 HTML 的 `file://` 对照渲染
- CDP 交互脚本：`/tmp/cdp_test.py`（一次性验证用，未入库）
