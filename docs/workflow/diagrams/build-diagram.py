#!/usr/bin/env python3
"""生成 CogLink 整体架构图 coglink-architecture.svg。

用法：
    python docs/workflow/diagrams/build-diagram.py
    google-chrome --headless=new --disable-gpu --no-sandbox --hide-scrollbars \
        --screenshot=docs/workflow/diagrams/coglink-architecture.png \
        --window-size=2640,1740 \
        file://$PWD/docs/workflow/diagrams/coglink-architecture.svg

画布 2200x1450，输出 2640x1740（1.2x）；SVG 即最终矢量源。
内容取自 AGENTS.md、docs/workflow/架构与Agent导航.md、src/coglink/protocol/
、common/config.py、center/、client/、edge/、ops/docker/ 与 release.yaml。
"""

from __future__ import annotations

from pathlib import Path
from xml.sax.saxutils import escape

W, H = 2200, 1450
SCALE = 1.2  # 输出放大：保持版式不变，让 100% 查看时字号更大
OUT_W, OUT_H = int(W * SCALE), int(H * SCALE)
OUT = Path(__file__).with_name("coglink-architecture.svg")

# 颜色：四层 + 线型
TEXT = "#1F2937"
MUTED = "#55606E"
CLIENT_FILL, CLIENT_STROKE, CLIENT_DARK = "#E8F3FB", "#2F80C9", "#1B5E93"
CENTER_FILL, CENTER_STROKE, CENTER_DARK = "#F1EDFA", "#6B4FBB", "#4A3491"
EDGE_FILL, EDGE_STROKE, EDGE_DARK = "#FDF0E6", "#D97706", "#A4530A"
INFRA_FILL, INFRA_STROKE, INFRA_DARK = "#EEF2F0", "#6B7A78", "#44514E"
DB_FILL, DB_STROKE, DB_DARK = "#E7F4EC", "#2E8B57", "#1F6B41"
WS = "#1D4ED8"
HTTP = "#C2410C"
FILE = "#7C3AED"
SOFT_BG = "#FFFFFF"

FONT = "'Noto Sans CJK SC','Source Han Sans SC','WenQuanYi Micro Hei',sans-serif"

parts: list[str] = []


def add(s: str) -> None:
    parts.append(s)


def rect(
    x: float,
    y: float,
    w: float,
    h: float,
    *,
    fill: str = SOFT_BG,
    stroke: str = "none",
    sw: float = 1.5,
    rx: float = 10,
    dash: str | None = None,
    opacity: float = 1.0,
) -> None:
    extra = f' stroke-dasharray="{dash}"' if dash else ""
    add(
        f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" '
        f'fill="{fill}" fill-opacity="{opacity}" stroke="{stroke}" '
        f'stroke-width="{sw}"{extra}/>'
    )


def text(
    x: float,
    y: float,
    s: str,
    *,
    size: float = 14,
    fill: str = TEXT,
    weight: int = 400,
    anchor: str = "start",
    opacity: float = 1.0,
) -> None:
    add(
        f'<text x="{x}" y="{y}" font-family="{FONT}" font-size="{size}" '
        f'font-weight="{weight}" fill="{fill}" fill-opacity="{opacity}" '
        f'text-anchor="{anchor}">{escape(s)}</text>'
    )


def line(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    *,
    color: str = WS,
    sw: float = 3,
    dash: str | None = None,
    marker_end: str | None = None,
    marker_start: str | None = None,
) -> None:
    extra = f' stroke-dasharray="{dash}"' if dash else ""
    end = f' marker-end="url(#{marker_end})"' if marker_end else ""
    start = f' marker-start="url(#{marker_start})"' if marker_start else ""
    add(
        f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" '
        f'stroke-width="{sw}" stroke-linecap="round"{extra}{end}{start}/>'
    )


