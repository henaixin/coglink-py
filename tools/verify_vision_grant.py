#!/usr/bin/env python3
"""验证百炼临时 API Key（`st-`）能否用于 compatible-mode，并确认过期后的行为。

对应 `specs/R8-P8.md` 的 VIS-018。这是 `vision_judge` 方案的地基：官方文档只演示了
`Authorization: Bearer`，**没有明写** `/compatible-mode/v1/chat/completions` 收 `st-` token。
本脚本用同一条请求分别拿临时 key 与永久 key 各打一次，把「st- 不支持」与
「模型名/参数写错」区分开——不然一次 401 会让你误以为整个方案不成立。

只依赖标准库，不需要项目 venv：

    export DASHSCOPE_API_KEY=sk-***
    python3 tools/verify_vision_grant.py --image ./snap.jpg

    # 没有图也能先验文本链路
    python3 tools/verify_vision_grant.py --text-only

    # 只验过期行为（TTL 5 秒，约 10 秒跑完）
    python3 tools/verify_vision_grant.py --expiry-only

    # 业务空间专属域名（生产推荐，吞吐与隔离更好）
    python3 tools/verify_vision_grant.py \
        --base https://ws-xxx.cn-beijing.maas.aliyuncs.com --image ./snap.jpg

    # 新加坡地域
    python3 tools/verify_vision_grant.py --region intl

地域与账号是绑死的：中国大陆用华北2（北京）`dashscope.aliyuncs.com`，
国际站（新加坡/美国/香港）是另一套账号与 key，两边不能混用。
`coding.` / `token-plan.` 开头的域名只给 Claude Code 之类交互式工具用，**不要拿来做后端服务**。

输出是逐项 PASS/FAIL 表加一句结论。退出码：0 全过 / 1 有 FAIL / 2 参数或环境错误。

**脚本不会打印任何完整凭据**：临时 key 只显示前 5 位 + `****`。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

BASE_HOST: dict[str, str] = {
    "cn": "https://dashscope.aliyuncs.com",
    "intl": "https://dashscope-intl.aliyuncs.com",
}

MIME_BY_SUFFIX: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}

PROMPT = "这张图里有什么？用不超过十个字回答。"


# --------------------------------------------------------------------- 传输


@dataclass(frozen=True, slots=True)
class HttpResult:
    status: int
    body: dict[str, object] | None
    raw: str
    elapsed_ms: int

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def error(self) -> str:
        """稳定的错误摘要：`code: message`，没有就返回前 160 字符原文。"""
        if self.body is not None:
            code = self.body.get("code") or self.body.get("error")
            message = self.body.get("message") or self.body.get("msg")
            if code or message:
                return f"{code or '?'}: {message or '?'}"
        return (self.raw or "<空响应>")[:160]


def _open(args: argparse.Namespace, request: urllib.request.Request) -> HttpResult:
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({} if args.no_proxy else urllib.request.getproxies())
    )
    started = time.monotonic()
    try:
        with opener.open(request, timeout=args.timeout) as response:
            status = response.status
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read().decode("utf-8", errors="replace")
    except urllib.error.URLError as exc:
        # 连不上不是「不支持 st-」，要单独报出来，否则会被误读成鉴权失败。
        raise SystemExit(f"连不上 {request.full_url}：{exc.reason}") from exc
    elapsed_ms = int((time.monotonic() - started) * 1000)
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        body = None
    return HttpResult(status, body if isinstance(body, dict) else None, raw, elapsed_ms)


def post_json(
    args: argparse.Namespace, url: str, token: str, payload: dict[str, object] | None
) -> HttpResult:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b""
    request = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    return _open(args, request)


# --------------------------------------------------------------------- 请求体


def data_url(image: Path) -> str:
    mime = MIME_BY_SUFFIX.get(image.suffix.lower())
    if mime is None:
        raise SystemExit(f"不认识的图片后缀 {image.suffix}，支持：{'、'.join(MIME_BY_SUFFIX)}")
    payload = base64.b64encode(image.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{payload}"


def comprehension_payload(model: str, image_url: str | None) -> dict[str, object]:
    """compatible-mode（OpenAI 兼容）的一轮对话。"""
    content: list[dict[str, object]] = []
    if image_url is not None:
        content.append({"type": "image_url", "image_url": {"url": image_url}})
    content.append({"type": "text", "text": PROMPT})
    return {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "max_tokens": 32,
        "temperature": 0,
    }


def native_payload(model: str, image_url: str) -> dict[str, object]:
    """DashScope 原生 multimodal-generation 的一轮对话（compatible-mode 不通时的退路）。"""
    return {
        "model": model,
        "input": {
            "messages": [
                {
                    "role": "user",
                    "content": [{"image": image_url}, {"text": PROMPT}],
                }
            ]
        },
        "parameters": {"max_tokens": 32, "temperature": 0},
    }


def reply_text(result: HttpResult) -> str:
    """从两种响应形态里抠出模型回答，抠不到就给空串。"""
    if result.body is None:
        return ""
    choices = result.body.get("choices")
    if isinstance(choices, list) and choices:
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            return message["content"]
    output = result.body.get("output")
    if isinstance(output, dict):
        if isinstance(output.get("text"), str):
            return output["text"]
        choices = output.get("choices")
        if isinstance(choices, list) and choices:
            content = choices[0].get("message", {}).get("content")
            if isinstance(content, list) and content:
                first = content[0]
                if isinstance(first, dict) and isinstance(first.get("text"), str):
                    return first["text"]
    return ""


# --------------------------------------------------------------------- 检查


@dataclass(slots=True)
class Check:
    name: str
    ok: bool
    detail: str


def mask(token: str) -> str:
    return f"{token[:5]}****" if len(token) > 5 else "****"


def mint_grant(
    args: argparse.Namespace, base: str, permanent: str, ttl: int
) -> tuple[str, int] | None:
    """用永久 key 换一把临时 key，返回 (token, expires_at)；失败返回 None。"""
    result = post_json(args, f"{base}/api/v1/tokens?expire_in_seconds={ttl}", permanent, None)
    if not result.ok or result.body is None:
        print(f"  换临时 key 失败：HTTP {result.status} {result.error()}", file=sys.stderr)
        return None
    token = result.body.get("token")
    expires_at = result.body.get("expires_at")
    if not isinstance(token, str) or not isinstance(expires_at, int):
        print(f"  换临时 key 的响应形状不对：{result.raw[:200]}", file=sys.stderr)
        return None
    return token, expires_at


def _brief(result: HttpResult) -> str:
    """一行结果摘要：状态码 + 耗时 + 回答（截断）。"""
    answer = reply_text(result)[:40]
    return f"HTTP {result.status}，{result.elapsed_ms} ms，回答：{answer}"


def check_comprehension(
    args: argparse.Namespace,
    base: str,
    token: str,
    model: str,
    image_url: str | None,
    label: str,
) -> Check:
    url = f"{base}/compatible-mode/v1/chat/completions"
    result = post_json(args, url, token, comprehension_payload(model, image_url))
    if result.ok:
        return Check(label, True, _brief(result))
    return Check(label, False, f"HTTP {result.status}，{result.error()}")


def check_native(args: argparse.Namespace, base: str, token: str, model: str, image: str) -> Check:
    label = "临时 key → 原生 multimodal-generation"
    url = f"{base}/api/v1/services/aigc/multimodal-generation/generation"
    result = post_json(args, url, token, native_payload(model, image))
    if result.ok:
        return Check(label, True, _brief(result))
    return Check(label, False, f"HTTP {result.status}，{result.error()}")


def check_expiry(args: argparse.Namespace, base: str, permanent: str, text_model: str) -> Check:
    """TTL 到点后必须 401；「立刻用能用、过期后用被拒」两条都验才算通过。"""
    minted = mint_grant(args, base, permanent, args.expiry_ttl)
    if minted is None:
        return Check("临时 key 过期行为", False, "换临时 key 失败")
    token, _ = minted
    url = f"{base}/compatible-mode/v1/chat/completions"
    payload = comprehension_payload(text_model, None)

    fresh = post_json(args, url, token, payload)
    if not fresh.ok:
        return Check(
            "临时 key 过期行为",
            False,
            f"TTL {args.expiry_ttl}s 内就已经不可用（HTTP {fresh.status}），无法验证过期语义",
        )

    wait_s = args.expiry_ttl + 2
    print(f"  等待 {wait_s}s 让临时 key 自然过期……", flush=True)
    time.sleep(wait_s)

    stale = post_json(args, url, token, payload)
    if stale.status == 401:
        return Check(
            "临时 key 过期行为",
            True,
            f"TTL {args.expiry_ttl}s 内 HTTP 200 → 过期后 HTTP 401（{stale.error()}）",
        )
    return Check("临时 key 过期行为", False, f"过期后仍是 HTTP {stale.status}，与预期 401 不符")


def resolve_image(args: argparse.Namespace) -> str:
    """把 `--image-url` 或 `--image` 统一成可以塞进请求体的图片地址。"""
    if args.image_url:
        return str(args.image_url)
    if args.image is None:
        raise SystemExit("要么给 --image/--image-url，要么显式加 --text-only")
    return data_url(args.image)


def print_checks(checks: list[Check]) -> None:
    width = max((len(item.name) for item in checks), default=10)
    for item in checks:
        mark = "PASS" if item.ok else "FAIL"
        print(f"  [{mark}] {item.name.ljust(width)}  {item.detail}")


# --------------------------------------------------------------------- 结论


def verdict(checks: list[Check]) -> tuple[str, int]:
    """把检查结果翻译成一句可执行的话，而不是让用户自己猜。

    关键是把三种失败分开：`st-` 不兼容 / 图片请求本身有错 / key 或地域有错。
    混在一起报「鉴权失败」，会让人把模型 ID 写错当成方案不成立。
    """
    by_name = {item.name: item for item in checks}
    text = by_name.get("临时 key → compatible-mode（纯文本）")
    vision = next((item for item in checks if "图片" in item.name), None)
    control = by_name.get("对照：永久 key → compatible-mode（同一请求）")
    native = by_name.get("临时 key → 原生 multimodal-generation")

    if text is not None and text.ok and (vision is None or vision.ok):
        return (
            "结论：`st-` 临时 key 可用于 compatible-mode，方案地基成立。\n"
            "      → 按 specs/R8-P8.md §1.4 实现：TTL 600、重签阈值 180。"
        ), 0

    if text is not None and text.ok and vision is not None and not vision.ok:
        if control is not None and control.ok:
            return (
                "结论：纯文本通、图片不通，且永久 key 能看图 —— `st-` 在图片链路下受限。\n"
                "      退路 1：改用原生 multimodal-generation 端点（对比上面的检查项）。\n"
                "      退路 2：放弃临时 key，回到「key 长期在 edge」的方案 —— "
                "与 §1.4 冲突，需重新评估。"
            ), 1
        return (
            "结论：纯文本通，**图片请求本身失败**（`st-` 无罪）。\n"
            "      按上面那行的错误码查：模型 ID 是否开通（--vision-model）、图片格式是否被接受、\n"
            "      是否超额度。换一张更小的 jpg 再试一次能快速排除格式问题。"
        ), 1

    if text is not None and not text.ok and control is not None and control.ok:
        lines = [
            "结论：**永久 key 能通、临时 key 不通** —— `st-` 不被 compatible-mode 接受。",
            "      这不是模型名或参数写错，是鉴权方式不兼容。两条退路：",
            "      1) 改用 DashScope 原生 multimodal-generation 端点（见上面的检查项）；",
            "      2) 临时 key 只用于原生端点、compatible-mode 走永久 key ——",
            "         但那样 key 就必须长期在 edge 上，与 §1.4 的约束冲突，等于回到旧方案。",
        ]
        if native is not None and native.ok:
            lines.append("      上面的原生端点检查是 PASS，说明退路 1 可走。")
        return "\n".join(lines), 1

    if text is not None and not text.ok and (control is None or not control.ok):
        return (
            "结论：**永久 key 也不通** —— 先别怀疑 `st-`，是更前面的东西错了。\n"
            "      依次检查：key 是否属于这个地域（--region）、模型 ID 是否在账号里开通、\n"
            "      是否欠费或超出配额。把上面的错误码贴给百炼工单能直接定位。"
        ), 1

    return "结论：结论不明确，看上面逐项结果。", 1


# --------------------------------------------------------------------- 入口


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="verify-vision-grant",
        description="验证百炼临时 API Key（st-）能否用于 compatible-mode（R8-P8 VIS-018）。",
    )
    parser.add_argument(
        "--region",
        choices=sorted(BASE_HOST),
        default="cn",
        help="地域，默认 cn（中国大陆=北京）。用了 --base 时忽略",
    )
    parser.add_argument(
        "--base",
        help=(
            "自定义 Base URL，覆盖 --region。生产建议用业务空间专属域名，"
            "如 https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com"
        ),
    )
    parser.add_argument(
        "--key-env",
        default="DASHSCOPE_API_KEY",
        help="永久 key 所在环境变量名，默认 DASHSCOPE_API_KEY",
    )
    parser.add_argument(
        "--ttl", type=int, default=600, help="临时 key 的 TTL 秒，范围 1..1800，默认 600"
    )
    parser.add_argument(
        "--text-model", default="qwen-plus", help="纯文本检查用的模型，默认 qwen-plus"
    )
    parser.add_argument(
        "--vision-model", default="qwen3-vl-plus", help="图片检查用的模型，默认 qwen3-vl-plus"
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--image", type=Path, help="本地图片，会转成 base64 data URL")
    source.add_argument(
        "--image-url", help="公网可访问的图片 URL（顺带验证阿里云能不能拉到这张图）"
    )
    parser.add_argument("--text-only", action="store_true", help="只验纯文本链路，不需要图片")
    parser.add_argument("--expiry-only", action="store_true", help="只验临时 key 的过期行为")
    parser.add_argument("--expiry-ttl", type=int, default=5, help="过期检查用的 TTL 秒，默认 5")
    parser.add_argument("--timeout", type=float, default=60.0, help="单次请求超时秒，默认 60")
    parser.add_argument("--no-proxy", action="store_true", help="忽略 HTTP(S)_PROXY 环境变量")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    permanent = os.environ.get(args.key_env, "").strip()
    if not permanent:
        print(f"缺少环境变量 {args.key_env}（永久 key）", file=sys.stderr)
        return 2
    if not 1 <= args.ttl <= 1800:
        print(f"--ttl 必须在 1..1800，实际 {args.ttl}", file=sys.stderr)
        return 2
    if not args.text_only and not args.expiry_only and not args.image and not args.image_url:
        print("要么给 --image/--image-url，要么显式加 --text-only", file=sys.stderr)
        return 2

    if args.base:
        base = args.base.rstrip("/")
        if not base.startswith("https://"):
            print(f"--base 必须是 https，实际 {base}", file=sys.stderr)
            return 2
        print(f"Base URL：{base}（自定义）", flush=True)
    else:
        base = BASE_HOST[args.region]
        print(f"地域：{args.region}（{base}）", flush=True)
    checks: list[Check] = []

    if not args.expiry_only:
        minted = mint_grant(args, base, permanent, args.ttl)
        if minted is None:
            print("\n换不到临时 key，后面的检查没有意义，先修这一步。", file=sys.stderr)
            return 1
        token, expires_at = minted
        left = expires_at - int(time.time())
        checks.append(Check("换临时 key", True, f"{mask(token)}，{left}s 后过期"))

        checks.append(
            check_comprehension(
                args, base, token, args.text_model, None, "临时 key → compatible-mode（纯文本）"
            )
        )

        if not args.text_only:
            image = resolve_image(args)
            label = "临时 key → compatible-mode（图片）"
            checks.append(check_comprehension(args, base, token, args.vision_model, image, label))
            if not checks[-1].ok:
                # 对照实验 + 退路：这两条决定「是 st- 的问题，还是别的问题」。
                checks.append(
                    check_comprehension(
                        args,
                        base,
                        permanent,
                        args.vision_model,
                        image,
                        "对照：永久 key → compatible-mode（同一请求）",
                    )
                )
                checks.append(check_native(args, base, token, args.vision_model, image))

    if not args.text_only:
        checks.append(check_expiry(args, base, permanent, args.text_model))

    print("\n检查结果：")
    print_checks(checks)

    message, code = verdict(checks)
    print(f"\n{message}")
    return code


if __name__ == "__main__":
    sys.exit(main())
