"""受管镜像：暂存、校验、原子切换（P3-09；`11` §3.4、§5.2）。

镜像只由 `sync_download` 写，工作区永不被碰。一次成功切换的顺序是：

1. 在内存里完整校验下载包（包哈希 → manifest → 每个文件哈希 → 路径/限额）；
2. 在 `tmp/` 的暂存目录构建完整新版本（delta 从旧版本复制后应用变更）；
3. 复核暂存目录与 manifest 完全一致；
4. 把暂存目录 rename 成 `versions/<new>/`；
5. 最后一步才原子替换 `active.json`。

前四步任何一步失败，`active.json` 与旧版本目录都保持原字节——没有「切一半」的状态。
`active.json` 指向不存在或未完成的版本时，`active()` 回退到最新的完整版本。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import zipfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from coglink.center.knowledge.bundle import VerifiedBundle, verify_bundle, verify_bundle_file
from coglink.center.knowledge.manifest import ManifestFile
from coglink.common.errors import CogLinkError
from coglink.common.ids import new_ulid
from coglink.common.time import to_rfc3339
from coglink.kb.index import INDEX_SCHEMA, IndexTerms
from coglink.kb.paths import ensure_within_root, validate_kb_path
from coglink.kb.version import version_key
from coglink.protocol.errors import ErrorCode

__all__ = [
    "ActiveMirror",
    "ApplyResult",
    "MirrorEntry",
    "MirrorFile",
    "MirrorStore",
]

_ACTIVE_NAME: Final = "active.json"
_MANIFEST_NAME: Final = ".coglink-manifest.json"
_COMPACT_SEPARATORS: Final = (",", ":")


@dataclass(frozen=True, slots=True)
class MirrorEntry:
    path: str
    md5: str
    size: int


@dataclass(frozen=True, slots=True)
class ActiveMirror:
    version: str
    generation: str
    root: Path
    manifest_md5: str
    files: tuple[MirrorEntry, ...]


@dataclass(frozen=True, slots=True)
class MirrorFile:
    path: str
    content: bytes
    md5: str
    size: int
    mtime: str


@dataclass(frozen=True, slots=True)
class ApplyResult:
    version: str
    from_version: str | None
    mode: str
    changed_files: int
    manifest_md5: str
    applied: bool
    generation: str
    previous_version: str | None


class MirrorStore:
    """`state/mirror` 的受管镜像；所有路径写操作都经过路径校验。"""

    def __init__(
        self,
        state_dir: str | Path,
        *,
        max_bundle_mb: int = 200,
        max_files: int = 20_000,
        max_file_mb: int = 5,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.mirror_dir = self.state_dir / "mirror"
        self.versions_dir = self.mirror_dir / "versions"
        self.tmp_dir = self.state_dir / "tmp"
        self._max_bundle_bytes = max_bundle_mb * 1024 * 1024
        self._max_files = max_files
        self._max_file_bytes = max_file_mb * 1024 * 1024

    # ------------------------------------------------------------------ 读取

    def active(self) -> ActiveMirror | None:
        """读取 active；指向缺失/未完成版本时回退到最新完整版本并修正 active.json。"""
        declared = self._read_active_document()
        if declared is not None:
            loaded = self._load_version(declared.version)
            if loaded is not None:
                return loaded
        return self._recover()

    def active_version(self) -> str | None:
        active = self.active()
        return None if active is None else active.version

    def read_active_file(self, path: str) -> bytes | None:
        active = self.active()
        if active is None:
            return None
        target = ensure_within_root(active.root, path)
        if not target.is_file():
            return None
        return target.read_bytes()

    def index_terms(self, active: ActiveMirror) -> dict[str, IndexTerms]:
        """读取和镜像同一代提交的发布索引。"""
        try:
            raw = json.loads((active.root / _MANIFEST_NAME).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, dict) or raw.get("generation") != active.generation:
            return {}
        metadata = raw.get("search_index")
        if not isinstance(metadata, dict) or metadata.get("schema") != INDEX_SCHEMA:
            return {}
        entries = metadata.get("entries")
        if not isinstance(entries, dict):
            return {}
        terms: dict[str, IndexTerms] = {}
        for item in active.files:
            parsed = IndexTerms.from_wire(entries.get(item.path))
            if parsed is not None:
                terms[item.path] = parsed
        return terms

    def iter_active_files(
        self, *, excluding: frozenset[str] = frozenset()
    ) -> Iterator[MirrorFile]:
        active = self.active()
        if active is None:
            return
        for path in sorted(active.root.rglob("*"), key=lambda item: item.as_posix()):
            if not path.is_file() or path.name.startswith("."):
                continue
            relative = path.relative_to(active.root).as_posix()
            validate_kb_path(relative)
            if relative in excluding:
                continue
            content = path.read_bytes()
            stat = path.stat()
            yield MirrorFile(
                path=relative,
                content=content,
                md5=hashlib.md5(content).hexdigest(),
                size=len(content),
                mtime=_mtime_of(stat.st_mtime),
            )

    # ------------------------------------------------------------------ 切换

    def apply_bundle(
        self,
        payload: bytes,
        *,
        expected_from: str | None,
        expected_to: str,
        expected_bundle_md5: str | None = None,
    ) -> ApplyResult:
        """校验并原子切换到一个新版本；失败时旧镜像一个字节都不变。"""
        verified = verify_bundle(
            payload,
            expected_from=expected_from,
            expected_to=expected_to,
            expected_bundle_md5=expected_bundle_md5,
            max_bundle_bytes=self._max_bundle_bytes,
            max_files=self._max_files,
            max_unpacked_bytes=self._max_bundle_bytes,
        )
        self._check_file_sizes(verified)
        return self._apply_verified(verified)

    def apply_bundle_file(
        self,
        path: str | Path,
        *,
        expected_from: str | None,
        expected_to: str,
        expected_bundle_md5: str | None = None,
    ) -> ApplyResult:
        """从磁盘上的包流式校验并切换；内存只保留单块与单个文件。"""
        verified = verify_bundle_file(
            path,
            expected_from=expected_from,
            expected_to=expected_to,
            expected_bundle_md5=expected_bundle_md5,
            max_bundle_bytes=self._max_bundle_bytes,
            max_files=self._max_files,
            max_unpacked_bytes=self._max_bundle_bytes,
        )
        self._check_change_sizes(verified)
        return self._apply_verified(verified)

    def _apply_verified(self, verified: VerifiedBundle) -> ApplyResult:
        expected_to = verified.to_version
        current = self.active()
        if (
            current is not None
            and current.version == expected_to
            and current.manifest_md5 == verified.manifest.manifest_md5
        ):
            return ApplyResult(
                version=expected_to,
                from_version=verified.from_version,
                mode=verified.mode,
                changed_files=len(verified.changes),
                manifest_md5=verified.manifest.manifest_md5,
                applied=False,
                generation=current.generation,
                previous_version=None,
            )
        if verified.mode == "delta" and (
            current is None or current.version != verified.from_version
        ):
            raise _not_found(
                "增量包的基版本不在本地镜像中",
                reason="base_missing",
                from_version=verified.from_version,
                active_version=None if current is None else current.version,
            )

        generation = new_ulid()
        self.versions_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        staging = self.tmp_dir / f"mirror-{generation}"
        if staging.exists():
            shutil.rmtree(staging)

        try:
            if verified.mode == "delta":
                assert current is not None
                shutil.copytree(self.versions_dir / current.version, staging)
                (staging / _MANIFEST_NAME).unlink(missing_ok=True)
            else:
                staging.mkdir(parents=True)
            self._apply_changes(staging, verified)
            self._check_staging_matches_manifest(staging, verified)
            index_terms = (
                self.index_terms(current)
                if current is not None and verified.mode == "delta"
                else {}
            )
            for change in verified.changes:
                index_terms.pop(change.path, None)
            index_terms.update(verified.index_terms)
            self._write_version_meta(
                staging,
                version=expected_to,
                generation=generation,
                manifest_md5=verified.manifest.manifest_md5,
                files=verified.manifest.files,
                index_terms=index_terms,
            )
            target = self.versions_dir / expected_to
            active_generation = self._install_version(staging, target, verified, generation)
            self._write_active(version=expected_to, generation=active_generation)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise

        previous = None if current is None else current.version
        self._cleanup(keep={expected_to, previous})
        return ApplyResult(
            version=expected_to,
            from_version=verified.from_version,
            mode=verified.mode,
            changed_files=len(verified.changes),
            manifest_md5=verified.manifest.manifest_md5,
            applied=True,
            generation=active_generation,
            previous_version=previous,
        )

    # ------------------------------------------------------------------ 内部

    def _apply_changes(self, staging: Path, verified: VerifiedBundle) -> None:
        if verified.source is not None:
            self._extract_changes(staging, verified, verified.source)
            return
        for change in verified.changes:
            target = ensure_within_root(staging, change.path)
            if change.action == "delete":
                target.unlink(missing_ok=True)
                continue
            content = verified.files[change.path]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)

    def _extract_changes(self, staging: Path, verified: VerifiedBundle, bundle_path: Path) -> None:
        try:
            archive = zipfile.ZipFile(bundle_path, "r")
        except (zipfile.BadZipFile, OSError) as exc:
            raise _hash_error("zip_corrupt", detail=str(exc)) from exc
        with archive:
            for change in verified.changes:
                target = ensure_within_root(staging, change.path)
                if change.action == "delete":
                    target.unlink(missing_ok=True)
                    continue
                info = archive.getinfo(f"files/{change.path}")
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    with archive.open(info) as reader, target.open("wb") as writer:
                        shutil.copyfileobj(reader, writer, 1024 * 1024)
                except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError) as exc:
                    raise _hash_error("zip_corrupt", detail=str(exc)) from exc

    def _check_staging_matches_manifest(self, staging: Path, verified: VerifiedBundle) -> None:
        for entry in verified.manifest.files:
            target = ensure_within_root(staging, entry.path)
            if not target.is_file():
                raise _hash_error("missing_file", path=entry.path)
            content = target.read_bytes()
            if len(content) != entry.size or hashlib.md5(content).hexdigest() != entry.md5:
                raise _hash_error("file_md5", path=entry.path)

    def _check_file_sizes(self, verified: VerifiedBundle) -> None:
        for path, content in verified.files.items():
            if len(content) > self._max_file_bytes:
                raise _too_large(
                    "file_size",
                    path=path,
                    size=len(content),
                    max_bytes=self._max_file_bytes,
                )

    def _check_change_sizes(self, verified: VerifiedBundle) -> None:
        by_path = {item.path: item for item in verified.manifest.files}
        for change in verified.changes:
            if change.action == "delete":
                continue
            size = by_path[change.path].size
            if size > self._max_file_bytes:
                raise _too_large(
                    "file_size",
                    path=change.path,
                    size=size,
                    max_bytes=self._max_file_bytes,
                )

    def _install_version(
        self,
        staging: Path,
        target: Path,
        verified: VerifiedBundle,
        generation: str,
    ) -> str:
        if target.exists():
            existing = self._load_version(target.name)
            if existing is None:
                shutil.rmtree(target)
            elif existing.manifest_md5 != verified.manifest.manifest_md5:
                raise _hash_error("version_conflict", version=target.name, path=_MANIFEST_NAME)
            else:
                shutil.rmtree(staging)
                return existing.generation
        os.replace(staging, target)
        return generation

    def _write_version_meta(
        self,
        root: Path,
        *,
        version: str,
        generation: str,
        manifest_md5: str,
        files: tuple[ManifestFile, ...],
        index_terms: Mapping[str, IndexTerms],
    ) -> None:
        payload = {
            "version": version,
            "generation": generation,
            "manifest_md5": manifest_md5,
            "applied_at": to_rfc3339(datetime.now(UTC)),
            "files": [{"path": item.path, "md5": item.md5, "size": item.size} for item in files],
            "search_index": {
                "schema": INDEX_SCHEMA,
                "entries": {path: terms.to_wire() for path, terms in index_terms.items()},
            },
        }
        _write_json(root / _MANIFEST_NAME, payload)

    def _write_active(self, *, version: str, generation: str) -> None:
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        temporary = self.tmp_dir / f"active-{new_ulid()}.json"
        _write_json(temporary, {"version": version, "generation": generation})
        os.replace(temporary, self.mirror_dir / _ACTIVE_NAME)

    def _read_active_document(self) -> _ActiveDocument | None:
        path = self.mirror_dir / _ACTIVE_NAME
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict):
            return None
        version = raw.get("version")
        generation = raw.get("generation")
        if not isinstance(version, str) or not isinstance(generation, str):
            return None
        try:
            version_key(version)
        except ValueError:
            return None
        return _ActiveDocument(version=version, generation=generation)

    def _load_version(self, version: str) -> ActiveMirror | None:
        root = self.versions_dir / version
        meta_path = root / _MANIFEST_NAME
        if not root.is_dir() or not meta_path.is_file():
            return None
        try:
            raw = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict) or raw.get("version") != version:
            return None
        manifest_md5 = raw.get("manifest_md5")
        generation = raw.get("generation")
        entries = raw.get("files")
        if (
            not isinstance(manifest_md5, str)
            or not isinstance(generation, str)
            or not isinstance(entries, list)
        ):
            return None
        files: list[MirrorEntry] = []
        for entry in entries:
            if not isinstance(entry, dict):
                return None
            path = entry.get("path")
            md5 = entry.get("md5")
            size = entry.get("size")
            if (
                not isinstance(path, str)
                or not isinstance(md5, str)
                or not isinstance(size, int)
                or isinstance(size, bool)
            ):
                return None
            try:
                validate_kb_path(path)
            except CogLinkError:
                return None
            files.append(MirrorEntry(path=path, md5=md5, size=size))
        return ActiveMirror(
            version=version,
            generation=generation,
            root=root,
            manifest_md5=manifest_md5,
            files=tuple(files),
        )

    def _recover(self) -> ActiveMirror | None:
        if not self.versions_dir.is_dir():
            return None
        candidates: list[tuple[tuple[int, int], str]] = []
        for path in self.versions_dir.iterdir():
            if not path.is_dir():
                continue
            try:
                key = version_key(path.name)
            except ValueError:
                continue
            if (path / _MANIFEST_NAME).is_file():
                candidates.append((key, path.name))
        if not candidates:
            return None
        candidates.sort()
        latest = self._load_version(candidates[-1][1])
        if latest is None:
            return None
        self._write_active(version=latest.version, generation=latest.generation)
        return latest

    def _cleanup(self, keep: set[str | None]) -> None:
        if not self.versions_dir.is_dir():
            return
        keep_versions = {item for item in keep if item is not None}
        for path in self.versions_dir.iterdir():
            if not path.is_dir() or path.name in keep_versions:
                continue
            try:
                version_key(path.name)
            except ValueError:
                continue
            shutil.rmtree(path)


@dataclass(frozen=True, slots=True)
class _ActiveDocument:
    version: str
    generation: str


def _write_json(path: Path, payload: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, sort_keys=True, separators=_COMPACT_SEPARATORS).encode("utf-8")
    temporary = path.with_name(f".{path.name}.{new_ulid()}.tmp")
    with temporary.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _mtime_of(timestamp: float) -> str:
    return to_rfc3339(datetime.fromtimestamp(timestamp, tz=UTC))


def _hash_error(reason: str, **details: object) -> CogLinkError:
    return CogLinkError(
        ErrorCode.E_KB_HASH_MISMATCH,
        "受管镜像校验失败",
        hint="重新下载完整包；旧镜像与索引保持可用",
        details={"reason": reason, **details},
    )


def _too_large(reason: str, **details: object) -> CogLinkError:
    return CogLinkError(
        ErrorCode.E_PAYLOAD_TOO_LARGE,
        "知识库文件超过本地限制",
        details={"reason": reason, **details},
    )


def _not_found(message: str, *, reason: str, **details: object) -> CogLinkError:
    return CogLinkError(
        ErrorCode.E_KB_VERSION_NOT_FOUND,
        message,
        details={"reason": reason, **details},
    )