def polyline(
    pts: list[tuple[float, float]],
    *,
    color: str = HTTP,
    sw: float = 2.5,
    dash: str | None = "8 5",
    marker_end: str | None = "arrow-http",
) -> None:
    d = " ".join(f"{x},{y}" for x, y in pts)
    extra = f' stroke-dasharray="{dash}"' if dash else ""
    end = f' marker-end="url(#{marker_end})"' if marker_end else ""
    add(
        f'<polyline points="{d}" fill="none" stroke="{color}" stroke-width="{sw}" '
        f'stroke-linecap="round" stroke-linejoin="round"{extra}{end}/>'
    )


def section_label(x: float, y: float, s: str, color: str) -> None:
    text(x, y, s, size=16, fill=color, weight=700)


def panel_title(x: float, y: float, s: str, color: str = TEXT) -> None:
    text(x, y, s, size=17, fill=color, weight=700)


def defs() -> None:
    add("<defs>")
    for name, color in (
        ("arrow-ws", WS),
        ("arrow-ws-return", "#3B82F6"),
        ("arrow-http", HTTP),
        ("arrow-db", DB_STROKE),
        ("arrow-file", FILE),
    ):
        add(
            f'<marker id="{name}" viewBox="0 0 12 12" refX="10" refY="6" '
            f'markerWidth="9" markerHeight="9" orient="auto-start-reverse">'
            f'<path d="M1,1 L11,6 L1,11 Z" fill="{color}"/></marker>'
        )
    add(
        '<filter id="shadow" x="-8%" y="-8%" width="116%" height="116%">'
        '<feDropShadow dx="0" dy="2" stdDeviation="3" flood-color="#0F172A" '
        'flood-opacity="0.10"/></filter>'
    )
    add("</defs>")


def header() -> None:
    text(60, 60, "CogLink 整体架构", size=31, weight=700, fill=TEXT)
    text(
        60,
        88,
        "Agent → coglink-client → center → edge-agent｜编号 ①–⑥ 为一次 ljb_call 的下发与回传顺序",
        size=14.5,
        fill=MUTED,
    )
    # 凭据隔离提示（避开副标题与图例）
    rect(760, 58, 640, 36, fill="#FFF7ED", stroke="#F59E0B", sw=1.3, rx=8)
    text(
        780,
        82,
        "四类凭据不可混用：client_token · edge_enroll_token · device_secret · admin token/session",
        size=12,
        fill="#9A3412",
        weight=600,
    )

    # 图例（右上）
    text(1430, 52, "图例", size=13, weight=700, fill=TEXT)
    line(1430, 76, 1472, 76, color=WS, sw=3.5)
    text(1480, 80, "WS 长连接", size=12, fill=MUTED)
    line(1575, 76, 1617, 76, color=HTTP, sw=2.5, dash="8 5")
    text(1625, 80, "HTTP(S)", size=12, fill=MUTED)
    rect(1720, 71, 42, 11, fill=DB_FILL, stroke=DB_STROKE, sw=1.6, rx=3)
    text(1770, 80, "数据库 / SingleWriter", size=12, fill=MUTED)
    line(1430, 102, 1472, 102, color=FILE, sw=2.5, dash="2 5")
    text(1480, 106, "文件 / 交付包", size=12, fill=MUTED)
    text(1575, 106, "①–⑥ 调用顺序", size=12, fill=MUTED)


def bands() -> None:
    rect(40, 120, 540, 930, fill="#F7FBFE", stroke="none", rx=16)
    rect(660, 120, 920, 930, fill="#FAF8FE", stroke="none", rx=16)
    rect(1640, 120, 520, 930, fill="#FFFBF5", stroke="none", rx=16)
    rect(40, 1105, 2120, 315, fill="#F4F6F8", stroke="none", rx=16)

    section_label(56, 144, "客户端层 · Agent 侧", CLIENT_DARK)
    section_label(676, 144, "中心层 · center", CENTER_DARK)
    section_label(1656, 144, "边缘层 · edge-agent", EDGE_DARK)


