#!/usr/bin/env python3
"""Build the v2 per-architecture CogLink center delivery package.

Contract: `docs/delivery/package-contract-v2.md` §2, §3.1, §7 and §10.

The package is one zip per architecture:

    CogLink-Center-<version>-linux-<arch>.zip
    └── CogLink-Center-<version>-linux-<arch>/
        ├── center.yaml.example
        ├── compose.yaml
        ├── data/ (empty)
        ├── images/
        │   ├── coglink-center-<version>-linux-<arch>.tar
        │   └── certs/
        │       ├── coglink-center-ca.crt
        │       └── center-info.yaml (site releases)
        ├── install.sh
        ├── manifest.json
        ├── SHA256SUMS
        └── uninstall.sh

Tests always pass `--image-tar`; Docker is only invoked when the caller explicitly
allows the build path. The supplied tar must contain an image tag matching the
rendered compose file (`image:`); this tool does not inspect tar metadata.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

import yaml

ROOT: Final = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.build_center_info import (  # noqa: E402
    TEMPLATE_FILENAME,
    CenterInfoError,
    package_template,
)

CENTER_DIR: Final = ROOT / "ops" / "docker" / "center"
CA_SOURCE: Final = ROOT / "ops" / "packaging" / "certs" / "coglink-center-ca.crt"
COMPOSE_BY_ARCH: Final[dict[str, str]] = {
    "amd64": "compose-amd64.yaml",
    "arm64": "compose-arm64.yaml",
}
PLATFORM_BY_ARCH: Final[dict[str, str]] = {
    "amd64": "linux-amd64",
    "arm64": "linux-arm64",
}
DOCKER_PLATFORM_BY_ARCH: Final[dict[str, str]] = {
    "amd64": "linux/amd64",
    "arm64": "linux/arm64",
}
FORBIDDEN_NAMES: Final[frozenset[str]] = frozenset(
    {
        "Dockerfile",
        "pyproject.toml",
        "uv.lock",
        "edge.yaml",
        "client.yaml",
        "admin.yaml",
        "center-info.yaml",
        "credentials.txt",
        "secret_key",
        "device.json",
        "install_id",
    }
)
FORBIDDEN_DIRS: Final[frozenset[str]] = frozenset(
    {"src", "migrations", ".git", "__pycache__", "tests", "state"}
)
FORBIDDEN_SUFFIXES: Final[tuple[str, ...]] = (".pem", ".key", ".pyc", ".log", ".jsonl")
FORBIDDEN_TEXT: Final[tuple[bytes, ...]] = (
    b"BEGIN RSA PRIVATE KEY",
    b"BEGIN PRIVATE KEY",
    b"BEGIN EC PRIVATE KEY",
)
TEXT_SUFFIXES: Final[frozenset[str]] = frozenset(
    {".crt", ".json", ".md", ".sh", ".txt", ".yaml", ".yml"}
)
PEM_CERT_PATTERN: Final = re.compile(
    r"-----BEGIN CERTIFICATE-----\s*.+?\s*-----END CERTIFICATE-----",
    re.DOTALL,
)
PRIVATE_KEY_MARKERS: Final[tuple[str, ...]] = (
    "-----BEGIN PRIVATE KEY-----",
    "-----BEGIN RSA PRIVATE KEY-----",
    "-----BEGIN EC PRIVATE KEY-----",
)
CENTER_CA_PATH: Final = "images/certs/coglink-center-ca.crt"
CENTER_TEMPLATE_PATH: Final = f"images/certs/{TEMPLATE_FILENAME}"
CLIENT_TOKEN_BYTES: Final = re.compile(rb"client-[0-9a-f]{32}", re.IGNORECASE)

CENTER_DIRECTORIES: Final = frozenset({"data", "images", "images/certs"})

SCRIPT_FILES: Final[tuple[str, ...]] = (
    "install.sh",
    "uninstall.sh",
)
EXPECTED_PAYLOAD: Final[tuple[str, ...]] = (
    "compose.yaml",
    *SCRIPT_FILES,
    "center.yaml.example",
    CENTER_CA_PATH,
)


class PackageError(RuntimeError):
    """A package input or resulting tree violates the v2 center contract."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _commit() -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    value = result.stdout.strip()
    return value or "unknown"


