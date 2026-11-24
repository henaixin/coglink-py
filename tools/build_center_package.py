#!/usr/bin/env python3
"""Build the v2 per-architecture CogLink center delivery package.

Contract: `docs/delivery/package-contract-v2.md` §2, §3.1, §7 and §10.

The package is one zip per architecture:

    CogLink-Center-<version>-linux-<arch>.zip
    └── CogLink-Center-<version>-linux-<arch>/
        ├── images/coglink-center-<version>-linux-<arch>.tar
        ├── compose.yaml
        ├── install.sh
        ├── uninstall.sh
        ├── gen-secrets.sh
        ├── center.yaml.example
        ├── certs/coglink-center-ca.crt
        ├── manifest.json
        └── SHA256SUMS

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
import stat
import subprocess
import sys
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[1]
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
SCRIPT_FILES: Final[tuple[str, ...]] = (
    "install.sh",
    "uninstall.sh",
    "gen-secrets.sh",
    "gen-center-info.sh",
)
EXPECTED_PAYLOAD: Final[tuple[str, ...]] = (
    "compose.yaml",
    "install.sh",
    "uninstall.sh",
    "gen-secrets.sh",
    "gen-center-info.sh",
    "center.yaml.example",
    "certs/coglink-center-ca.crt",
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


def _find_forbidden(root: Path) -> list[str]:
    findings: list[str] = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        parts = set(relative.parts[:-1])
        name = path.name
        if path.is_dir():
            if name in FORBIDDEN_DIRS:
                findings.append(relative.as_posix() + "/")
            continue
        if (
            name in FORBIDDEN_NAMES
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
            if any(marker in payload for marker in FORBIDDEN_TEXT):
                findings.append(relative.as_posix())
    return sorted(set(findings))


def assert_no_forbidden(root: Path) -> None:
    """Reject source trees, private keys, runtime state and other v2-forbidden files."""
    findings = _find_forbidden(root)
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


def _assert_exact_tree(package: Path, stem: str, image_name: str) -> None:
    actual = {
        path.relative_to(package.parent).as_posix()
        for path in package.rglob("*")
        if path.is_file()
    }
    expected = _expected_tree(stem, image_name)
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
    *, arch: str, image: str, destination: Path, root: Path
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
    root: Path = ROOT,
) -> Path:
    """Build one v2 center package and return the zip path."""
    if arch not in COMPOSE_BY_ARCH:
        raise PackageError(f"不支持的架构：{arch!r}（只允许 amd64 / arm64）")
    version = _validate_version(version)
    platform = PLATFORM_BY_ARCH[arch]
    stem = f"CogLink-Center-{version}-linux-{arch}"
    image_name = f"coglink-center-{version}-linux-{arch}.tar"
    center_dir = root / "ops" / "docker" / "center"
    ca_source = root / "ops" / "packaging" / "certs" / "coglink-center-ca.crt"

    compose_source = _resolve_source(center_dir / COMPOSE_BY_ARCH[arch], "compose 模板")
    install_source = _resolve_source(center_dir / "install.sh", "install.sh")
    uninstall_source = _resolve_source(center_dir / "uninstall.sh", "uninstall.sh")
    gen_secrets_source = _resolve_source(center_dir / "gen-secrets.sh", "gen-secrets.sh")
    gen_center_info_source = _resolve_source(
        center_dir / "gen-center-info.sh", "gen-center-info.sh"
    )
    example_source = _resolve_source(center_dir / "center.yaml.example", "center.yaml.example")
    _resolve_source(ca_source, "center CA")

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
        certs = package / "certs"
        images.mkdir(parents=True)
        certs.mkdir(parents=True)

        destination_tar = images / image_name
        if image_source is not None:
            shutil.copy2(image_source, destination_tar)
        else:
            compose_text = _read_rendered(compose_source, version, platform)
            image_ref = _assert_compose(compose_text)
            _save_with_docker(
                arch=arch,
                image=image_ref,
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
        shutil.copy2(gen_secrets_source, package / "gen-secrets.sh")
        shutil.copy2(gen_center_info_source, package / "gen-center-info.sh")
        shutil.copy2(example_source, package / "center.yaml.example")
        shutil.copy2(ca_source, certs / "coglink-center-ca.crt")

        for name in SCRIPT_FILES:
            (package / name).chmod(0o755)
        for relative in (
            "compose.yaml",
            "center.yaml.example",
            "certs/coglink-center-ca.crt",
        ):
            (package / relative).chmod(0o644)

        compose_text = (package / "compose.yaml").read_text(encoding="utf-8")
        _assert_compose(compose_text)
        assert_no_forbidden(package)

        _write_manifest(package, version=version, platform=platform, image=f"images/{image_name}")
        _write_checksums(package)
        _assert_exact_tree(package, stem, image_name)
        assert_no_forbidden(package)
        return _zip_package(staging, package, archive)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建 v2 per-architecture center 交付包")
    parser.add_argument("--arch", required=True, choices=sorted(COMPOSE_BY_ARCH))
    parser.add_argument("--version", required=True)
    parser.add_argument("--image-tar", type=Path, default=None, help="已有镜像 tar；不跑 docker")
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
    args = parser.parse_args(argv)

    out = args.out if args.out is not None else ROOT / "dist" / args.version
    try:
        archive = build_center_package(
            arch=args.arch,
            version=args.version,
            out=out,
            image_tar=args.image_tar,
            skip_build=args.skip_build,
        )
    except PackageError as exc:
        print(f"xx {exc}", file=sys.stderr)
        return 1
    print(str(archive))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
