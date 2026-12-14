"""P4-08 备份/恢复的内部边界（错误分支与原子替换回滚）。

验收用例覆盖正常路径；这里只打边界：坏归档、坏清单、坏库、替换中途失败。
这些分支不产生用户可见的“成功”，但正是「失败保留旧库」最需要证明的地方。
"""

from __future__ import annotations

import json
import sqlite3
import tarfile
from pathlib import Path

import pytest

from coglink.center import backup as backup_mod
from coglink.center.backup import (
    BackupError,
    _archive_target,
    _check_database,
    _db_path,
    _extract,
    _read_manifest,
    _swap_directory,
    _swap_files,
    create_backup,
    restore_backup,
)
from coglink.common.config import CenterConfig
from coglink.common.db import Database, default_migrations_dir


def _config(root: Path) -> CenterConfig:
    root.mkdir(parents=True, exist_ok=True)
    etc = root / "etc"
    etc.mkdir(exist_ok=True)
    (etc / "secret_key").write_text("unit-secret-key\n", encoding="utf-8")
    return CenterConfig.model_validate(
        {
            "version": 1,
            "server": {"public_url": "https://coglink.test"},
            "storage": {
                "admin_db": (root / "admin.db").as_posix(),
                "forward_db": (root / "forward.db").as_posix(),
                "knowledge_db": (root / "knowledge.db").as_posix(),
                "blob_dir": (root / "blobs").as_posix(),
            },
            "security": {"secret_key_file": (etc / "secret_key").as_posix()},
            "logging": {"dir": (root / "log").as_posix()},
        }
    )


def _migrate(config: CenterConfig) -> None:
    for field, name in (
        ("admin_db", "center_admin"),
        ("forward_db", "center_forward"),
        ("knowledge_db", "center_knowledge"),
    ):
        Database(
            path=Path(getattr(config.storage, field)),
            migrations_dir=default_migrations_dir(name),  # type: ignore[arg-type]
        ).migrate()


# ------------------------------------------------------------- 路径与版本


def test_unknown_database_field_is_rejected(tmp_path: Path) -> None:
    config = _config(tmp_path)
    with pytest.raises(BackupError, match="未知的数据库字段"):
        _db_path(config, "blob_dir")


def test_schema_version_error_branches(tmp_path: Path) -> None:
    empty = tmp_path / "empty.db"
    conn = sqlite3.connect(empty)
    conn.execute("CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.commit()
    conn.close()
    with pytest.raises(BackupError, match="缺少 schema_version"):
        backup_mod._schema_version(empty)

    bad = tmp_path / "bad.db"
    conn = sqlite3.connect(bad)
    conn.execute("CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO schema_meta VALUES ('schema_version', 'not-an-int')")
    conn.commit()
    conn.close()
    with pytest.raises(BackupError, match="不是整数"):
        backup_mod._schema_version(bad)

    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"not a sqlite database")
    with pytest.raises(BackupError, match="无法读取 schema_version"):
        backup_mod._schema_version(garbage)
    with pytest.raises(BackupError, match="数据库无法打开"):
        _check_database(garbage)


def test_archive_target_accepts_explicit_file(tmp_path: Path) -> None:
    explicit = tmp_path / "explicit.tar.gz"
    assert _archive_target(explicit) == explicit
    assert explicit.parent.is_dir()

    directory = tmp_path / "out"
    generated = _archive_target(directory)
    assert generated.parent == directory
    assert generated.name.startswith("coglink-backup-")


# --------------------------------------------------------------- 清单解析


def _write_manifest(root: Path, payload: object) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / backup_mod.MANIFEST_NAME).write_text(json.dumps(payload), encoding="utf-8")


def _valid_manifest() -> dict[str, object]:
    return {
        "format": backup_mod.ARCHIVE_FORMAT,
        "created_at": "2026-11-14T00:00:00.000Z",
        "etc_dir": "/etc/coglink",
        "databases": {
            name: {"source_path": f"/data/{name}.db", "schema_version": 1}
            for name in ("admin", "forward", "knowledge")
        },
    }


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (["not", "a", "dict"], "顶层必须是对象"),
        ({**_valid_manifest(), "format": 99}, "不支持的归档格式"),
        ({k: v for k, v in _valid_manifest().items() if k != "databases"}, "缺少 databases"),
        (
            {
                **_valid_manifest(),
                "databases": {"forward": {"source_path": "/x", "schema_version": 1}},
            },
            "缺少 admin 库",
        ),
        (
            {
                **_valid_manifest(),
                "databases": {
                    **_valid_manifest()["databases"],  # type: ignore[misc]
                    "admin": {"source_path": 1, "schema_version": 1},
                },
            },
            "字段不完整",
        ),
    ],
)
def test_manifest_shape_errors(tmp_path: Path, payload: object, message: str) -> None:
    root = tmp_path / "root"
    _write_manifest(root, payload)
    with pytest.raises(BackupError, match=message):
        _read_manifest(root)


