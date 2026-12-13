"""知识库增量包生成、full 降级与包校验（P3-05；`04` §五、`11` §5.2、§2 注 7）。

生成侧（`BundleService.plan/build`）只读已发布版本：

- `from` 不存在 → `mode=full`，reason=`base_unavailable`；
- delta 变更文件数 > 目标文件数 50% → `mode=full`，reason=`delta_too_large`；
- 生成的 delta 包大于 `max_bundle_mb` → 重建完整包，reason=`bundle_too_large`。

校验侧（`verify_bundle`）是 P3-09 原子切换前的唯一入口：先查路径与限额，再查
manifest/changes 的规范哈希和每个文件正文哈希；任何一步不符都抛 `CogLinkError`，
不返回部分结果。`details.reason` 按注 7 细分：

- 路径穿越/绝对路径/NUL/重复 → `E_INVALID_PATH`；
- 文件数、包大小、解压后大小超限 → `E_PAYLOAD_TOO_LARGE`；
- 包/manifest/单个文件哈希不符 → `E_KB_HASH_MISMATCH`。

成功返回的 `VerifiedBundle` 只含通过全部校验的内容；调用方拿不到「校验了一半」的包。
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from coglink.center.knowledge.manifest import ManifestFile, manifest_md5
from coglink.center.knowledge.release import FileChange, ReleaseManifest, ReleaseService
from coglink.center.knowledge.sync import NodeSyncService
from coglink.common.errors import CogLinkError
from coglink.kb.index import INDEX_SCHEMA, IndexTerms, prepare_index_terms
from coglink.protocol.errors import ErrorCode

__all__ = [
    "BundlePlan",
    "BundleService",
    "BuiltBundle",
    "MAX_SEARCH_INDEX_BYTES",
    "bundle_download_limit",
    "VerifiedBundle",
    "change_wire",
    "verify_bundle",
    "verify_bundle_file",
]

_JSON_SEPARATORS: Final = (",", ":")
_DELTA_ACTIONS: Final = frozenset({"add", "modify"})
_ALL_ACTIONS: Final = frozenset({"add", "modify", "delete"})
_MANIFEST_NAME: Final = "manifest.json"
_CHANGES_NAME: Final = "changes.json"
_FILES_PREFIX: Final = "files/"
_SEARCH_INDEX_NAME: Final = "search-index.json"
MAX_SEARCH_INDEX_BYTES: Final = 32 * 1024 * 1024
# 两个 ZIP 文件头（本地 30 字节、中央目录 46 字节）与 ASCII 文件名。
_SEARCH_INDEX_HEADERS: Final = 30 + 46 + 2 * len(_SEARCH_INDEX_NAME)


def bundle_download_limit(max_bundle_bytes: int) -> int:
    return max_bundle_bytes + MAX_SEARCH_INDEX_BYTES + _SEARCH_INDEX_HEADERS


@dataclass(frozen=True, slots=True)
class BundlePlan:
    from_version: str | None
    to_version: str
    mode: str
    reason: str | None
    manifest: ReleaseManifest
    changes: tuple[FileChange, ...]


@dataclass(frozen=True, slots=True)
class BuiltBundle:
    payload: bytes
    from_version: str | None
    to_version: str
    mode: str
    reason: str | None
    manifest_md5: str
    bundle_md5: str
    changed_files: int


@dataclass(frozen=True, slots=True)
class VerifiedBundle:
    from_version: str | None
    to_version: str
    mode: str
    manifest: ReleaseManifest
    changes: tuple[FileChange, ...]
    files: dict[str, bytes]
    bundle_md5: str
    source: Path | None = None
    index_terms: dict[str, IndexTerms] = field(default_factory=dict)


class BundleService:
    """在 `ReleaseService` 之上生成/校验包；可选把失败写入 `kb_sync_event`。"""

    def __init__(
        self,
        release: ReleaseService,
        sync: NodeSyncService | None = None,
        *,
        max_bundle_mb: int = 200,
        max_files: int = 20000,
        max_unpacked_bytes: int | None = None,
    ) -> None:
        self._release = release
        self._sync = sync
        self._max_bundle_bytes = max_bundle_mb * 1024 * 1024
        self._max_files = max_files
        self._max_unpacked_bytes = (
            self._max_bundle_bytes if max_unpacked_bytes is None else max_unpacked_bytes
        )

    # ------------------------------------------------------------------ 生成

    async def plan(self, version: str, from_version: str | None) -> BundlePlan:
        manifest = await self._release.get_manifest(version)
        if from_version is None:
            return _full_plan(manifest, None, None)
        try:
            changes = await self._release.diff(from_version, version)
        except CogLinkError as exc:
            if exc.code is not ErrorCode.E_KB_VERSION_NOT_FOUND:
                raise
            return _full_plan(manifest, from_version, "base_unavailable")

        # 「delta 变更文件数 > 目标文件数 50%」用整数比较，避免浮点边界。
        if len(changes) * 2 > len(manifest.files):
            return _full_plan(manifest, from_version, "delta_too_large")
        return BundlePlan(
            from_version=from_version,
            to_version=version,
            mode="delta",
            reason=None,
            manifest=manifest,
            changes=changes,
        )

    async def build(
        self, version: str, from_version: str | None, *, include_index: bool = True
    ) -> BuiltBundle:
        plan = await self.plan(version, from_version)
        payload, original_size = await self._render(plan, include_index=include_index)
        if plan.mode == "delta" and original_size > self._max_bundle_bytes:
            plan = _full_plan(plan.manifest, plan.from_version, "bundle_too_large")
            payload, _ = await self._render(plan, include_index=include_index)
        return BuiltBundle(
            payload=payload,
            from_version=plan.from_version,
            to_version=plan.to_version,
            mode=plan.mode,
            reason=plan.reason,
            manifest_md5=plan.manifest.manifest_md5,
            bundle_md5=_md5(payload),
            changed_files=len(plan.changes),
        )

    async def _render(self, plan: BundlePlan, *, include_index: bool) -> tuple[bytes, int]:
        manifest_payload: dict[str, object] = {
            "version": plan.manifest.version,
            "manifest_md5": plan.manifest.manifest_md5,
            "files": [
                {"path": item.path, "md5": item.md5, "size": item.size}
                for item in plan.manifest.files
            ],
        }
        changes_payload = {
            "from_version": plan.from_version,
            "to_version": plan.to_version,
            "mode": plan.mode,
            "manifest_md5": plan.manifest.manifest_md5,
            "changes": [change_wire(item) for item in plan.changes],
        }

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            index: dict[str, object] | None = {} if include_index else None
            index_size = len(_compact_json({"schema": INDEX_SCHEMA, "entries": {}}))
            archive.writestr(_MANIFEST_NAME, _compact_json(manifest_payload))
            archive.writestr(_CHANGES_NAME, _compact_json(changes_payload))
            for item in plan.changes:
                if item.action == "delete":
                    continue
                assert item.md5 is not None
                original = await self._release.released_original(item.path, item.md5)
                archive.writestr(f"{_FILES_PREFIX}{item.path}", original)
                if index is not None:
                    terms = prepare_index_terms(item.path, original).to_wire()
                    index_size += len(_compact_json({item.path: terms})) - 2 + bool(index)
                    if index_size > MAX_SEARCH_INDEX_BYTES:
                        index = None  # 保留原文包，客户端用已同步的原文建立索引。
                    else:
                        index[item.path] = terms
            if index is not None:
                # STORED 避免接近预算时 DEFLATE 产生额外字节。
                archive.writestr(
                    _SEARCH_INDEX_NAME,
                    _compact_json({"schema": INDEX_SCHEMA, "entries": index}),
                    compress_type=zipfile.ZIP_STORED,
                )
        payload = buffer.getvalue()
        original_size = len(payload)
        if index is not None:
            original_size -= index_size + _SEARCH_INDEX_HEADERS
        return payload, original_size

    # ------------------------------------------------------------------ 校验

    def verify(
        self,
        payload: bytes,
        *,
        expected_from: str | None,
        expected_to: str,
        expected_bundle_md5: str | None = None,
    ) -> VerifiedBundle:
        return verify_bundle(
            payload,
            expected_from=expected_from,
            expected_to=expected_to,
            expected_bundle_md5=expected_bundle_md5,
            max_bundle_bytes=self._max_bundle_bytes,
            max_files=self._max_files,
            max_unpacked_bytes=self._max_unpacked_bytes,
        )

    async def verify_download(
        self,
        *,
        node_id: str,
        request_id: str,
        payload: bytes,
        expected_from: str | None,
        expected_to: str,
        expected_bundle_md5: str | None = None,
        duration_ms: int = 0,
    ) -> VerifiedBundle:
        """校验下载包；失败写 `kb_sync_event` 安全告警，成功写下载记录。

        P3-09 的原子切换应只消费本方法的返回值：失败时没有「部分文件」可切换。
        """
        try:
            verified = self.verify(
                payload,
                expected_from=expected_from,
                expected_to=expected_to,
                expected_bundle_md5=expected_bundle_md5,
            )
        except CogLinkError as exc:
            if self._sync is not None:
                await self._sync.record_failure(
                    node_id=node_id,
                    request_id=request_id,
                    kind="download",
                    from_version=expected_from,
                    to_version=expected_to,
                    mode=None,
                    error_code=exc.code.value,
                    bytes_downloaded=len(payload),
                    duration_ms=duration_ms,
                )
            raise

        if self._sync is not None:
            await self._sync.record_download(
                node_id=node_id,
                request_id=request_id,
                from_version=verified.from_version,
                to_version=verified.to_version,
                bytes_downloaded=len(payload),
                duration_ms=duration_ms,
                mode=verified.mode,
            )
        return verified


# ---------------------------------------------------------------------- 校验实现


def verify_bundle(
    payload: bytes,
    *,
    expected_from: str | None,
    expected_to: str,
    expected_bundle_md5: str | None = None,
    max_bundle_bytes: int = 200 * 1024 * 1024,
    max_files: int = 20000,
    max_unpacked_bytes: int | None = None,
) -> VerifiedBundle:
    """校验一个完整包；任何不符都抛错，成功才返回可切换内容。"""
    unpacked_limit = max_bundle_bytes if max_unpacked_bytes is None else max_unpacked_bytes
    actual_bundle_md5 = _md5(payload)
    _check_bundle_md5(actual_bundle_md5, expected_bundle_md5)
    if len(payload) > bundle_download_limit(max_bundle_bytes):
        raise _too_large("bundle_size", size=len(payload), max_bytes=max_bundle_bytes)

    try:
        archive = zipfile.ZipFile(io.BytesIO(payload))
    except (zipfile.BadZipFile, OSError) as exc:
        raise _hash_error("zip_corrupt", detail=str(exc)) from exc

    with archive:
        return _verify_archive(
            archive,
            bundle_md5=actual_bundle_md5,
            expected_from=expected_from,
            expected_to=expected_to,
            max_files=max_files,
            max_unpacked_bytes=unpacked_limit,
            max_bundle_bytes=max_bundle_bytes,
            bundle_size=len(payload),
            keep_contents=True,
            source=None,
        )


def verify_bundle_file(
    path: str | Path,
    *,
    expected_from: str | None,
    expected_to: str,
    expected_bundle_md5: str | None = None,
    max_bundle_bytes: int = 200 * 1024 * 1024,
    max_files: int = 20000,
    max_unpacked_bytes: int | None = None,
) -> VerifiedBundle:
    """从磁盘上的包文件校验；逐条流式读取，不把整包或全部正文放进内存。"""
    unpacked_limit = max_bundle_bytes if max_unpacked_bytes is None else max_unpacked_bytes
    source = Path(path)
    size = source.stat().st_size
    if size > bundle_download_limit(max_bundle_bytes):
        raise _too_large("bundle_size", size=size, max_bytes=max_bundle_bytes)
    actual_bundle_md5 = _md5_file(source)
    _check_bundle_md5(actual_bundle_md5, expected_bundle_md5)

    try:
        archive = zipfile.ZipFile(source, "r")
    except (zipfile.BadZipFile, OSError) as exc:
        raise _hash_error("zip_corrupt", detail=str(exc)) from exc

    with archive:
        return _verify_archive(
            archive,
            bundle_md5=actual_bundle_md5,
            expected_from=expected_from,
            expected_to=expected_to,
            max_files=max_files,
            max_unpacked_bytes=unpacked_limit,
            max_bundle_bytes=max_bundle_bytes,
            bundle_size=size,
            keep_contents=False,
            source=source,
        )


def _verify_archive(
    archive: zipfile.ZipFile,
    *,
    bundle_md5: str,
    expected_from: str | None,
    expected_to: str,
    max_files: int,
    max_unpacked_bytes: int,
    max_bundle_bytes: int,
    bundle_size: int,
    keep_contents: bool,
    source: Path | None,
) -> VerifiedBundle:
    infos = archive.infolist()
    names = [info.filename for info in infos]
    duplicates = _duplicates(names)
    if duplicates:
        raise _path_error("duplicate", path=duplicates[0])

    manifest_info: zipfile.ZipInfo | None = None
    changes_info: zipfile.ZipInfo | None = None
    index_info: zipfile.ZipInfo | None = None
    file_infos: dict[str, zipfile.ZipInfo] = {}
    for info in infos:
        name = info.filename
        if _is_symlink(info):
            raise _path_error("symlink", path=name)
        if name == _MANIFEST_NAME:
            manifest_info = info
            continue
        if name == _CHANGES_NAME:
            changes_info = info
            continue
        if name == _SEARCH_INDEX_NAME:
            index_info = info
            continue
        if not name.startswith(_FILES_PREFIX):
            raise _path_error("unexpected_entry", path=name)
        relative = name[len(_FILES_PREFIX) :]
        _validate_path(relative)
        file_infos[relative] = info

    if manifest_info is None or changes_info is None:
        raise _hash_error("missing_metadata")
    if len(file_infos) > max_files:
        raise _too_large("file_count", count=len(file_infos), max_files=max_files)

    if index_info is not None:
        index_size = max(index_info.file_size, index_info.compress_size)
        if index_size > MAX_SEARCH_INDEX_BYTES:
            raise _too_large("search_index_size", size=index_size, max_bytes=MAX_SEARCH_INDEX_BYTES)
        bundle_size -= index_info.compress_size + _SEARCH_INDEX_HEADERS
    if bundle_size > max_bundle_bytes:
        raise _too_large("bundle_size", size=bundle_size, max_bytes=max_bundle_bytes)

    total_size = sum(info.file_size for info in infos if info is not index_info)
    if total_size > max_unpacked_bytes:
        raise _too_large("unpacked_size", size=total_size, max_bytes=max_unpacked_bytes)

    manifest_json = _read_json(archive, manifest_info, label="manifest_json")
    manifest = _parse_manifest(manifest_json)
    changes = _parse_changes(
        _read_json(archive, changes_info, label="changes_json"),
        manifest=manifest,
    )
    if manifest.version != expected_to:
        raise _hash_error("to_version", expected=expected_to, actual=manifest.version)
    if expected_from is not None and changes.from_version != expected_from:
        raise _hash_error("from_version", expected=expected_from, actual=changes.from_version)

    _check_entry_set(file_infos, changes.mode, changes.changes, manifest)
    assert isinstance(manifest_json, dict)
    raw_index = (
        _read_json(archive, index_info, label="search_index")
        if index_info is not None
        else manifest_json.get("search_index")
    )
    if index_info is not None and (raw_index is None or "search_index" in manifest_json):
        raise _hash_error("search_index")
    index_terms = _parse_index(raw_index, file_infos)

    by_path = {item.path: item for item in manifest.files}
    files: dict[str, bytes] = {}
    for path, info in file_infos.items():
        target = by_path[path]
        if keep_contents:
            content = _read_entry(archive, info)
            if len(content) != target.size:
                raise _hash_error("file_size", path=path, expected=target.size, actual=len(content))
            actual_md5 = _md5(content)
            if actual_md5 != target.md5:
                raise _hash_error("file_md5", path=path, expected=target.md5, actual=actual_md5)
            files[path] = content
        else:
            actual_size, actual_md5 = _hash_entry(archive, info)
            if actual_size != target.size:
                raise _hash_error("file_size", path=path, expected=target.size, actual=actual_size)
            if actual_md5 != target.md5:
                raise _hash_error("file_md5", path=path, expected=target.md5, actual=actual_md5)

    return VerifiedBundle(
        from_version=changes.from_version,
        to_version=manifest.version,
        mode=changes.mode,
        manifest=manifest,
        changes=changes.changes,
        files=files,
        bundle_md5=bundle_md5,
        source=source,
        index_terms=index_terms,
    )


def _parse_index(
    raw: object, files: Mapping[str, zipfile.ZipInfo]
) -> dict[str, IndexTerms]:
    if raw is None:
        return {}  # 兼容旧 Center 的同步包。
    if not isinstance(raw, dict) or not isinstance(raw.get("schema"), str):
        raise _hash_error("search_index")
    if raw["schema"] != INDEX_SCHEMA:
        return {}  # 旧 Client 从随包原文重建。
    entries = raw.get("entries")
    if not isinstance(entries, dict) or entries.keys() != files.keys():
        raise _hash_error("search_index_entries")
    terms: dict[str, IndexTerms] = {}
    for path in files:
        entry = IndexTerms.from_wire(entries[path])
        if entry is None:
            raise _hash_error("search_index_entry", path=path)
        terms[path] = entry
    return terms


@dataclass(frozen=True, slots=True)
class _ParsedChanges:
    from_version: str | None
    to_version: str
    mode: str
    manifest_md5: str
    changes: tuple[FileChange, ...]


def _parse_manifest(raw: object) -> ReleaseManifest:
    if not isinstance(raw, dict):
        raise _hash_error("manifest_json")
    version = raw.get("version")
    declared = raw.get("manifest_md5")
    entries = raw.get("files")
    if (
        not isinstance(version, str)
        or not isinstance(declared, str)
        or not isinstance(entries, list)
    ):
        raise _hash_error("manifest_json")

    files: list[ManifestFile] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise _hash_error("manifest_json")
        path = entry.get("path")
        md5 = entry.get("md5")
        size = entry.get("size")
        if (
            not isinstance(path, str)
            or not isinstance(md5, str)
            or not isinstance(size, int)
            or isinstance(size, bool)
            or size < 0
        ):
            raise _hash_error("manifest_json")
        _validate_path(path)
        if path in seen:
            raise _path_error("duplicate", path=path)
        seen.add(path)
        files.append(ManifestFile(path=path, md5=md5, size=size))

    computed = manifest_md5(files)
    if computed != declared:
        raise _hash_error("manifest_md5", expected=declared, actual=computed)
    return ReleaseManifest(
        version=version,
        manifest_md5=declared,
        files=tuple(sorted(files, key=lambda item: item.path.encode("utf-8"))),
    )


def _parse_changes(raw: object, *, manifest: ReleaseManifest) -> _ParsedChanges:
    if not isinstance(raw, dict):
        raise _hash_error("changes_json")
    from_version = raw.get("from_version")
    to_version = raw.get("to_version")
    mode = raw.get("mode")
    declared = raw.get("manifest_md5")
    entries = raw.get("changes")
    if (
        (from_version is not None and not isinstance(from_version, str))
        or not isinstance(to_version, str)
        or mode not in {"delta", "full"}
        or not isinstance(declared, str)
        or not isinstance(entries, list)
    ):
        raise _hash_error("changes_json")
    if to_version != manifest.version:
        raise _hash_error("to_version", expected=manifest.version, actual=to_version)
    if declared != manifest.manifest_md5:
        raise _hash_error("manifest_md5", expected=manifest.manifest_md5, actual=declared)

    by_path = {item.path: item for item in manifest.files}
    changes: list[FileChange] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise _hash_error("changes_json")
        path = entry.get("path")
        action = entry.get("action")
        if not isinstance(path, str) or action not in _ALL_ACTIONS:
            raise _hash_error("changes_json")
        _validate_path(path)
        if path in seen:
            raise _path_error("duplicate", path=path)
        seen.add(path)

        if action == "delete":
            if path in by_path:
                raise _hash_error("changes_mismatch", path=path)
            changes.append(FileChange(path=path, action="delete", md5=None, size=None))
            continue

        target = by_path.get(path)
        if target is None:
            raise _hash_error("changes_mismatch", path=path)
        if entry.get("md5") != target.md5 or entry.get("size") != target.size:
            raise _hash_error("changes_mismatch", path=path)
        changes.append(FileChange(path=path, action=str(action), md5=target.md5, size=target.size))

    return _ParsedChanges(
        from_version=from_version,
        to_version=to_version,
        mode=str(mode),
        manifest_md5=declared,
        changes=tuple(changes),
    )


def _check_entry_set(
    file_infos: dict[str, zipfile.ZipInfo],
    mode: str,
    changes: Sequence[FileChange],
    manifest: ReleaseManifest,
) -> None:
    payload_paths = {item.path for item in changes if item.action != "delete"}
    if set(file_infos) != payload_paths:
        raise _hash_error(
            "changes_mismatch",
            expected=sorted(payload_paths),
            actual=sorted(file_infos),
        )
    if mode == "full":
        if any(item.action == "delete" for item in changes):
            raise _hash_error("changes_mismatch")
        manifest_paths = {item.path for item in manifest.files}
        if payload_paths != manifest_paths:
            raise _hash_error(
                "changes_mismatch",
                expected=sorted(manifest_paths),
                actual=sorted(payload_paths),
            )


def _read_json(archive: zipfile.ZipFile, info: zipfile.ZipInfo, *, label: str) -> object:
    raw = _read_entry(archive, info)
    try:
        parsed: object = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise _hash_error(label, detail=str(exc)) from exc
    return parsed


def _read_entry(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    try:
        return archive.read(info)
    except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError) as exc:
        raise _hash_error("zip_corrupt", detail=str(exc)) from exc


def _hash_entry(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    chunk_size: int = 1024 * 1024,
) -> tuple[int, str]:
    """流式读取单个条目并计算大小/MD5，不保留正文。"""
    digest = hashlib.md5()
    total = 0
    try:
        with archive.open(info) as handle:
            for chunk in iter(lambda: handle.read(chunk_size), b""):
                total += len(chunk)
                digest.update(chunk)
    except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError) as exc:
        raise _hash_error("zip_corrupt", detail=str(exc)) from exc
    return total, digest.hexdigest()


def _validate_path(path: str) -> None:
    reason = _path_reason(path)
    if reason is not None:
        raise _path_error(reason, path=path)


def _path_reason(path: str) -> str | None:
    if not path:
        return "empty"
    if "\x00" in path:
        return "nul"
    if "\\" in path:
        return "backslash"
    if path.startswith("/"):
        return "absolute"
    if ":" in path.split("/", 1)[0]:
        return "absolute"
    if path.endswith("/"):
        return "segment"
    for segment in path.split("/"):
        if segment == "..":
            return "traversal"
        if segment in {"", "."}:
            return "segment"
    return None


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    return (info.external_attr >> 16) & 0o170000 == 0o120000


def _duplicates(names: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    duplicates: list[str] = []
    for name in names:
        if name in seen:
            duplicates.append(name)
        seen.add(name)
    return duplicates


def _full_plan(
    manifest: ReleaseManifest,
    from_version: str | None,
    reason: str | None,
) -> BundlePlan:
    changes = tuple(
        FileChange(path=item.path, action="add", md5=item.md5, size=item.size)
        for item in manifest.files
    )
    return BundlePlan(
        from_version=from_version,
        to_version=manifest.version,
        mode="full",
        reason=reason,
        manifest=manifest,
        changes=changes,
    )


def change_wire(item: FileChange) -> dict[str, object]:
    payload: dict[str, object] = {"path": item.path, "action": item.action}
    if item.md5 is not None:
        payload["md5"] = item.md5
    if item.size is not None:
        payload["size"] = item.size
    return payload


def _compact_json(payload: Mapping[str, object]) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=_JSON_SEPARATORS, ensure_ascii=False
    ).encode("utf-8")


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _md5_file(path: Path, *, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.md5()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _check_bundle_md5(actual: str, expected: str | None) -> None:
    if expected is not None and expected != actual:
        raise _hash_error("package_md5", expected=expected, actual=actual)


def _path_error(reason: str, *, path: str) -> CogLinkError:
    return CogLinkError(
        ErrorCode.E_INVALID_PATH,
        "知识库包包含非法路径",
        hint="包内路径必须是相对路径，禁止穿越、绝对路径、NUL、反斜杠与重复条目",
        details={"reason": reason, "path": path},
    )


def _too_large(reason: str, **details: object) -> CogLinkError:
    return CogLinkError(
        ErrorCode.E_PAYLOAD_TOO_LARGE,
        "知识库包超过大小或数量限制",
        details={"reason": reason, **details},
    )


def _hash_error(reason: str, **details: object) -> CogLinkError:
    return CogLinkError(
        ErrorCode.E_KB_HASH_MISMATCH,
        "知识库包哈希校验失败",
        hint="重新下载完整包；包、manifest 或单个文件内容与声明不一致",
        details={"reason": reason, **details},
    )
