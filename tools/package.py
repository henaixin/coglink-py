"""P6-05：把 `packs/<包名>/` 打成 `dist/` 下的交付物与索引。

产物命名遵循 `12` §一：
- `coglink-client-1.0.0-linux-x86_64.zip`
- `coglink-edge-1.0.0-linux-x86_64.zip`
- `coglink-center-1.0.0.tar.gz`
- `coglink-admin-1.0.0.zip`

每个产物同目录附 `<产物名>.md5`；同批生成 `coglink-index.json` 与 `index.md5`。
zip 用标准库写，非 ASCII 文件名置 bit 11（`12` §二 规约 7）。
"""

from __future__ import annotations

import argparse
import gzip
import shutil
import stat
import sys
import tarfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import release_common as rc  # noqa: E402

#: 固定 zip 时间戳；同一份包内容重复打包字节一致（非 ASCII 名只影响标志位）。
_ZIP_DATE: Final = (1980, 1, 1, 0, 0, 0)


def _spec_for_dir(pack_dir: Path, release: rc.Release, kind: str | None) -> rc.PackSpec:
    if kind is not None:
        return release.spec(kind)
    for spec in release.packs.values():
        if rc.pack_dir_name(spec, release.version) == pack_dir.name:
            return spec
    raise SystemExit(f"无法从目录名识别包类型：{pack_dir.name}")


def _md5_sidecar(archive: Path) -> Path:
    sidecar = archive.with_name(f"{archive.name}.md5")
    sidecar.write_text(f"{rc.md5_file(archive)}  {archive.name}\n", encoding="utf-8")
    return sidecar


def zip_directory(package: Path, archive: Path) -> Path:
    """把包目录写成 zip；成员路径相对包根（沿用 P5 安装器约定），非 ASCII 名置 bit 11。"""
    archive.parent.mkdir(parents=True, exist_ok=True)
    if archive.exists():
        archive.unlink()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        for relative in rc.iter_files(package):
            source = package / relative
            info = zipfile.ZipInfo(relative, date_time=_ZIP_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (stat.S_IFREG | stat.S_IMODE(source.stat().st_mode)) << 16
            if any(ord(character) > 127 for character in relative):
                info.flag_bits |= 0x800
            with source.open("rb") as handle, bundle.open(info, "w") as destination:
                shutil.copyfileobj(handle, destination, 1024 * 1024)
    return archive


def tar_directory(package: Path, archive: Path) -> Path:
    """把包目录写成 .tar.gz；顶层保留 `<包名>/`，gzip/tar 时间戳归零。"""
    archive.parent.mkdir(parents=True, exist_ok=True)
    if archive.exists():
        archive.unlink()
    with (
        archive.open("wb") as raw,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as bundle,
    ):
        for relative in rc.iter_files(package):
            source = package / relative
            info = tarfile.TarInfo(f"{package.name}/{relative}")
            info.size = source.stat().st_size
            info.mode = stat.S_IMODE(source.stat().st_mode)
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            with source.open("rb") as handle:
                bundle.addfile(info, handle)
    return archive


def package_pack(
    pack_dir: Path,
    *,
    dist: Path | None = None,
    kind: str | None = None,
    release: rc.Release | None = None,
) -> Path:
    """打包一个包目录，返回产物路径（`.zip` 或 `.tar.gz`）。"""
    release = release or rc.load_release()
    spec = _spec_for_dir(pack_dir, release, kind)
    target = dist or rc.DIST
    target.mkdir(parents=True, exist_ok=True)
    archive = target / rc.artifact_name(spec, release.version)
    if spec.kind == "center":
        tar_directory(pack_dir, archive)
    else:
        zip_directory(pack_dir, archive)
    _md5_sidecar(archive)
    return archive


def _platform_of(spec: rc.PackSpec) -> str:
    if spec.kind == "admin":
        return "any"
    return rc.platform_for(spec)


def build_index(
    pack_dirs: list[Path],
    *,
    dist: Path | None = None,
    release: rc.Release | None = None,
) -> Path:
    release = release or rc.load_release()
    target = dist or rc.DIST
    target.mkdir(parents=True, exist_ok=True)

    artifacts: list[dict[str, object]] = []
    for pack_dir in pack_dirs:
        spec = _spec_for_dir(pack_dir, release, None)
        archive = target / rc.artifact_name(spec, release.version)
        if not archive.is_file():
            raise SystemExit(f"索引引用不存在的产物：{archive}")
        artifacts.append(
            {
                "kind": spec.kind,
                "platform": _platform_of(spec),
                "url": archive.name,
                "md5": rc.md5_file(archive),
                "size": archive.stat().st_size,
            }
        )

    released_at = rc.git_commit_time()
    if not released_at or released_at == "unknown":
        released_at = datetime.now(UTC).isoformat()
    index = {
        "schema": "coglink.index/v1",
        "latest": release.version,
        "releases": [
            {
                "version": release.version,
                "released_at": released_at,
                "artifacts": artifacts,
            }
        ],
        "signature": None,
    }
    index_path = target / "coglink-index.json"
    rc.write_json(index_path, index)
    (target / "index.md5").write_text(
        f"{rc.md5_file(index_path)}  {index_path.name}\n", encoding="utf-8"
    )
    return index_path


def package_all(
    *,
    packs_root: Path | None = None,
    dist: Path | None = None,
    kinds: list[str] | tuple[str, ...] | None = None,
    release: rc.Release | None = None,
) -> list[Path]:
    release = release or rc.load_release()
    root = packs_root or rc.PACKS
    selected = tuple(kinds) if kinds else release.kinds
    pack_dirs: list[Path] = []
    for kind in selected:
        spec = release.spec(kind)
        pack_dir = root / rc.pack_dir_name(spec, release.version)
        if not pack_dir.is_dir():
            raise SystemExit(f"找不到待打包的包目录：{pack_dir}")
        pack_dirs.append(pack_dir)
    archives = [package_pack(pack_dir, dist=dist, release=release) for pack_dir in pack_dirs]
    build_index(pack_dirs, dist=dist, release=release)
    return archives


def main(argv: list[str] | None = None) -> int:
    release = rc.load_release()
    parser = argparse.ArgumentParser(
        description="把 packs/ 打成 zip/tar.gz 并生成 coglink-index.json"
    )
    parser.add_argument(
        "--packs-root",
        type=Path,
        default=rc.PACKS,
        help="包目录根（默认 packs/）",
    )
    parser.add_argument(
        "--dist",
        type=Path,
        default=rc.DIST,
        help="产物目录（默认 dist/）",
    )
    parser.add_argument(
        "--only",
        choices=list(release.kinds),
        action="append",
        help="只打包指定包（可重复给），默认四包",
    )
    args = parser.parse_args(argv)

    archives = package_all(
        packs_root=args.packs_root,
        dist=args.dist,
        kinds=args.only,
        release=release,
    )
    for archive in archives:
        print(f"[package] {archive}  {archive.stat().st_size} bytes")
    print(f"[package] {args.dist / 'coglink-index.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