def agent_and_client() -> None:
    # Agent（外部）
    rect(60, 162, 500, 96, fill="#FFFFFF", stroke="#94A3B8", sw=1.6, rx=12)
    text(80, 194, "Agent / MCP 宿主", size=21, weight=700, fill=TEXT)
    text(80, 219, "外部 LLM · 桌面/CLI · 自动化脚本", size=13, fill=MUTED)
    text(80, 241, "通过 stdio 连接 coglink-client", size=13, fill=MUTED)

    # ① / ⑥ 两条垂直箭头
    line(240, 258, 240, 311, color=WS, sw=3.2, marker_end="arrow-ws")
    line(380, 311, 380, 260, color="#3B82F6", sw=3.2, marker_end="arrow-ws-return")
    text(70, 282, "① 发起工具调用", size=13, fill=WS, weight=600)
    text(70, 300, "（MCP / stdio）", size=11.5, fill=MUTED)
    text(398, 282, "⑥ 返回工具结果", size=13, fill="#2563EB", weight=600)

    # client 主框
    rect(60, 315, 500, 400, fill=CLIENT_FILL, stroke=CLIENT_STROKE, sw=2, rx=14)
    text(80, 348, "coglink-client（MCP server）", size=19, weight=700, fill=CLIENT_DARK)
    text(80, 369, "Agent 唯一 MCP 入口 · 同进程连接守护", size=12, fill=MUTED)

    rect(80, 382, 460, 32, fill="#FFFFFF", stroke=CLIENT_STROKE, sw=1.2, rx=8)
    text(92, 403, "17 工具冻结：ljb 5 · kb 7 · sync 5", size=13, fill=CLIENT_DARK, weight=600)

    # 两个小框
    rect(80, 426, 222, 82, fill="#FFFFFF", stroke="#9CC7E8", sw=1.4, rx=9)
    text(94, 449, "WS runtime / 会话表", size=13.5, weight=700, fill=CLIENT_DARK)
    text(94, 470, "connecting → ready", size=11.5, fill=MUTED)
    text(94, 489, "⇄ degraded → lost", size=11.5, fill=MUTED)

    rect(318, 426, 222, 82, fill="#FFFFFF", stroke="#9CC7E8", sw=1.4, rx=9)
    text(332, 449, "任务等待器", size=13.5, weight=700, fill=CLIENT_DARK)
    text(332, 470, "按 task_id 等 result", size=11.5, fill=MUTED)
    text(332, 489, "断线 → timeout_unknown", size=11, fill=MUTED)

    # 工具分组
    rect(80, 518, 460, 106, fill="#FFFFFF", stroke="#9CC7E8", sw=1.4, rx=9)
    text(94, 541, "MCP 工具（名称冻结，能力扩展走 action）", size=13, weight=700, fill=CLIENT_DARK)
    text(94, 563, "ljb_connect / ljb_call / ljb_disconnect", size=11.5, fill=TEXT)
    text(94, 583, "ljb_session / ljb_devices", size=11.5, fill=TEXT)
    text(94, 603, "kb_* 离线检索 · sync_* 知识库同步", size=11.5, fill=TEXT)

    # KB 同步
    rect(80, 636, 460, 64, fill="#FFFFFF", stroke="#9CC7E8", sw=1.4, rx=9)
    text(94, 657, "KB 同步（HTTP，不是 WS）", size=13, weight=700, fill=CLIENT_DARK)
    text(94, 678, "/api/v1/kb/* · bundle 原子 mirror + 哈希校验", size=11.5, fill=TEXT)

    # 管理员入口
    rect(60, 780, 500, 140, fill="#FFFFFF", stroke="#94A3B8", sw=1.6, rx=12)
    text(80, 812, "管理员 / 浏览器", size=19, weight=700, fill=TEXT)
    text(80, 836, "管理页 + 管理 API", size=13, fill=MUTED)
    text(80, 858, "Bearer / cookie 会话 + CSRF", size=12.5, fill=MUTED)
    text(80, 880, "凭据：admin token / session", size=12.5, fill=MUTED)
    text(80, 902, "与三端凭据完全隔离", size=12.5, fill=HTTP, weight=600)