def test_manifest_missing_and_corrupt(tmp_path: Path) -> None:
    with pytest.raises(BackupError, match="缺少 manifest.json"):
        _read_manifest(tmp_path / "missing")

    root = tmp_path / "root"
    root.mkdir()
    (root / "manifest.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(BackupError, match="清单损坏"):
        _read_manifest(root)


# --------------------------------------------------------------- 解压边界


def test_extract_rejects_missing_invalid_and_wrong_root(tmp_path: Path) -> None:
    with pytest.raises(BackupError, match="归档不存在"):
        _extract(tmp_path / "nope.tar.gz")

    invalid = tmp_path / "invalid.tar.gz"
    invalid.write_text("not a tar", encoding="utf-8")
    with pytest.raises(BackupError, match="解压失败"):
        _extract(invalid)

    wrong = tmp_path / "wrong.tar.gz"
    payload = tmp_path / "payload.txt"
    payload.write_text("x", encoding="utf-8")
    with tarfile.open(wrong, "w:gz") as tar:
        tar.add(payload, arcname="other/payload.txt")
    with pytest.raises(BackupError, match="缺少 coglink-backup"):
        _extract(wrong)


# --------------------------------------------------------------- 原子替换


def test_swap_files_success_and_sidecars(tmp_path: Path) -> None:
    target = tmp_path / "admin.db"
    target.write_text("old", encoding="utf-8")
    (tmp_path / "admin.db-wal").write_text("wal", encoding="utf-8")
    (tmp_path / "admin.db-shm").write_text("shm", encoding="utf-8")
    staged = tmp_path / "staged"
    staged.write_text("new", encoding="utf-8")

    _swap_files([(staged, target)])

    assert target.read_text(encoding="utf-8") == "new"
    assert not (tmp_path / "admin.db-wal").exists()
    assert not (tmp_path / "admin.db-shm").exists()


def test_swap_files_rolls_back_when_staged_missing(tmp_path: Path) -> None:
    target = tmp_path / "admin.db"
    target.write_text("old", encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        _swap_files([(tmp_path / "missing", target)])
    assert target.read_text(encoding="utf-8") == "old"


def test_swap_directory_success_and_rollback(tmp_path: Path) -> None:
    target = tmp_path / "etc"
    target.mkdir()
    (target / "secret_key").write_text("old", encoding="utf-8")
    staged = tmp_path / "staged"
    staged.mkdir()
    (staged / "secret_key").write_text("new", encoding="utf-8")

    _swap_directory(staged, target)
    assert (target / "secret_key").read_text(encoding="utf-8") == "new"

    with pytest.raises(FileNotFoundError):
        _swap_directory(tmp_path / "missing", target)
    assert (target / "secret_key").read_text(encoding="utf-8") == "new"


# --------------------------------------------------------------- 完整流程


def test_backup_without_etc_dir_and_missing_database(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _migrate(config)
    archive = create_backup(config, tmp_path / "single.tar.gz", etc_dir=tmp_path / "no-such-etc")
    assert archive.is_file()

    Path(config.storage.admin_db).unlink()
    with pytest.raises(BackupError, match="数据库不存在"):
        create_backup(config, tmp_path / "again")


def test_restore_without_config_uses_manifest_paths(tmp_path: Path) -> None:
    config = _config(tmp_path / "old")
    _migrate(config)
    archive = create_backup(
        config, tmp_path / "backups", etc_dir=Path(config.security.secret_key_file).parent
    )
    manifest = restore_backup(archive)
    assert set(manifest.databases) == {"admin", "forward", "knowledge"}
    for field in ("admin_db", "forward_db", "knowledge_db"):
        assert Path(getattr(config.storage, field)).is_file()


def test_restore_schema_version_mismatch_keeps_old_db(tmp_path: Path) -> None:
    config = _config(tmp_path / "live")
    _migrate(config)
    archive = create_backup(
        config, tmp_path / "backups", etc_dir=Path(config.security.secret_key_file).parent
    )

    # 重打包：把清单里的 admin 版本改错，库本身不动。
    extract = tmp_path / "tamper"
    extract.mkdir()
    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(extract, filter="data")
    manifest_path = extract / backup_mod.ARCHIVE_ROOT / backup_mod.MANIFEST_NAME
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    payload["databases"]["admin"]["schema_version"] = 999
    manifest_path.write_text(json.dumps(payload), encoding="utf-8")
    tampered = tmp_path / "tampered.tar.gz"
    with tarfile.open(tampered, "w:gz") as tar:
        tar.add(extract / backup_mod.ARCHIVE_ROOT, arcname=backup_mod.ARCHIVE_ROOT)

    before = Path(config.storage.admin_db).read_bytes()
    with pytest.raises(BackupError, match="schema_version 与清单不一致"):
        restore_backup(tampered, config=config)
    assert Path(config.storage.admin_db).read_bytes() == before


def test_secret_key_empty_and_unreadable(tmp_path: Path) -> None:
    from coglink.common.secret_key import SecretKeyError, load_secret_key

    empty = tmp_path / "empty-key"
    empty.write_text("  \n", encoding="utf-8")
    with pytest.raises(SecretKeyError, match="文件为空"):
        load_secret_key(empty)

    directory = tmp_path / "key-dir"
    directory.mkdir()
    with pytest.raises(SecretKeyError, match="无法读取"):
        load_secret_key(directory)


def test_missing_container_key_error_points_to_installer() -> None:
    from coglink.common.secret_key import SecretKeyError

    message = str(SecretKeyError(Path("/data/secret_key"), "文件不存在"))
    assert "./install.sh" in message
    assert "已有则保留" in message
    assert "从备份恢复" in message
