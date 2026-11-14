"""`coglink-center backup` / `restore`（`08` §九、`specs/R4-P4.md` 注 11）。

两条硬要求：

1. **在线备份必须走 SQLite backup API**，不能 `cp` 正在写的 `.db`：WAL 里的已提交页
   不在主文件里，复制主文件会得到「看起来能打开、内容却停在几分钟前」的库。
2. **恢复先校验、后原子替换**：解压到与目标并排的临时文件 → 打开并核对
   `schema_version` → 逐个 `os.replace`。任一步失败，旧库仍在原位。

归档形态是单个 `.tar.gz`：

```text
coglink-backup/
├── manifest.json      # 三库原名、schema_version、创建时间
├── databases/         # admin.db / forward.db / knowledge.db
└── etc/               # /etc/coglink 原样副本（含 secret_key、config.yaml）
```
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tarfile
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from coglink.common.config import CenterConfig
from coglink.common.time import utc_now, utc_now_rfc3339

__all__ = [
    "BackupEntry",
    "BackupError",
    "BackupManifest",
    "MANIFEST_NAME",
    "create_backup",
    "restore_backup",
]

MANIFEST_NAME = "manifest.json"
ARCHIVE_ROOT = "coglink-backup"
ARCHIVE_FORMAT = 1

#: 三个库在配置里的字段名与归档内文件名。顺序固定，恢复时逐个校验。
_DATABASES: tuple[tuple[str, str], ...] = (
    ("admin", "admin_db"),
    ("forward", "forward_db"),
    ("knowledge", "knowledge_db"),
)


class BackupError(Exception):
    """备份/恢复的可预期失败（文件缺失、校验不过、归档损坏）。"""


@dataclass(frozen=True, slots=True)
class BackupEntry:
    """归档里一个库的来源路径与版本。"""

    name: str
    source_path: str
    schema_version: int


@dataclass(frozen=True, slots=True)
class BackupManifest:
    created_at: str
    etc_dir: str
    databases: Mapping[str, BackupEntry]


# ------------------------------------------------------------------ 小工具


def _db_path(config: CenterConfig, field: str) -> Path:
    storage = config.storage
    if field == "admin_db":
        return Path(storage.admin_db)
    if field == "forward_db":
        return Path(storage.forward_db)
    if field == "knowledge_db":
        return Path(storage.knowledge_db)
    raise BackupError(f"未知的数据库字段：{field}")


def _schema_version(path: Path) -> int:
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        row = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"无法读取 schema_version：{path}：{exc}") from exc
    finally:
        conn.close()
    if row is None:
        raise BackupError(f"缺少 schema_version：{path}")
    try:
        return int(str(row[0]))
    except ValueError as exc:
        raise BackupError(f"schema_version 不是整数：{path}") from exc


def _check_database(path: Path) -> int:
    """打开、`quick_check`、读版本。任何一步失败都抛 `BackupError`。"""
    try:
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            result = conn.execute("PRAGMA quick_check").fetchone()
            if result is None or str(result[0]) != "ok":
                raise BackupError(f"数据库完整性检查失败：{path}")
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"数据库无法打开：{path}：{exc}") from exc
    return _schema_version(path)


def _online_backup(source: Path, destination: Path) -> None:
    """SQLite 在线 `.backup`；源库有并发写时也能得到一致快照。"""
    if not source.is_file():
        raise BackupError(f"数据库不存在：{source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(source, isolation_level=None)
    dst = sqlite3.connect(destination, isolation_level=None)
    try:
        with dst:
            src.backup(dst)
    except sqlite3.Error as exc:
        raise BackupError(f"在线备份失败：{source} → {destination}：{exc}") from exc
    finally:
        dst.close()
        src.close()


def _archive_target(target: Path) -> Path:
    """`backup <dir>` 默认在目录里生成带时间戳的文件；显式 `.tar.gz` 路径直接使用。"""
    if target.name.endswith((".tar.gz", ".tgz")):
        target.parent.mkdir(parents=True, exist_ok=True)
        return target
    target.mkdir(parents=True, exist_ok=True)
    stamp = utc_now().strftime("%Y%m%dT%H%M%SZ")
    return target / f"coglink-backup-{stamp}.tar.gz"


def _write_manifest(root: Path, manifest: BackupManifest) -> None:
    payload = {
        "format": ARCHIVE_FORMAT,
        "created_at": manifest.created_at,
        "etc_dir": manifest.etc_dir,
        "databases": {
            name: {
                "source_path": entry.source_path,
                "schema_version": entry.schema_version,
            }
            for name, entry in manifest.databases.items()
        },
    }
    (root / MANIFEST_NAME).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )


def _read_manifest(root: Path) -> BackupManifest:
    path = root / MANIFEST_NAME
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise BackupError(f"归档缺少 {MANIFEST_NAME}：{root}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise BackupError(f"归档清单损坏：{path}：{exc}") from exc
    if not isinstance(raw, dict):
        raise BackupError("归档清单顶层必须是对象")
    if raw.get("format") != ARCHIVE_FORMAT:
        raise BackupError(f"不支持的归档格式：{raw.get('format')!r}")
    created_at = str(raw.get("created_at") or "")
    etc_dir = str(raw.get("etc_dir") or "/etc/coglink")
    databases_raw = raw.get("databases")
    if not isinstance(databases_raw, dict):
        raise BackupError("归档清单缺少 databases")
    entries: dict[str, BackupEntry] = {}
    for name, _ in _DATABASES:
        item = databases_raw.get(name)
        if not isinstance(item, dict):
            raise BackupError(f"归档清单缺少 {name} 库")
        source_path = item.get("source_path")
        version = item.get("schema_version")
        if not isinstance(source_path, str) or not isinstance(version, int):
            raise BackupError(f"归档清单里的 {name} 条目字段不完整")
        entries[name] = BackupEntry(name=name, source_path=source_path, schema_version=version)
    return BackupManifest(created_at=created_at, etc_dir=etc_dir, databases=entries)


# ------------------------------------------------------------------ 备份


def create_backup(config: CenterConfig, target: Path, *, etc_dir: Path | None = None) -> Path:
    """在线备份三库并归档 `etc`，返回最终归档路径。"""
    archive = _archive_target(target)
    etc = Path(etc_dir) if etc_dir is not None else Path(config.security.secret_key_file).parent
    token = uuid.uuid4().hex
    staging = Path(tempfile.mkdtemp(prefix=f".coglink-backup-{token}-", dir=archive.parent))
    temporary_archive = archive.with_name(f".{archive.name}.tmp-{token}")
    try:
        root = staging / ARCHIVE_ROOT
        databases_dir = root / "databases"
        databases_dir.mkdir(parents=True, exist_ok=True)

        entries: dict[str, BackupEntry] = {}
        for name, field in _DATABASES:
            source = _db_path(config, field)
            destination = databases_dir / f"{name}.db"
            _online_backup(source, destination)
            version = _check_database(destination)
            entries[name] = BackupEntry(name=name, source_path=str(source), schema_version=version)

        archived_etc = root / "etc"
        if etc.is_dir():
            shutil.copytree(etc, archived_etc, symlinks=True)
        else:
            archived_etc.mkdir(parents=True, exist_ok=True)

        manifest = BackupManifest(created_at=utc_now_rfc3339(), etc_dir=str(etc), databases=entries)
        _write_manifest(root, manifest)

        with tarfile.open(temporary_archive, "w:gz") as tar:
            tar.add(root, arcname=ARCHIVE_ROOT)
        os.replace(temporary_archive, archive)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        temporary_archive.unlink(missing_ok=True)
    return archive


# ------------------------------------------------------------------ 恢复


def _extract(archive: Path) -> Path:
    if not archive.is_file():
        raise BackupError(f"归档不存在：{archive}")
    extraction = Path(tempfile.mkdtemp(prefix=f".coglink-restore-{uuid.uuid4().hex}-"))
    try:
        with tarfile.open(archive, "r:gz") as tar:
            # `data` 过滤器拒绝绝对路径、`..` 与设备文件，避免解压穿越。
            tar.extractall(extraction, filter="data")
    except (tarfile.TarError, OSError) as exc:
        shutil.rmtree(extraction, ignore_errors=True)
        raise BackupError(f"归档解压失败：{archive}：{exc}") from exc
    root = extraction / ARCHIVE_ROOT
    if not root.is_dir():
        shutil.rmtree(extraction, ignore_errors=True)
        raise BackupError(f"归档缺少 {ARCHIVE_ROOT}/ 目录：{archive}")
    return extraction


def _swap_files(pairs: Sequence[tuple[Path, Path]]) -> None:
    """把 `(staged, target)` 逐对原子替换；任一步失败回滚已替换的项。"""
    token = uuid.uuid4().hex
    moved: list[tuple[Path, Path | None, list[tuple[Path, Path]]]] = []
    try:
        for staged, target in pairs:
            sidecars: list[tuple[Path, Path]] = []
            for suffix in ("-wal", "-shm"):
                sidecar = target.with_name(target.name + suffix)
                if sidecar.exists():
                    backup = sidecar.with_name(sidecar.name + f".old-{token}")
                    os.replace(sidecar, backup)
                    sidecars.append((sidecar, backup))
            old: Path | None = None
            if target.exists():
                old = target.with_name(target.name + f".old-{token}")
                os.replace(target, old)
            moved.append((target, old, sidecars))
            staged.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staged, target)
    except BaseException:
        for target, old, sidecars in reversed(moved):
            if target.exists():
                target.unlink()
            if old is not None and old.exists():
                os.replace(old, target)
            for sidecar, backup in sidecars:
                if backup.exists():
                    os.replace(backup, sidecar)
        raise
    else:
        for _, old, sidecars in moved:
            if old is not None:
                old.unlink(missing_ok=True)
            for _, backup in sidecars:
                backup.unlink(missing_ok=True)


def _swap_directory(staged: Path, target: Path) -> None:
    """目录级替换：先移走旧目录，再换上暂存目录；失败时把旧目录放回。"""
    token = uuid.uuid4().hex
    old: Path | None = None
    if target.exists():
        old = target.with_name(f".{target.name}.old-{token}")
        os.replace(target, old)
    try:
        os.replace(staged, target)
    except BaseException:
        if old is not None and old.exists():
            os.replace(old, target)
        raise
    else:
        if old is not None:
            shutil.rmtree(old, ignore_errors=True)


def restore_backup(
    archive: Path,
    *,
    config: CenterConfig | None = None,
    etc_dir: Path | None = None,
) -> BackupManifest:
    """解压 → 校验 → 原子替换三库与 `etc`；失败保留旧库。"""
    extraction = _extract(archive)
    try:
        root = extraction / ARCHIVE_ROOT
        manifest = _read_manifest(root)
        token = uuid.uuid4().hex

        targets: dict[str, Path] = {}
        if config is not None:
            for name, field in _DATABASES:
                targets[name] = _db_path(config, field)
        else:
            for name, entry in manifest.databases.items():
                targets[name] = Path(entry.source_path)

        staged_pairs: list[tuple[Path, Path]] = []
        for name, target in targets.items():
            entry = manifest.databases[name]
            extracted = root / "databases" / f"{name}.db"
            version = _check_database(extracted)
            if version != entry.schema_version:
                raise BackupError(
                    f"{name} 库的 schema_version 与清单不一致："
                    f"归档内 {version}，清单 {entry.schema_version}"
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            staged = target.with_name(f".{target.name}.restore-{token}")
            shutil.copy2(extracted, staged)
            staged_pairs.append((staged, target))

        _swap_files(staged_pairs)

        extracted_etc = root / "etc"
        if extracted_etc.is_dir() and any(extracted_etc.iterdir()):
            destination_etc = (
                Path(etc_dir)
                if etc_dir is not None
                else Path(config.security.secret_key_file).parent
                if config is not None
                else Path(manifest.etc_dir)
            )
            destination_etc.parent.mkdir(parents=True, exist_ok=True)
            staged_etc = destination_etc.with_name(f".{destination_etc.name}.restore-{token}")
            if staged_etc.exists():
                shutil.rmtree(staged_etc)
            shutil.copytree(extracted_etc, staged_etc, symlinks=True)
            _swap_directory(staged_etc, destination_etc)
        return manifest
    finally:
        shutil.rmtree(extraction, ignore_errors=True)