def center() -> None:
    # 主框
    rect(680, 190, 880, 650, fill=CENTER_FILL, stroke=CENTER_STROKE, sw=2, rx=14)
    text(700, 222, "center（FastAPI + WS 枢纽）", size=21, weight=700, fill=CENTER_DARK)
    text(700, 244, "单进程 · 三库在 /data · 业务写只能走 SingleWriter", size=12.5, fill=MUTED)

    # 三个入口 chip
    for x, w, s in (
        (700, 250, "/ws/v1/client"),
        (962, 240, "/ws/v1/edge"),
        (1214, 306, "POST /api/v1/edge/enroll"),
    ):
        rect(x, 258, w, 30, fill="#FFFFFF", stroke=CENTER_STROKE, sw=1.2, rx=7)
        text(x + 12, 278, s, size=12.5, fill=CENTER_DARK, weight=600)

    # forward 行
    text(700, 315, "forward · 转发面", size=14, weight=700, fill=CENTER_DARK)
    fwd = [
        ("forward/auth", ["register 鉴权", "client_token 角色", "device_secret 角色"]),
        ("forward/enroll", ["登记 / 重置 / 淘汰", "指纹 · 限额 · 时效", "IP 限流"]),
        ("forward/hub", ["在线连接表", "connect / peers", "task 定向转发"]),
        ("forward/tasks", ["任务状态机", "终态只写一次", "迟到事件不覆盖"]),
        ("forward/watchdog", ["心跳 / 超时判死", "扫描 5s", "断连清理"]),
    ]
    for i, (title, rows) in enumerate(fwd):
        x = 700 + i * 172
        rect(x, 325, 160, 110, fill="#FFFFFF", stroke="#B9A9DE", sw=1.4, rx=9)
        text(x + 12, 348, title, size=13.2, weight=700, fill=CENTER_DARK)
        for j, row in enumerate(rows):
            text(x + 12, 370 + j * 19, row, size=10.8, fill=TEXT)

    # 服务面
    text(700, 462, "服务面", size=14, weight=700, fill=CENTER_DARK)

    rect(700, 472, 430, 185, fill="#FFFFFF", stroke="#B9A9DE", sw=1.4, rx=10)
    text(716, 498, "center/admin 管理面", size=15, weight=700, fill=CENTER_DARK)
    text(716, 522, "登录 · 会话 · 角色 · 审计", size=11.8, fill=TEXT)
    text(716, 544, "任务 / 设备 / 连接 · token", size=11.8, fill=TEXT)
    text(716, 566, "页面 · CSRF · 幂等", size=11.8, fill=TEXT)
    rect(716, 578, 398, 26, fill="#FFF7ED", stroke="#F59E0B", sw=1, rx=6)
    text(728, 596, "/admin/*   /api/v1/admin/*", size=11.5, fill="#9A3412", weight=600)
    text(716, 626, "入口凭据：admin token / session（Bearer/cookie）", size=11.2, fill=MUTED)
    text(716, 646, "角色门 + CSRF，不复用 client/edge 凭据", size=11.2, fill=MUTED)

    rect(1150, 472, 398, 185, fill="#FFFFFF", stroke="#B9A9DE", sw=1.4, rx=10)
    text(1166, 498, "center/knowledge 知识库", size=15, weight=700, fill=CENTER_DARK)
    text(1166, 522, "提交 · 评审 · 发布", size=11.8, fill=TEXT)
    text(1166, 544, "bundle 构建 + 校验 + 哈希", size=11.8, fill=TEXT)
    text(1166, 566, "blob 对象存储 · 节点 applied", size=11.8, fill=TEXT)
    rect(1166, 578, 366, 26, fill="#FFF7ED", stroke="#F59E0B", sw=1, rx=6)
    text(1178, 596, "/api/v1/kb/*（node-scoped 鉴权）", size=11.5, fill="#9A3412", weight=600)
    text(1166, 626, "发布事务落 knowledge.db；bundle 可回放", size=11.2, fill=MUTED)
    text(1166, 646, "客户端下载后按哈希校验再原子镜像", size=11.2, fill=MUTED)

    # 基础
    text(700, 684, "基础", size=14, weight=700, fill=CENTER_DARK)
    base = [
        (700, 270, "protocol", ["WS 信封冻结", "46 错误码冻结", "路由常量 · 消息模型"]),
        (990, 270, "common", ["配置 extra=forbid", "SQLite SingleWriter", "凭据 / 原子写 / 日志"]),
        (1280, 268, "app / runtime", ["FastAPI 装配 · 中间件", "启动迁移 · 令牌同步", "三库 writer 生命周期"]),
    ]
    for x, w, title, rows in base:
        rect(x, 694, w, 100, fill="#FFFFFF", stroke="#B9A9DE", sw=1.4, rx=9)
        text(x + 12, 717, title, size=13.2, weight=700, fill=CENTER_DARK)
        for j, row in enumerate(rows):
            text(x + 12, 739 + j * 19, row, size=10.8, fill=TEXT)

    # 到三库的写队列连线
    for x in (835, 1125, 1415):
        line(x, 840, x, 896, color=DB_STROKE, sw=3, marker_end="arrow-db")


