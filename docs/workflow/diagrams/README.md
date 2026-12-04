# CogLink 架构图

- `coglink-architecture.svg`：最终矢量图（手写 SVG，由脚本生成）。
- `coglink-architecture.png`：同一张图的位图，2640×1740，便于直接查看。
- `coglink-architecture.html`：内联 SVG 的交互页（缩放/拖动/分层聚焦/深链/导出），发布为 magpie Artifact。
- `build-diagram.py`：唯一源文件；改坐标、文案、颜色都在这里。
- `artifact-vs-file.md`：Artifact 与静态 PNG/SVG 的对比与选型结论。

## 重新出图

```bash
# 1) 生成 SVG（画布 2200×1450，输出按 1.2x 放大到 2640×1740）
python3 docs/workflow/diagrams/build-diagram.py

# 2) SVG → PNG（Chrome headless，window-size 必须与 SVG 的 width/height 一致）
google-chrome --headless=new --disable-gpu --no-sandbox --hide-scrollbars \
  --screenshot=docs/workflow/diagrams/coglink-architecture.png \
  --window-size=2640,1740 \
  file://$PWD/docs/workflow/diagrams/coglink-architecture.svg
```

依赖：Python 3、`/usr/bin/google-chrome`、中文字体（脚本使用
`Noto Sans CJK SC` / `Source Han Sans SC` / `WenQuanYi Micro Hei`）。

## 发布为 Artifact

`coglink-architecture.html` 是内联 SVG 的自包含页面，用 magpie MCP 的
`publish_artifact` 发布（首次不带 `id` 新建；改版带 `id` 与上次 `version`）：

```
publish_artifact(file_path="docs/workflow/diagrams/coglink-architecture.html",
                 id="gz3wvzvu5euxmgvihrt7hjcp6u", version=<上一次版本>)
```

页面支持 `#layer=client|center|edge|infra` 分层深链。**改图后**需要把新生成的
SVG 整段重新内联进 HTML（替换 `<svg …>…</svg>`），再发布新版本；交互逻辑与
样式在 HTML 顶部/底部，不随 `build-diagram.py` 重建。

## 内容来源

`AGENTS.md`、`docs/workflow/架构与Agent导航.md`、`README.md`、
`src/coglink/protocol/routes.py`、`src/coglink/protocol/tools.py`、
`src/coglink/protocol/ws.py`、`src/coglink/common/config.py`、
`src/coglink/center/forward/`、`src/coglink/center/admin/`、
`src/coglink/center/knowledge/`、`src/coglink/client/`、`src/coglink/edge/`、
`src/coglink/actions/`、`ops/docker/compose.yaml`、
`ops/docker/center/center.yaml.example`、`release.yaml`。

## 改图约定

- 分区：左客户端层、中中心层、右边缘层，底部基础设施层。
- 线型：蓝色实线 = WS；橙色虚线 = HTTP(S)；绿色 = 数据库写队列；紫色点线 = 文件/交付包。
- 编号 ①–⑥：一次 `ljb_call` 的下发与回传顺序（① Agent→client，② client→center，
  ③ center→edge，④ edge→center 回传，⑤ center→client 回传，⑥ client→Agent）。
- 改完必须重出 PNG，并按 `docs/delivery/测试流程.md` 的验收习惯肉眼检查：
  中文正常、无文字重叠、箭头不穿字。
