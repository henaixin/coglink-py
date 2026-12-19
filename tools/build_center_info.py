#!/usr/bin/env python3
"""Generate a v2 `center-info.yaml` export manifest for one center.

Contract: `docs/delivery/package-contract-v2.md` §4.

The deployment template records the center identity, URLs and CA.
It is written with mode 0600 inside
a 0700 parent directory (when this tool creates the parent).
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
import tomllib
from contextlib import suppress
from pathlib import Path
from typing import Any, Final
from urllib.parse import SplitResult, urlsplit

import yaml

from coglink.common.ids import new_ulid
from coglink.common.time import utc_now_rfc3339

ROOT: Final = Path(__file__).resolve().parents[1]
DEFAULT_OUT: Final = ROOT / "data" / "center-info.yaml"
SCHEMA: Final = "coglink.center-info/v1"
API_VERSION: Final = "v1"
TOKEN_TEMPLATE: Final = {
    "edge_enroll": "__EDGE_ENROLL_TOKEN__",
    "admin_token": "__ADMIN_TOKEN__",
    "admin_passwd": "coglink",
}

TEMPLATE_FILENAME: Final = DEFAULT_OUT.name

_ULID_RE: Final = re.compile(r"[0-7][0-9A-HJKMNP-TV-Z]{25}")
_VERSION_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
_PEM_CERT_RE: Final = re.compile(
    r"-----BEGIN CERTIFICATE-----\s*(?P<body>.+?)\s*-----END CERTIFICATE-----",
    re.DOTALL,
)
_PRIVATE_KEY_MARKERS: Final = (
    "-----BEGIN PRIVATE KEY-----",
    "-----BEGIN RSA PRIVATE KEY-----",
    "-----BEGIN EC PRIVATE KEY-----",
)


class CenterInfoError(RuntimeError):
    """An input or output path violates the center-info contract."""


def _read_text(path: Path, label: str) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise CenterInfoError(f"缺少{label}：{path}") from None
    except OSError as exc:
        raise CenterInfoError(f"无法读取{label}：{path}（{exc.strerror or exc}）") from None
    if not text.strip():
        raise CenterInfoError(f"{label}为空：{path}")
    return text


def _validate_center_yaml(path: Path) -> None:
    text = _read_text(path, "center.yaml")
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError:
        raise CenterInfoError(f"center.yaml 解析失败：{path}") from None
    if not isinstance(loaded, dict):
        raise CenterInfoError(f"center.yaml 必须是映射：{path}")


def _parse_public_url(value: str) -> SplitResult:
    url = value.strip()
    if not url or any(char.isspace() for char in url):
        raise CenterInfoError("public URL 不合法：必须是非空绝对 https URL")
    try:
        split = urlsplit(url)
        # Accessing `.port` also validates the port range.
        _ = split.port
    except ValueError:
        raise CenterInfoError("public URL 不合法：端口无效") from None
    if split.scheme != "https" or not split.netloc:
        raise CenterInfoError("public URL 必须是绝对 https://")
    if split.username is not None or split.password is not None:
        raise CenterInfoError("public URL 不得包含用户名或密码")
    if split.query or split.fragment:
        raise CenterInfoError("public URL 不得包含 query 或 fragment")
    if split.path not in {"", "/"}:
        raise CenterInfoError("public URL 不得包含路径；导出器会按固定路径派生 URL")
    return split


def _read_ca_pem(path: Path) -> str:
    text = _read_text(path, "CA 文件")
    if any(marker in text for marker in _PRIVATE_KEY_MARKERS):
        raise CenterInfoError(f"CA 文件不得包含私钥：{path}")
    if _PEM_CERT_RE.search(text) is None:
        raise CenterInfoError(f"CA 文件缺少 PEM CERTIFICATE 块：{path}")
    return text.rstrip("\n") + "\n"


def _center_id(value: str | None) -> str:
    if value is None:
        return new_ulid()
    candidate = value.strip()
    if _ULID_RE.fullmatch(candidate.upper()) is None:
        raise CenterInfoError("center-id 必须是 26 字符 ULID")
    return candidate


def _validate_version(value: str) -> str:
    version = value.strip()
    if not version or _VERSION_RE.fullmatch(version) is None or ".." in version:
        raise CenterInfoError(f"版本号不合法：{value!r}")
    return version


def pyproject_version(root: Path | None = None) -> str:
    if root is None:
        root = ROOT
    path = root / "pyproject.toml"
    try:
        with path.open("rb") as handle:
            loaded = tomllib.load(handle)
    except FileNotFoundError:
        raise CenterInfoError(f"缺少 pyproject.toml：{path}") from None
    except (OSError, tomllib.TOMLDecodeError):
        raise CenterInfoError(f"无法读取版本：{path}") from None
    project = loaded.get("project")
    version = project.get("version") if isinstance(project, dict) else None
    if not isinstance(version, str) or not version.strip():
        raise CenterInfoError(f"pyproject.toml 缺少 project.version：{path}")
    return _validate_version(version)


def _derived_server(split: SplitResult) -> dict[str, str]:
    netloc = split.netloc
    return {
        "public_url": split.geturl(),
        "client_ws_url": f"wss://{netloc}/ws/v1/client",
        "edge_ws_url": f"wss://{netloc}/ws/v1/edge",
        "api_url": f"https://{netloc}/api/v1",
        "edge_enroll_url": f"https://{netloc}/api/v1/edge/enroll",
    }


def package_template(data: dict[str, Any]) -> str:
    """Serialize only the deployment template fields approved for distribution."""
    try:
        server = _derived_server(_parse_public_url(data["server"]["public_url"]))
        tls = data["tls"]
        pem = tls["ca_pem"]
        version = _validate_version(data["version"])
        center_id = _center_id(data["center_id"])
        generated_at = data["generated_at"]
    except (KeyError, TypeError, AttributeError):
        raise CenterInfoError("center-info 模板缺少必填字段") from None
    if (
        data.get("schema") != SCHEMA
        or data.get("api_version") != API_VERSION
        or data.get("tokens") != TOKEN_TEMPLATE
        or data.get("server") != server
        or data.get("center_id") is None
        or not isinstance(generated_at, str)
        or re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", generated_at) is None
        or tls.get("verify") is not True
        or not isinstance(pem, str)
        or re.fullmatch(
            r"(?:\s*-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+"
            r"-----END CERTIFICATE-----\s*)+", pem
        ) is None
    ):
        raise CenterInfoError("center-info 必须使用占位符模板、派生地址及 PEM CA")
    return yaml.safe_dump(
        {
            "schema": SCHEMA,
            "center_id": center_id,
            "version": version,
            "api_version": API_VERSION,
            "generated_at": generated_at,
            "server": server,
            "tls": {"verify": True, "ca_pem": pem},
            "tokens": TOKEN_TEMPLATE,
        },
        allow_unicode=True,
        sort_keys=False,
    )


def _ensure_parent(path: Path) -> None:
    parent = path.parent
    missing: list[Path] = []
    probe = parent
    while not probe.exists():
        missing.append(probe)
        if probe.parent == probe:
            break
        probe = probe.parent
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    for created in missing:
        os.chmod(created, 0o700)


def _write_private(path: Path, text: str) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        os.chmod(temporary, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def build_center_info(
    *,
    center_yaml: Path,
    public_url: str,
    ca_file: Path,
    out: Path = DEFAULT_OUT,
    version: str | None = None,
    center_id: str | None = None,
    force: bool = False,
) -> Path:
    """Validate inputs, write `center-info.yaml`, and return its path."""
    split = _parse_public_url(public_url)
    _validate_center_yaml(center_yaml.expanduser())

    destination = out.expanduser()
    existing = None
    if destination.exists() or destination.is_symlink():
        if destination.is_dir():
            raise CenterInfoError(f"输出路径是目录：{destination}")
        if not force:
            raise CenterInfoError(f"center-info.yaml 已存在；如需覆盖请加 --force：{destination}")
        if destination.is_file() and not destination.is_symlink():
            with suppress(OSError, UnicodeError, yaml.YAMLError):
                existing = yaml.safe_load(destination.read_text(encoding="utf-8"))
    if isinstance(existing, dict) and existing.get("schema") == SCHEMA:
        existing_id = existing.get("center_id")
        if center_id is None and isinstance(existing_id, str) and _ULID_RE.fullmatch(existing_id):
            center_id = existing_id

    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "center_id": _center_id(center_id),
        "version": _validate_version(version) if version is not None else pyproject_version(),
        "api_version": API_VERSION,
        "generated_at": utc_now_rfc3339(),
        "server": _derived_server(split),
        "tls": {
            "verify": True,
            "ca_pem": _read_ca_pem(ca_file.expanduser()),
        },
        "tokens": TOKEN_TEMPLATE,
    }

    if isinstance(existing, dict) and isinstance(existing.get("generated_at"), str):
        previous = {**payload, "generated_at": existing["generated_at"]}
        if existing == previous:
            payload = previous

    try:
        _ensure_parent(destination)
        _write_private(destination, yaml.safe_dump(payload, allow_unicode=True, sort_keys=False))
    except OSError as exc:
        raise CenterInfoError(
            f"无法写入 center-info.yaml：{destination}（{exc.strerror or exc}）"
        ) from None
    return destination


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成 v2 center-info.yaml 导出清单")
    parser.add_argument("--center-yaml", type=Path, required=True)
    parser.add_argument("--public-url", required=True, help="例如 https://host:8083")
    parser.add_argument("--ca-file", type=Path, required=True)
    parser.add_argument(
        "--version", default=None, help="默认读取 pyproject.toml 的 project.version"
    )
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--center-id", default=None, help="26 字符 ULID；省略则生成新值")
    parser.add_argument("--force", action="store_true", help="允许覆盖已有 center-info.yaml")
    args = parser.parse_args(argv)

    try:
        path = build_center_info(
            center_yaml=args.center_yaml,
            public_url=args.public_url,
            ca_file=args.ca_file,
            out=args.out,
            version=args.version,
            center_id=args.center_id,
            force=args.force,
        )
    except CenterInfoError as exc:
        print(f"xx {exc}", file=sys.stderr)
        return 1
    print(f"center-info: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