def storage() -> None:
    text(700, 880, "数据与存储", size=12.5, fill=DB_DARK, weight=700)
    text(1435, 880, "每库一个 SingleWriter", size=12, fill=DB_DARK, weight=600)

    dbs = [
        (700, "admin.db", "/data/admin.db", ["管理员 / 会话", "审计 / 幂等 / token"]),
        (990, "forward.db", "/data/forward.db", ["设备 / 连接", "任务状态 / 事件"]),
        (1280, "knowledge.db", "/data/knowledge.db", ["发布事务", "节点 applied 状态"]),
    ]
    for x, name, path, rows in dbs:
        rect(x, 900, 270, 100, fill=DB_FILL, stroke=DB_STROKE, sw=1.8, rx=10)
        rect(x, 900, 270, 28, fill="#CFE9D8", stroke="none", rx=10)
        rect(x, 918, 270, 10, fill="#CFE9D8", stroke="none", rx=0)
        text(x + 12, 920, name, size=13.5, weight=700, fill=DB_DARK)
        text(x + 12, 947, path, size=11.5, fill=DB_DARK)
        text(x + 12, 968, "SingleWriter 写队列", size=11, fill=MUTED)
        text(x + 12, 987, rows[0] + " · " + rows[1], size=10.5, fill=MUTED)

    text(
        700,
        1032,
        "blob_dir: /data/blobs（KB bundle 二进制）　·　任务终态只写一次：迟到 progress/result 只记事件，不覆盖终态",
        size=12,
        fill=MUTED,
    )