def _built_at() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _validate_version(version: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", version) or ".." in version:
        raise PackageError(f"版本号不合法：{version!r}")
    return version


def _validate_public_url(public_url: str) -> str:
    value = public_url.strip()
    if not value.startswith("https://"):
        raise PackageError(f"public_url 必须是 https://host[:port]：{public_url!r}")
    authority = value.removeprefix("https://")
    if (
        not authority
        or any(char in authority for char in "/?#@\\")
        or any(char.isspace() for char in value)
        or authority.endswith(":")
    ):
        raise PackageError(f"public_url 只允许 https://host[:port]：{public_url!r}")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise PackageError(f"public_url 端口不合法：{public_url!r}") from exc
    if (
        parsed.scheme != "https"
        or parsed.netloc != authority
        or parsed.hostname is None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise PackageError(f"public_url 只允许 https://host[:port]：{public_url!r}")
    if port is not None and not 1 <= port <= 65535:
        raise PackageError(f"public_url 端口越界：{public_url!r}")
    return value


def _validate_pem_certificate(path: Path) -> None:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PackageError(f"无法读取 CA 证书：{path}") from exc
    if any(marker in text for marker in PRIVATE_KEY_MARKERS):
        raise PackageError(f"CA 证书不得包含私钥：{path}")
    blocks = PEM_CERT_PATTERN.findall(text)
    if not blocks:
        raise PackageError(f"CA 证书不是 PEM 格式：{path}")
    for block in blocks:
        try:
            der = ssl.PEM_cert_to_DER_cert(block)
        except (ValueError, UnicodeEncodeError) as exc:
            raise PackageError(f"CA 证书不是有效的 PEM：{path}") from exc
        if not der:
            raise PackageError(f"CA 证书为空：{path}")


def _render_public_url(example: str, public_url: str) -> str:
    pattern = re.compile(r"(?m)^(?P<prefix>[ \t]*public_url:[ \t]*).*$")
    matches = list(pattern.finditer(example))
    if len(matches) != 1:
        raise PackageError(
            f"center.yaml.example 必须且只能有一个 server.public_url 行（实际 {len(matches)} 个）"
        )
    return pattern.sub(lambda match: f'{match.group("prefix")}"{public_url}"', example, count=1)


def _resolve_source(path: Path, label: str) -> Path:
    if not path.is_file():
        raise PackageError(f"缺少{label}：{path}")
    if path.stat().st_size <= 0:
        raise PackageError(f"{label}为空：{path}")
    return path


def _render(text: str, version: str, platform: str) -> str:
    return text.replace("@VERSION@", version).replace("@ARCH@", platform)


def _read_rendered(path: Path, version: str, platform: str) -> str:
    return _render(path.read_text(encoding="utf-8"), version, platform)


def _compose_image(compose: str) -> str:
    matches = re.findall(r"(?m)^[ \t]*image:[ \t]*([^\s#]+)", compose)
    if len(matches) != 1:
        raise PackageError(f"compose.yaml 必须且只能有一个 image:（实际 {len(matches)} 个）")
    return matches[0]


def _assert_compose(compose: str) -> str:
    if re.search(r"(?m)^[ \t]*build[ \t]*:", compose):
        raise PackageError("compose.yaml 不得包含 build:（目标机不能有构建上下文）")
    return _compose_image(compose)


def _find_forbidden(root: Path, *, allow_template: bool = False) -> list[str]:
    findings: list[str] = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        parts = set(relative.parts[:-1])
        name = path.name
        if path.is_dir():
            if name in FORBIDDEN_DIRS:
                findings.append(relative.as_posix() + "/")
            continue
        is_template = allow_template and relative == Path(CENTER_TEMPLATE_PATH)
        if (
            (name in FORBIDDEN_NAMES and not is_template)
            or name == ".env"
            or name.startswith(".env.")
            or parts & FORBIDDEN_DIRS
        ):
            findings.append(relative.as_posix())
        elif name.endswith(FORBIDDEN_SUFFIXES):
            findings.append(relative.as_posix())
            continue
        if path.suffix.lower() in TEXT_SUFFIXES:
            try:
                payload = path.read_bytes()
            except OSError as exc:
                raise PackageError(f"无法读取待检查文件 {relative}：{exc}") from exc
            if any(marker in payload for marker in FORBIDDEN_TEXT) or CLIENT_TOKEN_BYTES.search(
                payload
            ):
                findings.append(relative.as_posix())
    return sorted(set(findings))


def assert_no_forbidden(root: Path, *, allow_template: bool = False) -> None:
    """Reject source trees, private keys, runtime state and other v2-forbidden files."""
    findings = _find_forbidden(root, allow_template=allow_template)
    if findings:
        raise PackageError("包内出现禁止内容：" + ", ".join(findings))


def _expected_tree(stem: str, image_name: str) -> set[str]:
    base = f"{stem}/"
    return {
        f"{base}{relative}"
        for relative in (
            f"images/{image_name}",
            *EXPECTED_PAYLOAD,
            "manifest.json",
            "SHA256SUMS",
        )
    }


def _assert_exact_tree(
    package: Path, stem: str, image_name: str, *, include_template: bool = False
) -> None:
    actual = {
        path.relative_to(package.parent).as_posix() for path in package.rglob("*") if path.is_file()
    }
    expected = _expected_tree(stem, image_name)
    if include_template:
        expected.add(f"{stem}/{CENTER_TEMPLATE_PATH}")
    directories = {
        path.relative_to(package).as_posix() for path in package.rglob("*") if path.is_dir()
    }
    if directories != CENTER_DIRECTORIES:
        raise PackageError("包目录集不符合 v2 center 契约")
    if actual != expected:
        raise PackageError(
            "包文件集不符合 v2 center 契约："
            f"多 {sorted(actual - expected)}，缺 {sorted(expected - actual)}"
        )


def _manifest_files(package: Path) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    for path in sorted(package.rglob("*")):
        if not path.is_file() or path.name in {"manifest.json", "SHA256SUMS"}:
            continue
        relative = path.relative_to(package).as_posix()
        mode = stat.S_IMODE(path.stat().st_mode)
        entries.append(
            {
                "path": relative,
                "size": path.stat().st_size,
                "sha256": _sha256(path),
                "mode": f"{mode:04o}",
            }
        )
    return entries


def _write_manifest(package: Path, *, version: str, platform: str, image: str) -> None:
    payload = {
        "schema": "coglink.package/v2",
        "component": "center",
        "version": version,
        "center_id": None,
        "api_version": "v1",
        "platform": platform,
        "image": image,
        "built_at": _built_at(),
        "commit": _commit(),
        "reproducible": False,
        "secrets": {"embedded": False, "rotation": "none"},
        "files": _manifest_files(package),
    }
    (package / "manifest.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (package / "manifest.json").chmod(0o644)


def _write_checksums(package: Path) -> None:
    lines = [
        f"{_sha256(path)}  {path.relative_to(package).as_posix()}"
        for path in sorted(package.rglob("*"))
        if path.is_file() and path.name != "SHA256SUMS"
    ]
    (package / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (package / "SHA256SUMS").chmod(0o644)


def _zip_package(staging: Path, package: Path, archive: Path) -> Path:
    temporary = archive.with_name(archive.name + ".tmp")
    with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as bundle:
        # Only the runtime directory needs an explicit entry. The other directories
        # are implied by their files, and checksums cover files only.
        data_entry = zipfile.ZipInfo(f"{package.name}/data/")
        data_entry.create_system = 3
        data_entry.external_attr = ((stat.S_IFDIR | 0o755) << 16) | 0x10
        bundle.writestr(data_entry, b"")
        for path in sorted(package.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(staging).as_posix()
            info = zipfile.ZipInfo(relative, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | stat.S_IMODE(path.stat().st_mode)) << 16
            with path.open("rb") as source, bundle.open(info, "w") as destination:
                shutil.copyfileobj(source, destination, 1024 * 1024)
    os.replace(temporary, archive)
    return archive


def _save_with_docker(
    *, arch: str, image: str, version: str, destination: Path, root: Path
) -> None:
    docker_platform = DOCKER_PLATFORM_BY_ARCH[arch]
    dockerfile = root / "ops" / "docker" / "Dockerfile"
    _resolve_source(dockerfile, "Dockerfile")
    commands = (
        [
            "docker",
            "buildx",
            "build",
            "--platform",
            docker_platform,
            "--load",
            "-f",
            str(dockerfile),
            "-t",
            image,
            str(root),
        ],
        [
            "docker",
            "run",
            "--rm",
            "--platform",
            docker_platform,
            "--entrypoint",
            "python",
            image,
            "-c",
            "from importlib.metadata import version; import subprocess, sys; "
            "command = [sys.executable, '-m', 'coglink.center', '--version']; "
            "actual = subprocess.check_output(command, text=True).strip(); "
            "assert actual == version('coglink') == sys.argv[1]; print(actual)",
            version,
        ],
        ["docker", "save", image, "-o", str(destination)],
    )
    for command in commands:
        try:
            subprocess.run(command, cwd=root, check=True)
        except FileNotFoundError as exc:
            raise PackageError("未找到 docker；请安装 Docker 或显式传 --image-tar") from exc
        except subprocess.CalledProcessError as exc:
            detail = " ".join(command)
            raise PackageError(f"docker 命令失败（exit={exc.returncode}）：{detail}") from exc


def _copy_and_render(source: Path, destination: Path, *, version: str, platform: str) -> None:
    destination.write_text(_read_rendered(source, version, platform), encoding="utf-8")


def build_center_package(
    *,
    arch: str,
    version: str,
    out: Path,
    image_tar: Path | None = None,
    skip_build: bool = False,
    ca_file: Path | None = None,
    center_info: Path | None = None,
    public_url: str | None = None,
    root: Path = ROOT,
) -> Path:
    """Build one v2 center package and return the zip path."""
    if arch not in COMPOSE_BY_ARCH:
        raise PackageError(f"不支持的架构：{arch!r}（只允许 amd64 / arm64）")
    version = _validate_version(version)
    if public_url is not None:
        public_url = _validate_public_url(public_url)
    template = None
    template_ca = None
    if center_info is not None:
        try:
            info = yaml.safe_load(center_info.read_text(encoding="utf-8"))
            if not isinstance(info, dict):
                raise CenterInfoError("center-info 必须是 YAML 映射")
            template = package_template(info)
        except (OSError, UnicodeError, yaml.YAMLError, CenterInfoError) as exc:
            raise PackageError("无法读取有效的 center-info 占位符模板") from exc
        if info["version"] != version:
            raise PackageError("center-info.version 必须与包版本一致")
        template_url = _validate_public_url(info["server"]["public_url"])
        if public_url is not None and public_url != template_url:
            raise PackageError("--public-url 与 center-info 不一致")
        public_url = template_url
        template_ca = info["tls"]["ca_pem"]
    platform = PLATFORM_BY_ARCH[arch]
    stem = f"CogLink-Center-{version}-linux-{arch}"
    image_name = f"coglink-center-{version}-linux-{arch}.tar"
    center_dir = root / "ops" / "docker" / "center"
    if ca_file is None:
        ca_source = root / "ops" / "packaging" / "certs" / "coglink-center-ca.crt"
    else:
        ca_source = _resolve_source(ca_file.expanduser(), "CA 证书")
        _validate_pem_certificate(ca_source)

    compose_source = _resolve_source(center_dir / COMPOSE_BY_ARCH[arch], "compose 模板")
    install_source = _resolve_source(center_dir / "install.sh", "install.sh")
    uninstall_source = _resolve_source(center_dir / "uninstall.sh", "uninstall.sh")
    example_source = _resolve_source(center_dir / "center.yaml.example", "center.yaml.example")
    if template_ca is None and ca_file is None:
        ca_source = _resolve_source(ca_source, "center CA")
    elif (
        template_ca is not None
        and ca_file is not None
        and ca_source.read_text(encoding="utf-8").strip() != template_ca.strip()
    ):
        raise PackageError("--ca-file 与 center-info.tls.ca_pem 不一致")

    if image_tar is not None:
        image_source = _resolve_source(image_tar.expanduser(), "镜像 tar")
    elif skip_build:
        raise PackageError("--skip-build 需要配合 --image-tar 指向已有镜像 tar")
    else:
        image_source = None

    out = out.expanduser()
    out.mkdir(parents=True, exist_ok=True)
    archive = out / f"{stem}.zip"

    with tempfile.TemporaryDirectory(prefix="coglink-center-package-", dir=out) as temporary:
        staging = Path(temporary)
        package = staging / stem
        images = package / "images"
        (images / "certs").mkdir(parents=True)
        (package / "data").mkdir()

        destination_tar = images / image_name
        if image_source is not None:
            shutil.copy2(image_source, destination_tar)
        else:
            compose_text = _read_rendered(compose_source, version, platform)
            image_ref = _assert_compose(compose_text)
            _save_with_docker(
                arch=arch,
                image=image_ref,
                version=version,
                destination=destination_tar,
                root=root,
            )
        _resolve_source(destination_tar, "镜像 tar")
        destination_tar.chmod(0o644)

        _copy_and_render(
            compose_source, package / "compose.yaml", version=version, platform=platform
        )
        _copy_and_render(install_source, package / "install.sh", version=version, platform=platform)
        _copy_and_render(
            uninstall_source, package / "uninstall.sh", version=version, platform=platform
        )
        if public_url is None:
            shutil.copy2(example_source, package / "center.yaml.example")
        else:
            example_text = example_source.read_text(encoding="utf-8")
            (package / "center.yaml.example").write_text(
                _render_public_url(example_text, public_url),
                encoding="utf-8",
            )
        ca_target = package / CENTER_CA_PATH
        if template is not None:
            template_target = package / CENTER_TEMPLATE_PATH
            template_target.write_text(template, encoding="utf-8")
            template_target.chmod(0o600)
            assert template_ca is not None
            ca_target.write_text(template_ca, encoding="utf-8")
            _validate_pem_certificate(ca_target)
        else:
            shutil.copy2(ca_source, ca_target)

        for name in SCRIPT_FILES:
            (package / name).chmod(0o755)
        for relative in (
            "compose.yaml",
            "center.yaml.example",
            CENTER_CA_PATH,
        ):
            (package / relative).chmod(0o644)

        compose_text = (package / "compose.yaml").read_text(encoding="utf-8")
        _assert_compose(compose_text)
        assert_no_forbidden(package, allow_template=template is not None)

        _write_manifest(package, version=version, platform=platform, image=f"images/{image_name}")
        _write_checksums(package)
        _assert_exact_tree(package, stem, image_name, include_template=template is not None)
        return _zip_package(staging, package, archive)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建 v2 per-architecture center 交付包")
    parser.add_argument("--arch", required=True, choices=sorted(COMPOSE_BY_ARCH))
    parser.add_argument("--version", required=True)
    parser.add_argument("--image-tar", type=Path, default=None, help="已有镜像 tar；不跑 docker")
    parser.add_argument(
        "--ca-file",
        type=Path,
        default=None,
        help="部署交付时请提供站点 CA 的 PEM；省略时包内仅附本地体验用证书",
    )
    parser.add_argument(
        "--public-url",
        default=None,
        help="写入 center.yaml.example 的 server.public_url（https://host[:port]）",
    )
    parser.add_argument(
        "--skip-build",
        action="store_true",
        help="不构建镜像；必须同时给出 --image-tar",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="输出目录（默认 dist/<版本>）",
    )
    parser.add_argument("--center-info", type=Path, help="站点 center-info 占位符模板")
    args = parser.parse_args(argv)
    if args.ca_file is None and args.center_info is None:
        print("警告：包内 CA 仅供本地体验；部署前须指定站点 CA。", file=sys.stderr)

    out = args.out if args.out is not None else ROOT / "dist" / args.version
    try:
        archive = build_center_package(
            arch=args.arch,
            version=args.version,
            out=out,
            image_tar=args.image_tar,
            skip_build=args.skip_build,
            ca_file=args.ca_file,
            center_info=args.center_info,
            public_url=args.public_url,
        )
    except PackageError as exc:
        print(f"xx {exc}", file=sys.stderr)
        return 1
    print(str(archive))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
