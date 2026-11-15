#!/usr/bin/env python3
"""把本地知识库目录导入 center 的草稿，并（默认）发布成一个版本。

为什么需要它：center 的发布入口是 Admin API（`PUT /admin/kb/draft/files/{path}` +
`POST /admin/kb/releases`），几百个文件的目录用页面点不现实。这个脚本只调**已冻结的**
接口，不新增契约。

用法：

    python3 tools/import_kb.py \
        --base http://127.0.0.1:8080 \
        --user admin --password '***' \
        --src /data/VaultRelay/Corerain-Work

    # 只看会导入什么，不写
    python3 tools/import_kb.py ... --dry-run

    # 只导入不发布
    python3 tools/import_kb.py ... --no-publish

约定：
- 目录结构原样映射成知识库路径（`知识库/硬件/xxx.md`）；
- 只导入 `knowledge.allow_markdown_only` 允许的扩展名与受支持附件；
- 单个文件超过 5 MB 跳过并报告（`knowledge.max_file_mb` 默认 5）；
- 二进制走 `content_base64`，文本走 `content`；
- 每次写入都用最新 `expected_revision`，冲突时重新取一次草稿再试一次；
- 结尾汇总：导入 / 跳过 / 失败，并给出发布结果。
"""

from __future__ import annotations

import argparse
import base64
import http.cookiejar
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

TEXT_SUFFIXES = frozenset({".md", ".markdown", ".txt"})
BINARY_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".svg", ".pdf"})
ALLOWED = TEXT_SUFFIXES | BINARY_SUFFIXES
MAX_BYTES = 5 * 1024 * 1024


class Client:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")
        jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        self.csrf: str | None = None

    def _call(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> tuple[int, dict[str, Any], dict[str, str]]:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        if self.csrf:
            request.add_header("X-CSRF-Token", self.csrf)
        try:
            with self.opener.open(request, timeout=30) as response:
                payload = response.read()
                return response.status, json.loads(payload or b"{}"), dict(response.headers)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                parsed = json.loads(raw or b"{}")
            except json.JSONDecodeError:
                parsed = {"raw": raw.decode("utf-8", "replace")}
            return exc.code, parsed, dict(exc.headers)

    def login(self, user: str, password: str) -> None:
        status, payload, _ = self._call(
            "POST", "/api/v1/admin/session", {"username": user, "password": password}
        )
        if status != 200:
            raise SystemExit(f"登录失败（HTTP {status}）：{payload}")
        self.csrf = str(payload.get("csrf_token") or "")
        if not self.csrf:
            raise SystemExit("登录成功但没有拿到 csrf_token")

    def draft(self) -> dict[str, Any]:
        status, payload, _ = self._call("GET", "/api/v1/admin/kb/draft")
        if status != 200:
            raise SystemExit(f"读取草稿失败（HTTP {status}）：{payload}")
        return payload

    def put_file(self, path: str, data: bytes, revision: int) -> tuple[int, dict[str, Any]]:
        if Path(path).suffix.lower() in TEXT_SUFFIXES:
            body: dict[str, Any] = {"content": data.decode("utf-8", "replace")}
        else:
            body = {"content_base64": base64.b64encode(data).decode("ascii")}
        body["expected_revision"] = revision
        quoted = urllib.parse.quote(path, safe="/")
        status, payload, _ = self._call("PUT", f"/api/v1/admin/kb/draft/files/{quoted}", body)
        return status, payload

    def publish(self, summary: str) -> tuple[int, dict[str, Any]]:
        status, payload, _ = self._call("POST", "/api/v1/admin/kb/releases", {"summary": summary})
        return status, payload


def collect(src: Path) -> tuple[list[Path], list[tuple[Path, str]]]:
    picked: list[Path] = []
    skipped: list[tuple[Path, str]] = []
    for path in sorted(src.rglob("*")):
        if not path.is_file():
            continue
        if any(part.startswith(".") for part in path.relative_to(src).parts):
            continue  # 隐藏文件/目录一律不导
        suffix = path.suffix.lower()
        if suffix not in ALLOWED:
            skipped.append((path, f"扩展名 {suffix or '(无)'} 不在允许列表"))
            continue
        size = path.stat().st_size
        if size > MAX_BYTES:
            skipped.append((path, f"{size / 1024 / 1024:.1f} MB 超过 5 MB"))
            continue
        picked.append(path)
    return picked, skipped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导入本地知识库目录到 center 草稿并发布")
    parser.add_argument("--base", default="http://127.0.0.1:8080", help="center 基址")
    parser.add_argument("--user", required=True)
    parser.add_argument("--password", required=True)
    parser.add_argument("--src", required=True, type=Path, help="知识库目录")
    parser.add_argument("--summary", default="", help="发布说明")
    parser.add_argument("--dry-run", action="store_true", help="只列出将要导入的文件")
    parser.add_argument("--no-publish", action="store_true", help="只导入草稿，不发布")
    args = parser.parse_args(argv)

    src: Path = args.src.expanduser()
    if not src.is_dir():
        raise SystemExit(f"目录不存在：{src}")

    picked, skipped = collect(src)
    print(f"扫描 {src}")
    print(f"  将导入 {len(picked)} 个文件，跳过 {len(skipped)} 个")
    for path, reason in skipped[:10]:
        print(f"    跳过 {path.relative_to(src)}：{reason}")
    if len(skipped) > 10:
        print(f"    …… 另有 {len(skipped) - 10} 个跳过")
    if args.dry_run:
        for path in picked[:20]:
            print(f"    {path.relative_to(src)}")
        if len(picked) > 20:
            print(f"    …… 另有 {len(picked) - 20} 个")
        return 0

    client = Client(args.base)
    client.login(args.user, args.password)
    revision = int(client.draft().get("revision") or 0)
    print(f"草稿当前 revision={revision}")

    ok = 0
    failed: list[tuple[str, str]] = []
    for index, path in enumerate(picked, start=1):
        relative = path.relative_to(src).as_posix()
        data = path.read_bytes()
        status, payload = client.put_file(relative, data, revision)
        if status == 409:
            # 版本冲突：重新取草稿再试一次
            revision = int(client.draft().get("revision") or 0)
            status, payload = client.put_file(relative, data, revision)
        if status == 200:
            revision = int(payload.get("revision") or revision)
            ok += 1
        else:
            failed.append((relative, f"HTTP {status} {payload.get('code', '')}"))
        if index % 50 == 0:
            print(f"  …… {index}/{len(picked)}（失败 {len(failed)}）")

    print(f"导入完成：成功 {ok}，失败 {len(failed)}，revision={revision}")
    for relative, reason in failed[:10]:
        print(f"    失败 {relative}：{reason}")

    if args.no_publish:
        print("按 --no-publish 跳过发布")
        return 0 if not failed else 1

    status, payload = client.publish(args.summary or f"import {ok} files")
    if status in (200, 201):
        print(f"发布成功：version={payload.get('version')} files={payload.get('file_count')}")
        return 0
    print(f"发布失败（HTTP {status}）：{payload}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