def edge() -> None:
    rect(1660, 315, 480, 470, fill=EDGE_FILL, stroke=EDGE_STROKE, sw=2, rx=14)
    text(1680, 348, "edge-agent（被控端）", size=20, weight=700, fill=EDGE_DARK)
    text(1680, 370, "PyInstaller onefile · 本地 GUI / 命令", size=12, fill=MUTED)

    rect(1680, 382, 210, 80, fill="#FFFFFF", stroke="#F0B27A", sw=1.4, rx=9)
    text(1694, 405, "enroll / doctor", size=13, weight=700, fill=EDGE_DARK)
    text(1694, 426, "POST 登记接口", size=10.8, fill=TEXT)
    text(1694, 445, "写 device.json（0600）", size=10.8, fill=TEXT)

    rect(1905, 382, 215, 80, fill="#FFFFFF", stroke="#F0B27A", sw=1.4, rx=9)
    text(1919, 405, "WS 注册与收帧", size=13, weight=700, fill=EDGE_DARK)
    text(1919, 426, "register(role=edge)", size=10.8, fill=TEXT)
    text(1919, 445, "task / progress / result", size=10.4, fill=TEXT)

    rect(1680, 475, 440, 88, fill="#FFFFFF", stroke="#F0B27A", sw=1.4, rx=9)
    text(1694, 498, "runner + 进程组", size=13, weight=700, fill=EDGE_DARK)
    text(1694, 519, "exec / http_request / ssh", size=10.8, fill=TEXT)
    text(1694, 539, "超时 · 取消 · 输出截断（64 KiB）", size=10.8, fill=TEXT)
    text(1694, 556, "result 回传 center，不直连 Agent", size=10.5, fill=MUTED)

    rect(1680, 576, 440, 66, fill="#FFFFFF", stroke="#F0B27A", sw=1.4, rx=9)
    text(1694, 599, "actions", size=13, weight=700, fill=EDGE_DARK)
    text(1694, 620, "tcp_probe · CRIP call/scan/upload · serial_exec", size=10.5, fill=TEXT)
    text(1694, 636, "动作能力扩展走 action 参数，不新增 MCP 工具", size=10, fill=MUTED)

    rect(1680, 655, 440, 110, fill="#FFFFFF", stroke="#F0B27A", sw=1.4, rx=9)
    text(1694, 678, "本地状态文件（<state_dir>）", size=13, weight=700, fill=EDGE_DARK)
    text(1694, 700, "device.json：device_id + device_secret", size=10.8, fill=TEXT)
    text(1694, 720, "runtime.json：connection / last_error", size=10.8, fill=TEXT)
    text(1694, 740, "0600 · 原子写 · 秘密不打印", size=10.5, fill=MUTED)
    text(1694, 757, "断线不补传；重连按指数退避", size=10.5, fill=MUTED)

    # enroll 折线：edge 顶部 → center 右边缘
    polyline([(1750, 315), (1750, 262), (1562, 262)], color=HTTP, sw=2.5)
    text(1580, 230, "POST /api/v1/edge/enroll", size=12, fill=HTTP, weight=600)
    text(1580, 245, "凭据：edge_enroll_token · 仅首次登记", size=11, fill=MUTED)


def invariants() -> None:
    rect(1660, 830, 480, 135, fill="#FFFFFF", stroke=INFRA_STROKE, sw=1.5, rx=11)
    text(1680, 858, "约束与边界", size=15, weight=700, fill=INFRA_DARK)
    for i, s in enumerate(
        [
            "MCP 工具固定 17；错误码固定 46",
            "WS 信封不新增消息类型",
            "秘密只存哈希 / Secret，不落日志",
            "任务终态只写一次（见右下状态摘要）",
        ]
    ):
        text(1680, 883 + i * 19, s, size=11, fill=TEXT)


