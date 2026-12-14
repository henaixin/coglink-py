#!/usr/bin/env python3
"""平台登录 + 全站路径抓取（单文件、零第三方依赖）。

用法::

    python tools/platform_path_scan.py \
        --base http://172.19.11.152:8081 \
        --user admin --password 'User1@crip' \
        --out docs/probe/platform-paths

流程:
  1. GET /um/get_public_key  （需 X-Fingerprint: HMAC-SHA256(UA, 固定密钥)）
  2. SM2(国密) 加密密码，base64 后 POST /um/user/login 换取 user_token
  3. GET /mc/install_app_config 拿到微前端应用注册表 + 已安装应用菜单树(fullPath)
  4. 抓取 main-app(Vite) 与 23 个子应用(webpack) 的全部 JS 分片
  5. 从 JS 里提取前端路由 path / name 与后端接口 url+baseURL，去重后落盘

产物:
  routes.csv   前端路由（含菜单标题）
  apis.csv     后端接口（方法 + 完整路径）
  sitemap.md   按应用分组的可读清单
  paths.json   原始结构化结果
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures as fut
import csv
import hashlib
import hmac
import http.cookiejar
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode

# ---------------------------------------------------------------- SM2 / SM3
P = 0xFFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF00000000FFFFFFFFFFFFFFFF
A = 0xFFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF00000000FFFFFFFFFFFFFFFC
B = 0x28E9FA9E9D9F5E344D5A9E4BCF6509A7F39789F515AB8F92DDBCBD414D940E93
N = 0xFFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFF7203DF6B21C6052B53BBF40939D54123
GX = 0x32C4AE2C1F1981195F9904466A39C9948FE30BBFF2660BE1715A4589334C74C7
GY = 0xBC3736A2F4F6779C59BDCEE36B692153D0A9877CC62A474002DF32E52139F0A0


def _rotl(x: int, n: int) -> int:
    n %= 32
    return ((x << n) | (x >> (32 - n))) & 0xFFFFFFFF


def _p0(x: int) -> int:
    return x ^ _rotl(x, 9) ^ _rotl(x, 17)


def _p1(x: int) -> int:
    return x ^ _rotl(x, 15) ^ _rotl(x, 23)


def sm3(data: bytes) -> bytes:
    iv = [0x7380166F, 0x4914B2B9, 0x172442D7, 0xDA8A0600,
          0xA96F30BC, 0x163138AA, 0xE38DEE4D, 0xB0FB0E4E]
    bitlen = len(data) * 8
    data = data + b"\x80" + b"\x00" * ((55 - len(data)) % 64) + bitlen.to_bytes(8, "big")
    v = iv[:]
    for off in range(0, len(data), 64):
        blk = data[off:off + 64]
        w = [int.from_bytes(blk[i * 4:i * 4 + 4], "big") for i in range(16)]
        for j in range(16, 68):
            w.append(
                _p1(w[j - 16] ^ w[j - 9] ^ _rotl(w[j - 3], 15)) ^ _rotl(w[j - 13], 7) ^ w[j - 6]
            )
        w1 = [w[j] ^ w[j + 4] for j in range(64)]
        a, b, c, d, e, f, g, h = v
        for j in range(64):
            tj = 0x79CC4519 if j < 16 else 0x7A879D8A
            ss1 = _rotl((_rotl(a, 12) + e + _rotl(tj, j)) & 0xFFFFFFFF, 7)
            ss2 = ss1 ^ _rotl(a, 12)
            if j < 16:
                ff, gg = a ^ b ^ c, e ^ f ^ g
            else:
                ff, gg = (a & b) | (a & c) | (b & c), (e & f) | (~e & g)
            tt1 = (ff + d + ss2 + w1[j]) & 0xFFFFFFFF
            tt2 = (gg + h + ss1 + w[j]) & 0xFFFFFFFF
            d, c, b, a = c, _rotl(b, 9), a, tt1
            h, g, f, e = g, _rotl(f, 19), e, _p0(tt2)
        v = [x ^ y for x, y in zip(v, [a, b, c, d, e, f, g, h], strict=False)]
    return b"".join(x.to_bytes(4, "big") for x in v)


def _kdf(z: bytes, klen: int) -> bytes:
    out, ct = b"", 1
    while len(out) < klen:
        out += sm3(z + ct.to_bytes(4, "big"))
        ct += 1
    return out[:klen]


def _inv(x: int) -> int:
    return pow(x, P - 2, P)


def _padd(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2 and (y1 + y2) % P == 0:
        return None
    lam = (
        (3 * x1 * x1 + A) * _inv(2 * y1) % P
        if p1 == p2
        else (y2 - y1) * _inv(x2 - x1) % P
    )
    x3 = (lam * lam - x1 - x2) % P
    return x3, (lam * (x1 - x3) - y1) % P


def _pmul(k: int, pt):
    r = None
    while k:
        if k & 1:
            r = _padd(r, pt)
        pt = _padd(pt, pt)
        k >>= 1
    return r


G = (GX, GY)


def sm2_encrypt_b64(pubkey_hex: str, text: str) -> str:
    """gm-crypto 默认格式: base64(C1x||C1y||C3||C2)，无 04 前缀。"""
    h = pubkey_hex[2:] if len(pubkey_hex) == 130 else pubkey_hex
    pk = (int(h[:64], 16), int(h[64:128], 16))
    msg = text.encode()
    while True:
        k = int.from_bytes(os.urandom(32), "big") % (N - 1) + 1
        x1, y1 = _pmul(k, G)
        x2, y2 = _pmul(k, pk)
        x2b, y2b = x2.to_bytes(32, "big"), y2.to_bytes(32, "big")
        t = _kdf(x2b + y2b, len(msg))
        if not any(t):
            continue
        c2 = bytes(m ^ n for m, n in zip(msg, t, strict=False))
        c3 = sm3(x2b + msg + y2b)
        return base64.b64encode(x1.to_bytes(32, "big") + y1.to_bytes(32, "big") + c3 + c2).decode()


# ---------------------------------------------------------------- HTTP client
class Client:
    def __init__(self, base: str, ua: str, secret: str, timeout: int = 30):
        self.base = base.rstrip("/")
        self.ua = ua
        self.timeout = timeout
        self.token = None
        self.cj = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cj))
        self.fingerprint = hmac.new(secret.encode(), ua.encode(), hashlib.sha256).hexdigest()

    def raw(self, method: str, url: str, data=None, params=None, auth: bool = True):
        if params:
            url = f"{url}?{urlencode(params)}"
        body = json.dumps(data).encode() if data is not None else None
        req = urllib.request.Request(self.base + url, data=body, method=method)
        req.add_header("User-Agent", self.ua)
        req.add_header("Accept-language", "zh-CN")
        req.add_header("Content-Type", "application/json; charset=utf-8")
        req.add_header("X-Fingerprint", self.fingerprint)
        if auth and self.token:
            req.add_header("Authorization", "Bearer " + self.token)
        with self.op.open(req, timeout=self.timeout) as r:
            return r.status, r.read()

    def json(self, method: str, url: str, data=None, params=None,
             auth: bool = True, tries: int = 3):
        last = None
        for i in range(tries):
            try:
                st, body = self.raw(method, url, data, params, auth)
                return st, json.loads(body.decode() or "{}")
            except urllib.error.HTTPError as e:
                body = e.read()
                try:
                    return e.code, json.loads(body.decode())
                except Exception:
                    return e.code, {}
            except Exception as e:  # 网络抖动
                last = e
                time.sleep(0.6 * (i + 1))
        raise last


def login(c: Client, user: str, password: str) -> dict:
    _, pk = c.json("GET", "/um/get_public_key", auth=False)
    payload = {"username": user, "password": sm2_encrypt_b64(pk["public_key"], password)}
    st, res = c.json("POST", "/um/user/login", payload, auth=False)
    if "user_token" not in (res or {}):
        raise SystemExit(f"登录失败 [{st}]: {json.dumps(res, ensure_ascii=False)[:300]}")
    c.token = res["user_token"]
    return res


# ---------------------------------------------------------------- fetching
def fetch_text(c: Client, url: str, cache: str | None) -> str:
    """抓文本，命中磁盘缓存则复用。"""
    key = None
    if cache:
        try:
            os.makedirs(cache, exist_ok=True)
            key = os.path.join(cache, hashlib.sha1(url.encode()).hexdigest() + ".txt")
            if os.path.exists(key):
                with open(key, encoding="utf-8", errors="replace") as f:
                    return f.read()
        except OSError:      # 缓存目录不可写时静默降级
            key = None
    _, body = c.raw("GET", url)
    text = body.decode("utf-8", "replace")
    if key:
        with open(key, "w", encoding="utf-8") as f:
            f.write(text)
    return text


CHUNK_FN = re.compile(
    r'\.u\s*=\s*function\s*\(\s*([A-Za-z_$][\w$]*)\s*\)\s*\{\s*'
    r'return\s*"([^"]*)"\s*\+\s*\1\s*\+\s*"([^"]*)"\s*\+\s*\{([^{}]*)\}\s*\[\s*\1\s*\]\s*\+\s*"([^"]*)"'
)
VITE_CHUNK = re.compile(r'["\'](?:\./)?((?:[\w@.-]+)-[0-9a-f]{8}(?:-[0-9a-f]{8})?\.js)["\']')


def script_srcs(html: str) -> list[str]:
    return [s for s in re.findall(r'<script[^>]+src="([^"]+)"', html) if s.endswith(".js")]


def subapp_files(c: Client, base: str, cache: str | None) -> list[str]:
    """子应用: index.html -> 入口 js -> webpack 运行时里的 chunk 映射 -> 全部分片。"""
    index = f"/app/{base}/"
    html = fetch_text(c, index, cache)
    srcs = script_srcs(html)
    files = list(srcs)
    for s in srcs:
        try:
            t = fetch_text(c, s, cache)
        except Exception:
            continue
        m = CHUNK_FN.search(t)
        if not m:
            continue
        pre, mid, table, suf = m.group(2), m.group(3), m.group(4), m.group(5)
        for cid, chash in re.findall(r'(\d+)\s*:\s*"([0-9a-f]+)"', table):
            files.append(f"{index}{pre}{cid}{mid}{chash}{suf}")
        break
    return list(dict.fromkeys(files))


def mainapp_files(c: Client, cache: str | None) -> list[str]:
    """main-app(Vite): index.html 入口 + 顺着动态 import 递归。"""
    html = fetch_text(c, "/app/main-app/user/login", cache)
    queue = script_srcs(html) + re.findall(r'href="(/app/main-app/[^"]+\.js)"', html)
    seen: set[str] = set()
    while queue:
        url = queue.pop()
        if url in seen or url.endswith("icon-font.js"):
            continue
        seen.add(url)
        try:
            t = fetch_text(c, url, cache)
        except Exception:
            continue
        for m in VITE_CHUNK.finditer(t):
            queue.append("/app/main-app/assets/" + m.group(1))
    return sorted(seen)


# ---------------------------------------------------------------- extraction
ROUTE_PATH = re.compile(r'\bpath\s*:\s*"([^"]{1,120})"')
ROUTE_NAME = re.compile(r'\bname\s*:\s*"([^"]{1,80})"')
ROUTE_FULL = re.compile(r'\bfullPath\s*:\s*"([^"]{1,160})"')
REDIRECT = re.compile(r'\bredirect\s*:\s*"([^"]{1,120})"')
URL_LIT = re.compile(r'\burl\s*:\s*["`]([^"`]{2,120})["`]')
BASEURL_LIT = re.compile(r'\bbaseURL\s*:\s*"([^"]{1,60})"')
BASEURL_IDENT = re.compile(r'\bbaseURL\s*:\s*([A-Za-z_$][\w$]*)')
ASSIGN_LIT = re.compile(r'([A-Za-z_$][\w$]*)\s*=\s*"(/[^"]{1,40})"')
METHOD = re.compile(r'\bmethod\s*:\s*"(get|post|put|delete|patch)"', re.I)


def _ident_map(text: str) -> dict[str, str]:
    """收集 baseURL 变量的字面量取值，如 vn="/list_api"。"""
    out: dict[str, str] = {}
    for ident, lit in ASSIGN_LIT.findall(text):
        out.setdefault(ident, lit)
    return out


def _enclosing_object(text: str, pos: int, limit: int = 4000):
    """取 pos 所在的最近一层对象字面量 { ... }，避免相邻调用串味。"""
    depth, start = 0, None
    i = pos
    while i > max(0, pos - limit):
        ch = text[i]
        if ch == "}":
            depth += 1
        elif ch == "{":
            if depth == 0:
                start = i
                break
            depth -= 1
        i -= 1
    if start is None:
        return None
    depth = 0
    j = pos
    while j < min(len(text), pos + limit):
        ch = text[j]
        if ch == "{":
            depth += 1
        elif ch == "}":
            if depth == 0:
                return text[start:j + 1]
            depth -= 1
        j += 1
    return None


def extract(text: str, app: str, src: str):
    routes, apis = [], []
    base_of = _ident_map(text)
    for m in URL_LIT.finditer(text):
        url = m.group(1)
        if " " in url or url.startswith("http"):
            continue
        obj = _enclosing_object(text, m.start()) or text[max(0, m.start() - 300):m.end() + 300]
        prefix = None
        b = BASEURL_LIT.search(obj)
        if b:
            prefix = b.group(1)
        else:
            bi = BASEURL_IDENT.search(obj)
            if bi:
                prefix = base_of.get(bi.group(1))
        mm = METHOD.search(obj)
        method = mm.group(1).upper() if mm else ""
        if not url.startswith("/"):
            url = "/" + url
        full = (prefix or "") + url if prefix else url
        apis.append({"app": app, "endpoint": re.sub(r"/{2,}", "/", full),
                     "method": method, "raw_url": url, "base": prefix or "", "src": src})
    for m in ROUTE_PATH.finditer(text):
        p = m.group(1)
        if " " in p or "." in p:
            continue
        window = text[max(0, m.start() - 320):m.end() + 320]
        if not re.search(r"component|redirect|children|beforeEnter|lazy", window):
            continue          # 排除 svg d=、path:"M 0,0" 之类的噪音
        routes.append({"app": app, "path": p, "kind": "route", "src": src})
    for m in ROUTE_FULL.finditer(text):
        routes.append({"app": app, "path": m.group(1), "kind": "fullPath", "src": src})
    for m in REDIRECT.finditer(text):
        routes.append({"app": app, "path": m.group(1), "kind": "redirect", "src": src})
    return routes, apis


# ---------------------------------------------------------------- menu tree
def flatten_menu(menu: list, root: str = "") -> list[dict]:
    out = []
    for node in menu or []:
        title = node.get("title") or node.get("name") or ""
        info = node.get("info") or ""
        for r in node.get("routes") or []:
            out.append({
                "app": (r.get("meta") or {}).get("appName") or root,
                "module": (r.get("meta") or {}).get("moduleName") or node.get("name"),
                "title": title,
                "info": info,
                "name": r.get("name") or "",
                "path": r.get("path") or "",
                "fullPath": r.get("fullPath") or "",
                "compType": r.get("compType") or "",
            })
        if node.get("children"):
            out.extend(flatten_menu(node["children"], root))
    return out


def flatten_tmpl(node: dict, depth: int = 0, parent: str = "") -> list[dict]:
    """菜单模板：只有名称/标题层级，没有路由，用来还原平台信息架构。"""
    out = [{
        "tmpl": parent,
        "depth": depth,
        "name": node.get("name") or "",
        "title": node.get("title") or "",
        "has_routes": bool(node.get("routes")),
    }]
    for ch in node.get("children") or []:
        out.extend(flatten_tmpl(ch, depth + 1, parent))
    return out


# ---------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description="平台登录 + 全站路径抓取")
    ap.add_argument("--base", default="http://172.19.11.152:8081")
    ap.add_argument("--user", default="admin")
    ap.add_argument("--password", default="User1@crip")
    ap.add_argument("--ua", default="Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                                  "Chrome/120.0.0.0 Safari/537.36")
    ap.add_argument("--secret", default="7E#2p9!kLmNqR$sT&vWxYz@2024",
                    help="X-Fingerprint 的 HMAC 密钥")
    ap.add_argument("--out", default="docs/probe/platform-paths")
    ap.add_argument("--cache", default=None, help="JS 缓存目录，默认系统临时目录，避免污染仓库")
    ap.add_argument("--workers", type=int, default=8)
    args = ap.parse_args()

    out = args.out
    cache = args.cache or os.path.join(tempfile.gettempdir(), "coglink-platform-scan")
    os.makedirs(out, exist_ok=True)

    c = Client(args.base, args.ua, args.secret)
    print(f"[1/5] 登录 {args.base} ...")
    me = login(c, args.user, args.password)
    print(f"      ok user={me.get('username')} user_id={me.get('user_id')} "
          f"token={str(me.get('user_token'))[:32]}...")

    print("[2/5] 拉取微前端注册表 /mc/install_app_config ...")
    st, cfg = c.json("GET", "/mc/install_app_config")
    if st != 200 or not isinstance(cfg, dict) or "register" not in cfg:
        raise SystemExit(f"install_app_config 失败 [{st}]: {str(cfg)[:200]}")
    apps = sorted(cfg.get("register") or {})
    menu_routes = flatten_menu(cfg.get("menu") or [])
    print(f"      应用 {len(apps)} 个 / 菜单路由 {len(menu_routes)} 条")

    # 平台自带菜单树：该接口在本环境间歇性 500，重试几次；且节点不带 routes（路径在前端路由表）
    st_set, setting = 0, None
    for _attempt in range(3):
        st_set, setting = c.json("GET", "/mc/menu/settings")
        if st_set == 200 and isinstance(setting, list):
            break
        time.sleep(1.0)
    deployed: list[dict] = []
    if st_set == 200 and isinstance(setting, list):
        for node in setting:
            deployed.extend(flatten_tmpl(node, 0, ""))
    templates: list[dict] = []
    st_tmpl, tmpl = c.json("GET", "/mc/menu/tmpl")
    if st_tmpl == 200 and isinstance(tmpl, list):
        for t in tmpl:
            for row in flatten_tmpl(t.get("tmplMenu") or {}, 0, t.get("tmplName") or ""):
                templates.append(row)
        print(f"      菜单模板 {len(tmpl)} 套 / 节点 {len(templates)} 个"
              f"；已部署菜单节点 {len(deployed)} 个（/mc/menu/settings -> {st_set}）")
    else:
        print(f"      菜单模板获取失败 [{st_tmpl}]，/mc/menu/settings -> {st_set}")

    print("[3/5] 抓 main-app 全部分片 ...")
    main_files = mainapp_files(c, cache)
    print(f"      {len(main_files)} 个 js")
    targets: list[tuple[str, list[str]]] = [("main-app", main_files)]
    for app in apps:
        try:
            targets.append((app, subapp_files(c, app, cache)))
        except Exception as e:
            print(f"      ! {app}: {e}")
    print(f"      合计 {sum(len(f) for _, f in targets)} 个 js，开始下载解析 ...")

    routes: list[dict] = []
    apis: list[dict] = []
    done = 0
    total = sum(len(f) for _, f in targets)

    def work(item):
        app, url = item
        try:
            return app, url, fetch_text(c, url, cache)
        except Exception:
            return app, url, None

    items = [(a, u) for a, fs in targets for u in fs]
    with fut.ThreadPoolExecutor(max_workers=args.workers) as ex:
        for app, url, text in ex.map(work, items):
            done += 1
            if done % 40 == 0 or done == total:
                print(f"      {done}/{total}")
            if not text:
                continue
            r, a = extract(text, app, url)
            routes.extend(r)
            apis.extend(a)

    print("[4/5] 去重整理 ...")
    for m in menu_routes:
        if m["fullPath"]:
            routes.append({"app": m["app"] or "main-app", "path": m["fullPath"],
                           "kind": "menu", "src": "install_app_config"})
    for a in apps:
        base = (cfg["register"].get(a) or {}).get("appBase") or f"/app/{a}/"
        routes.append({"app": a, "path": base, "kind": "app-base", "src": "install_app_config"})

    def norm(p: str) -> str:
        """标准化：合并重复斜杠、去尾斜杠，但保留 #/ 之后的子应用深层路由。"""
        p = p.strip()
        shell, _, deep = p.partition("#")
        shell = re.sub(r"/+", "/", shell)
        shell = shell.rstrip("/") or "/"
        return shell + ("#" + deep if deep else "")

    def shell_of(p: str) -> str:
        return norm(p).split("#", 1)[0]

    uniq: dict[str, dict] = {}
    rank = {"menu": 3, "fullPath": 2, "route": 1, "redirect": 0, "app-base": -1}
    for r in routes:
        key = norm(r["path"])
        if not key or key == "/" and r["kind"] != "menu":
            continue
        cur = uniq.get(key)
        if not cur or rank.get(r["kind"], 0) > rank.get(cur["kind"], 0):
            uniq[key] = {**r, "path": key, "shell": shell_of(key)}
    route_rows = sorted(uniq.values(), key=lambda x: (x["app"], x["kind"] != "app-base", x["path"]))

    # 拼出可直接访问的 URL：主应用 /app/main-app/<path>，子应用内部走 /app/<app>/#<deep>
    for r in route_rows:
        p = r["path"]
        if r["kind"] == "app-base":
            r["url"] = args.base.rstrip("/") + p.rstrip("/") + "/"   # 子应用入口必须带尾斜杠
        elif p.startswith("/app/"):
            r["url"] = args.base.rstrip("/") + p
        else:
            r["url"] = args.base.rstrip("/") + "/app/main-app" + p
        if "#" in p and r["kind"] in ("menu", "fullPath"):
            r["app_url"] = (args.base.rstrip("/") + "/app/" + r["app"] + "/#" + p.split("#", 1)[1])
        else:
            r["app_url"] = ""

    title_of: dict[str, str] = {}
    for m in menu_routes:
        if not m["title"]:
            continue
        keys = (norm(m["fullPath"]), norm(m["path"]),
                shell_of(m["fullPath"]), shell_of(m["path"]))
        for k in keys:
            if k and k != "/":
                title_of.setdefault(k, m["title"])

    NOISE = re.compile(r"[\s\"'`)(}{]|concat|^/URL|\\")
    clean, unresolved = [], []
    for a in {a["endpoint"]: a for a in apis}.values():
        e = a["endpoint"]
        if len(e) < 2 or NOISE.search(e) or not e.startswith("/"):
            continue
        if e.endswith((".js", ".css", ".png", ".svg", ".ico", ".json", ".html")):
            continue
        if not e.isascii() or "${" in e:
            unresolved.append(a)
            continue
        clean.append(a)
    api_rows = sorted(clean, key=lambda x: x["endpoint"])

    print("[5/5] 写文件 ...")
    with open(os.path.join(out, "routes.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["app", "path", "shell", "title", "kind", "url", "app_url", "source"])
        for r in route_rows:
            w.writerow([r["app"], r["path"], r["shell"], title_of.get(r["path"], ""),
                        r["kind"], r["url"], r["app_url"], r["src"]])

    with open(os.path.join(out, "apis.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["endpoint", "method", "app", "base", "raw_url", "source"])
        for a in api_rows:
            w.writerow([a["endpoint"], a["method"], a["app"], a["base"], a["raw_url"], a["src"]])

    payload = {"apps": apps,
               "user": {k: me.get(k) for k in ("username", "user_id", "name", "is_original_pw")},
               "menu": menu_routes, "menu_templates": templates, "deployed_menu": deployed,
               "routes": route_rows, "apis": api_rows, "unresolved_apis": unresolved}
    with open(os.path.join(out, "paths.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)

    by_app: dict[str, list[dict]] = {}
    for r in route_rows:
        by_app.setdefault(r["app"], []).append(r)
    lines = ["# 平台路径清单", "",
             f"- 站点: `{args.base}`",
             f"- 账号: `{args.user}`",
             f"- 子应用: {len(apps)} 个",
             f"- 前端路由: {len(route_rows)} 条",
             f"- 后端接口: {len(api_rows)} 条", ""]
    for app in sorted(by_app):
        lines += [f"## {app} ({len(by_app[app])})", "",
                  "| 路径 | 标题 | 类型 |", "| --- | --- | --- |"]
        for r in by_app[app]:
            href = r["app_url"] or r["url"]
            lines.append(f"| [`{r['path']}`]({href}) | {title_of.get(r['path'], '')} | "
                         f"{r['kind']} |")
        lines.append("")

    if deployed:
        lines += ["## 平台菜单（已部署）", ""]
        for t in deployed:
            lines.append(f"{'  ' * t['depth']}- {t['title']} (`{t['name']}`)")
        lines.append("")

    if templates:
        lines += ["## 平台菜单模板结构（3 套预置模板）", ""]
        cur = None
        for t in templates:
            if t["tmpl"] != cur:
                cur = t["tmpl"]
                lines += [f"### {cur}", ""]
            lines.append(f"{'  ' * t['depth']}- {t['title']} (`{t['name']}`)")
        lines.append("")
    with open(os.path.join(out, "sitemap.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    print(f"\n完成: 路由 {len(route_rows)} 条 -> {out}/routes.csv")
    print(f"      接口 {len(api_rows)} 条 -> {out}/apis.csv")
    print(f"      清单     -> {out}/sitemap.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