def links() -> None:
    # ② client → center 下发
    line(560, 405, 676, 405, color=WS, sw=3.2, marker_end="arrow-ws")
    text(620, 370, "② WS task", size=12, fill=WS, weight=700, anchor="middle")
    text(620, 385, "/ws/v1/client", size=11, fill=MUTED, anchor="middle")
    text(620, 424, "client_token", size=11, fill=CLIENT_DARK, weight=600, anchor="middle")

    # ③ center → edge 下发
    line(1560, 405, 1656, 405, color=WS, sw=3.2, marker_end="arrow-ws")
    text(1608, 370, "③ WS task", size=11.5, fill=WS, weight=700, anchor="middle")
    text(1608, 385, "/ws/v1/edge", size=10.8, fill=MUTED, anchor="middle")
    text(1608, 424, "device_secret", size=10.6, fill=EDGE_DARK, weight=600, anchor="middle")

    # ④ edge → center 回传
    line(1660, 635, 1564, 635, color="#3B82F6", sw=3, marker_end="arrow-ws-return")
    text(1608, 605, "④ progress", size=11, fill="#2563EB", weight=700, anchor="middle")
    text(1608, 620, "/ result", size=10.8, fill=MUTED, anchor="middle")

    # ⑤ center → client 回传
    line(680, 635, 564, 635, color="#3B82F6", sw=3, marker_end="arrow-ws-return")
    text(620, 605, "⑤ result 回传", size=11.5, fill="#2563EB", weight=700, anchor="middle")
    text(620, 620, "task 结果", size=10.8, fill=MUTED, anchor="middle")

    # KB HTTP（双向）
    line(
        560,
        694,
        676,
        694,
        color=HTTP,
        sw=2.4,
        dash="8 5",
        marker_end="arrow-http",
        marker_start="arrow-http",
    )
    text(620, 662, "HTTP /api/v1/kb/*", size=10.6, fill=HTTP, weight=600, anchor="middle")
    text(620, 678, "bundle ↓ · 提交 ↑", size=10.2, fill=MUTED, anchor="middle")

    # admin HTTP
    line(560, 825, 676, 825, color=HTTP, sw=2.4, dash="8 5", marker_end="arrow-http")
    text(620, 798, "/admin/*", size=10.8, fill=HTTP, weight=600, anchor="middle")
    text(620, 812, "/api/v1/admin/*", size=10.2, fill=HTTP, weight=600, anchor="middle")
    text(620, 844, "admin token/session", size=9.6, fill=MUTED, anchor="middle")


def deployment() -> None:
    text(60, 1136, "部署形态与交付流水线（基础设施层）", size=21, weight=700, fill=TEXT)

    # 1 center 运行形态
    rect(80, 1155, 650, 245, fill="#FFFFFF", stroke=INFRA_STROKE, sw=1.5, rx=12)
    panel_title(100, 1185, "center 运行形态（Docker / compose）", INFRA_DARK)
    for i, s in enumerate(
        [
            "• docker compose 启动 center，容器内 HTTP :8080",
            "• 前置 nginx / 证书终结 TLS，对外 wss / https",
            "• 挂载 center.yaml（只读）与 /data（三库 + blobs）",
            "• 生产不要把 8080 直接暴露到公网",
        ]
    ):
        text(100, 1212 + i * 22, s, size=12, fill=TEXT)

    chips = [
        (100, 150, "客户端 / 管理员"),
        (292, 160, "nginx · TLS"),
        (494, 216, "center :8080"),
    ]
    for x, w, s in chips:
        rect(x, 1322, w, 48, fill=INFRA_FILL, stroke=INFRA_STROKE, sw=1.4, rx=8)
        text(x + w / 2, 1351, s, size=11.5, fill=INFRA_DARK, weight=600, anchor="middle")
    line(250, 1346, 290, 1346, color=HTTP, sw=2.5, dash="8 5", marker_end="arrow-http")
    line(452, 1346, 492, 1346, color=HTTP, sw=2.5, dash="8 5", marker_end="arrow-http")

    # 2 交付包
    rect(760, 1155, 620, 245, fill="#FFFFFF", stroke=INFRA_STROKE, sw=1.5, rx=12)
    panel_title(780, 1185, "交付包与校验（dist/<版本>/）", INFRA_DARK)
    for i, s in enumerate(
        [
            "• center-deploy / center-source 包",
            "• client-mcp / edge / admin / client-skill 包",
            "• SHA256SUMS + manifest.json + release.yaml",
            "• 双架构：linux-amd64 / linux-arm64",
        ]
    ):
        text(780, 1212 + i * 22, s, size=12, fill=TEXT)

    chips2 = [
        (780, 150, "SHA256 校验"),
        (960, 150, "docker load"),
        (1140, 220, "install.sh / 升级"),
    ]
    for x, w, s in chips2:
        rect(x, 1322, w, 48, fill=INFRA_FILL, stroke=INFRA_STROKE, sw=1.4, rx=8)
        text(x + w / 2, 1351, s, size=11.5, fill=INFRA_DARK, weight=600, anchor="middle")
    line(930, 1346, 958, 1346, color=FILE, sw=2.4, dash="2 5", marker_end="arrow-file")
    line(1110, 1346, 1138, 1346, color=FILE, sw=2.4, dash="2 5", marker_end="arrow-file")
    text(780, 1386, "先校验 SHA256SUMS + manifest.json，失败不部署", size=10.8, fill=MUTED)

    # 3 client / edge 可执行
    rect(1410, 1155, 330, 245, fill="#FFFFFF", stroke=INFRA_STROKE, sw=1.5, rx=12)
    panel_title(1430, 1185, "client / edge 可执行", INFRA_DARK)
    for i, s in enumerate(
        [
            "• PyInstaller onefile 单文件",
            "• client：MCP stdio，配置内嵌",
            "• edge：run / enroll / doctor",
            "• 身份与状态落 <state_dir>/*.json",
            "• Windows 包在 Windows 原生构建",
        ]
    ):
        text(1430, 1212 + i * 22, s, size=11.4, fill=TEXT)
    text(1430, 1348, "与 center 交付包解耦，按 release.yaml 绑定", size=10.4, fill=MUTED)
    text(1430, 1368, "center_bound 组件需匹配同一 center 版本", size=10.4, fill=MUTED)

    # 4 状态摘要
    rect(1770, 1155, 370, 245, fill="#FFFFFF", stroke=INFRA_STROKE, sw=1.5, rx=12)
    panel_title(1790, 1185, "任务状态摘要（center）", INFRA_DARK)
    text(1790, 1215, "pending / dispatched / running", size=12, fill=TEXT, weight=600)
    line(1800, 1228, 1800, 1242, color=WS, sw=2.2, marker_end="arrow-ws")
    text(1812, 1242, "终态（只写一次）", size=10.5, fill=MUTED)
    text(1790, 1268, "succeeded · failed", size=12, fill=DB_DARK, weight=600)
    text(1790, 1290, "timeout_not_started · timeout_unknown", size=11, fill=DB_DARK)
    text(1790, 1312, "cancelled", size=12, fill=DB_DARK, weight=600)
    text(1790, 1342, "迟到 progress/result 只记事件，不覆盖终态", size=10.4, fill=MUTED)
    text(1790, 1364, "取消当前只记请求，进程终止待 A08", size=10.4, fill=MUTED)
    text(1790, 1386, "watchdog 判死窗口是 A06 待决契约", size=10.4, fill=MUTED)


def footer() -> None:
    text(
        60,
        1440,
        "来源：AGENTS.md · docs/workflow/架构与Agent导航.md · src/coglink/protocol/routes.py · src/coglink/common/config.py · ops/docker · release.yaml",
        size=10,
        fill="#7A8594",
    )
    text(2140, 1440, "docs/workflow/diagrams/build-diagram.py", size=10, fill="#7A8594", anchor="end")


def build() -> str:
    add(
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{OUT_W}" height="{OUT_H}" '
        f'viewBox="0 0 {W} {H}">'
    )
    defs()
    add(f'<rect x="0" y="0" width="{W}" height="{H}" fill="#FFFFFF"/>')
    bands()
    header()
    agent_and_client()
    center()
    storage()
    edge()
    invariants()
    links()
    deployment()
    footer()
    add("</svg>")
    return "".join(parts)


if __name__ == "__main__":
    svg = build()
    OUT.write_text(svg, encoding="utf-8")
    print(f"wrote {OUT} ({len(svg)} bytes)")
