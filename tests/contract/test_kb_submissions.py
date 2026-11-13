"""P3-03：草稿、提交、审核与 apply-to-draft 的服务层契约。

`specs/R3-P3.md` §2 注 2 把 SUB-004~007 的验收面放在服务层：本轮没有 Admin KB
写路由。SUB-001/002 同样按服务层判定，回执形状与 `11` §6.3 一致。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

from coglink.center.knowledge.draft import Draft, DraftService
from coglink.center.knowledge.paths import validate_relative_path
from coglink.center.knowledge.release import FileChange, ReleaseService
from coglink.center.knowledge.submission import (
    MAX_REVIEW_COMMENT_LENGTH,
    Submission,
    SubmissionChange,
    SubmissionReceipt,
    SubmissionService,
)
from coglink.common.db import Database, SingleWriter, default_migrations_dir
from coglink.common.errors import CogLinkError
from coglink.protocol.errors import ErrorCode


@dataclass(frozen=True, slots=True)
class Kb:
    db: Database
    release: ReleaseService
    draft: DraftService
    submissions: SubmissionService


@pytest.fixture
async def kb(tmp_path: Path) -> AsyncIterator[Kb]:
    database = Database(
        path=tmp_path / "knowledge.db",
        migrations_dir=default_migrations_dir("center_knowledge"),
    )
    database.migrate()
    writer = SingleWriter(database, name="kb-submission-test")
    await writer.start()
    release = ReleaseService(writer)
    draft = DraftService(writer, release)
    submissions = SubmissionService(writer, release, draft)
    try:
        await _seed_release(draft, release)
        yield Kb(db=database, release=release, draft=draft, submissions=submissions)
    finally:
        await writer.close()


async def _seed_release(draft: DraftService, release: ReleaseService) -> None:
    await draft.put_file(
        path="知识库/网络/板卡.md",
        content=b"# board v1\n",
        expected_revision=1,
        updated_by="fixture-admin",
    )
    await release.publish(summary="V1.0", created_by="fixture-admin")


def _rows(db: Database, sql: str, params: Sequence[object] = ()) -> list[sqlite3.Row]:
    conn = db.connect()
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _scalar(db: Database, sql: str, params: Sequence[object] = ()) -> object:
    rows = _rows(db, sql, params)
    return rows[0][0]


async def _submit(
    kb: Kb,
    *,
    node_id: str = "node-home",
    base_version: str | None = "V1.0",
    summary: str = "测试提交",
    changes: Sequence[SubmissionChange],
) -> SubmissionReceipt:
    return await kb.submissions.create(
        node_id=node_id,
        base_version=base_version,
        summary=summary,
        changes=changes,
    )


async def test_sub_001_duplicate_content_is_marked_not_merged(kb: Kb) -> None:
    """SUB-001：相同内容重复提交 → duplicates 标记，不自动合并/改路径。"""
    change = SubmissionChange(path="docs/新增.md", action="add", content=b"same body")

    first = await _submit(kb, changes=[change])
    assert first.duplicates == ()

    second = await _submit(kb, changes=[change])
    assert second.submission.submission_id != first.submission.submission_id
    assert second.duplicates == (
        {"path": "docs/新增.md", "existing_submission_id": first.submission.submission_id},
    )

    # 两份提交都在，路径与动作原样保留；重复只标记，不合并。
    rows = _rows(
        kb.db,
        "SELECT submission_id, status FROM kb_submission ORDER BY created_at, submission_id",
    )
    assert sorted((row["submission_id"], row["status"]) for row in rows) == sorted(
        [
            (first.submission.submission_id, "pending"),
            (second.submission.submission_id, "pending"),
        ]
    )
    files = _rows(kb.db, "SELECT submission_id, path, action FROM kb_submission_file ORDER BY path")
    assert [(row["path"], row["action"]) for row in files] == [
        ("docs/新增.md", "add"),
        ("docs/新增.md", "add"),
    ]

    # rejected 的提交不再参与去重：先拒掉第一份，再提交应只命中仍 pending 的第二份。
    await kb.submissions.review(
        first.submission.submission_id,
        status="rejected",
        comment="重复内容",
        reviewed_by="reviewer",
    )
    third = await _submit(kb, changes=[change])
    assert third.duplicates == (
        {"path": "docs/新增.md", "existing_submission_id": second.submission.submission_id},
    )


async def test_sub_001_rejected_submissions_are_out_of_scope(kb: Kb) -> None:
    """dedupe 比较范围 = 同节点未 rejected 的提交（`11` §2 注 7）。"""
    change = SubmissionChange(path="docs/only.md", action="add", content=b"only")
    first = await _submit(kb, changes=[change])
    await kb.submissions.review(
        first.submission.submission_id,
        status="rejected",
        comment="不要",
        reviewed_by="reviewer",
    )

    again = await _submit(kb, changes=[change])
    assert again.duplicates == ()


async def test_sub_002_receipt_has_metadata_only(kb: Kb) -> None:
    """SUB-002：回执不含正文/base64，只含元数据。"""
    body = b"# secret body\n"
    receipt = await _submit(
        kb,
        changes=[SubmissionChange(path="docs/n430.md", action="add", content=body)],
    )

    wire = receipt.to_wire()
    serialized = json.dumps(wire, ensure_ascii=False)

    assert "secret body" not in serialized
    assert "content" not in serialized
    assert "content_base64" not in serialized
    assert wire["file_count"] == 1

    files = wire["files"]
    assert isinstance(files, list)
    assert files == [
        {
            "path": "docs/n430.md",
            "action": "add",
            "bytes": len(body),
            "md5": receipt.submission.files[0].md5,
            "dedupe_key": receipt.submission.files[0].dedupe_key,
        }
    ]

    # 详情同样不回显正文，且状态来自真实落库。
    detail = (await kb.submissions.get(receipt.submission.submission_id)).to_wire()
    assert "content" not in json.dumps(detail, ensure_ascii=False)
    assert detail["status"] == "pending"


async def test_sub_004_pending_submission_cannot_be_applied(kb: Kb) -> None:
    """SUB-004：pending 直接 apply-to-draft → `E_KB_SUBMISSION_STATE`。"""
    receipt = await _submit(
        kb,
        changes=[SubmissionChange(path="docs/pending.md", action="add", content=b"pending")],
    )
    before = await kb.draft.get_draft()

    with pytest.raises(CogLinkError) as caught:
        await kb.submissions.apply_to_draft(
            receipt.submission.submission_id,
            updated_by="fixture-admin",
        )

    assert caught.value.code is ErrorCode.E_KB_SUBMISSION_STATE
    assert caught.value.details == {
        "submission_id": receipt.submission.submission_id,
        "status": "pending",
    }
    after = await kb.draft.get_draft()
    assert after.revision == before.revision
    assert after.files == before.files


async def test_sub_005_accepted_submission_cannot_be_rejected(kb: Kb) -> None:
    """SUB-005：accepted 再 rejected → 按状态机拒绝并保持原状态。"""
    receipt = await _submit(
        kb,
        changes=[SubmissionChange(path="docs/final.md", action="add", content=b"final")],
    )
    submission_id = receipt.submission.submission_id
    accepted = await kb.submissions.review(
        submission_id,
        status="accepted",
        comment="通过",
        reviewed_by="reviewer",
    )
    assert accepted.status == "accepted"
    assert accepted.review_comment == "通过"

    with pytest.raises(CogLinkError) as caught:
        await kb.submissions.review(
            submission_id,
            status="rejected",
            comment="反悔",
            reviewed_by="another-reviewer",
        )

    assert caught.value.code is ErrorCode.E_KB_SUBMISSION_STATE
    assert caught.value.details == {"submission_id": submission_id, "status": "accepted"}

    row = _rows(
        kb.db,
        "SELECT status, reviewed_by, review_comment FROM kb_submission WHERE submission_id = ?",
        (submission_id,),
    )[0]
    assert tuple(row) == ("accepted", "reviewer", "通过")


async def test_sub_006_overlong_review_comment_is_rejected(kb: Kb) -> None:
    """SUB-006：审核意见超长 → 校验失败，不截断后静默保存。"""
    receipt = await _submit(
        kb,
        changes=[SubmissionChange(path="docs/comment.md", action="add", content=b"comment")],
    )
    submission_id = receipt.submission.submission_id
    overlong = "x" * (MAX_REVIEW_COMMENT_LENGTH + 1)

    with pytest.raises(CogLinkError) as caught:
        await kb.submissions.review(
            submission_id,
            status="accepted",
            comment=overlong,
            reviewed_by="reviewer",
        )

    assert caught.value.code is ErrorCode.E_INVALID_PARAMS
    assert caught.value.details == {
        "field": "review_comment",
        "max_length": MAX_REVIEW_COMMENT_LENGTH,
    }
    row = _rows(
        kb.db,
        "SELECT status, review_comment FROM kb_submission WHERE submission_id = ?",
        (submission_id,),
    )[0]
    assert tuple(row) == ("pending", None)


async def test_sub_007_stale_draft_revision_conflicts(kb: Kb) -> None:
    """SUB-007：草稿 revision 过期 → `E_KB_REVISION_CONFLICT`，且不落任何改动。"""
    current = await kb.draft.get_draft()

    with pytest.raises(CogLinkError) as caught:
        await kb.draft.put_file(
            path="docs/stale.md",
            content=b"stale",
            expected_revision=current.revision + 1,
            updated_by="editor",
        )

    assert caught.value.code is ErrorCode.E_KB_REVISION_CONFLICT
    assert caught.value.details == {
        "expected_revision": current.revision + 1,
        "actual_revision": current.revision,
    }
    assert _scalar(kb.db, "SELECT COUNT(*) FROM kb_draft_file WHERE path = 'docs/stale.md'") == 0

    updated = await kb.draft.put_file(
        path="docs/stale.md",
        content=b"stale",
        expected_revision=current.revision,
        updated_by="editor",
    )
    assert updated.revision == current.revision + 1

    with pytest.raises(CogLinkError) as stale:
        await kb.draft.put_file(
            path="docs/stale.md",
            content=b"other",
            expected_revision=current.revision,
            updated_by="editor",
        )
    assert stale.value.code is ErrorCode.E_KB_REVISION_CONFLICT


async def test_draft_crud_marks_actions_and_supports_diff(kb: Kb) -> None:
    """草稿 CRUD：add/modify/delete 与 diff 的完整清单投影。"""
    draft = await kb.draft.get_draft()
    assert draft.base_version == "V1.0"
    assert draft.revision == 1
    assert draft.files == ()

    draft = await kb.draft.put_file(
        path="docs/new.md",
        content=b"new",
        expected_revision=1,
        updated_by="editor",
    )
    assert draft.revision == 2
    assert [(item.path, item.action) for item in draft.files] == [("docs/new.md", "add")]

    draft = await kb.draft.put_file(
        path="知识库/网络/板卡.md",
        content=b"# board v2\n",
        expected_revision=2,
        updated_by="editor",
    )
    assert [(item.path, item.action) for item in draft.files] == [
        ("docs/new.md", "add"),
        ("知识库/网络/板卡.md", "modify"),
    ]

    await kb.release.publish(summary="V1.1", created_by="fixture-admin")
    changes = await kb.release.diff("V1.0", "V1.1")
    assert changes == (
        FileChange(
            path="docs/new.md",
            action="add",
            md5=changes[0].md5,
            size=3,
        ),
        FileChange(
            path="知识库/网络/板卡.md",
            action="modify",
            md5=changes[1].md5,
            size=len(b"# board v2\n"),
        ),
    )

    draft = await kb.draft.delete_file(
        path="docs/new.md",
        expected_revision=1,
        updated_by="editor",
    )
    assert draft.revision == 2
    assert [(item.path, item.action) for item in draft.files] == [("docs/new.md", "delete")]


async def test_apply_to_draft_checks_base_conflict(kb: Kb) -> None:
    """apply-to-draft：提交基线落后于草稿基线 → `E_KB_BASE_VERSION_CONFLICT`。"""
    receipt = await _submit(
        kb,
        changes=[SubmissionChange(path="docs/late.md", action="add", content=b"late")],
    )
    submission_id = receipt.submission.submission_id
    await kb.submissions.review(
        submission_id,
        status="accepted",
        comment="通过",
        reviewed_by="reviewer",
    )

    await kb.draft.put_file(
        path="知识库/网络/板卡.md",
        content=b"# board v2\n",
        expected_revision=1,
        updated_by="fixture-admin",
    )
    await kb.release.publish(summary="V1.1", created_by="fixture-admin")

    with pytest.raises(CogLinkError) as caught:
        await kb.submissions.apply_to_draft(submission_id, updated_by="fixture-admin")

    assert caught.value.code is ErrorCode.E_KB_BASE_VERSION_CONFLICT
    assert caught.value.details == {"submission_base": "V1.0", "draft_base": "V1.1"}


async def test_apply_to_draft_after_acceptance(kb: Kb) -> None:
    """accepted 提交纳入草稿：文件进入草稿、revision 前移、状态仍为 accepted。"""
    receipt = await _submit(
        kb,
        changes=[SubmissionChange(path="docs/accepted.md", action="add", content=b"yes")],
    )
    submission: Submission = receipt.submission
    await kb.submissions.review(
        submission.submission_id,
        status="accepted",
        comment="可以",
        reviewed_by="reviewer",
    )

    draft: Draft = await kb.submissions.apply_to_draft(
        submission.submission_id,
        updated_by="fixture-admin",
    )
    assert draft.revision == 2
    assert [(item.path, item.action) for item in draft.files] == [("docs/accepted.md", "add")]
    assert (await kb.submissions.get(submission.submission_id)).status == "accepted"


async def test_concurrent_review_only_one_wins(kb: Kb) -> None:
    """并发审核同一提交：只能有一个终态，另一个 `E_KB_SUBMISSION_STATE`。"""
    receipt = await _submit(
        kb,
        changes=[SubmissionChange(path="docs/race.md", action="add", content=b"race")],
    )
    submission_id = receipt.submission.submission_id

    results = await asyncio.gather(
        kb.submissions.review(submission_id, status="accepted", comment=None, reviewed_by="a"),
        kb.submissions.review(submission_id, status="rejected", comment=None, reviewed_by="b"),
        return_exceptions=True,
    )
    successes = [item for item in results if isinstance(item, Submission)]
    failures = [item for item in results if isinstance(item, CogLinkError)]
    assert len(successes) == 1
    assert len(failures) == 1
    assert failures[0].code is ErrorCode.E_KB_SUBMISSION_STATE


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("", "empty"),
        ("a\x00b", "nul"),
        ("a\\b.md", "backslash"),
        ("/abs.md", "absolute"),
        ("docs/", "trailing_slash"),
        ("C:/x.md", "drive_prefix"),
        ("docs//x.md", "segment"),
        ("docs/../x.md", "segment"),
    ],
)
def test_invalid_paths_are_rejected(path: str, reason: str) -> None:
    """路径校验的每个拒绝分支都有自己的 reason，便于提交人定位。"""
    with pytest.raises(CogLinkError) as caught:
        validate_relative_path(path)
    assert caught.value.code is ErrorCode.E_INVALID_PATH
    assert caught.value.details == {"path": path, "reason": reason}


async def test_delete_draft_only_add_undoes_it(kb: Kb) -> None:
    """基线里没有的 add 被删除时直接撤销草稿行，而不是留下 delete。"""
    draft = await kb.draft.put_file(
        path="docs/temp.md",
        content=b"temp",
        expected_revision=1,
        updated_by="editor",
    )
    assert draft.revision == 2
    draft = await kb.draft.delete_file(
        path="docs/temp.md",
        expected_revision=2,
        updated_by="editor",
    )
    assert draft.revision == 3
    assert draft.files == ()


async def test_delete_unknown_path_is_path_missing(kb: Kb) -> None:
    with pytest.raises(CogLinkError) as caught:
        await kb.draft.delete_file(
            path="docs/not-there.md",
            expected_revision=1,
            updated_by="editor",
        )
    assert caught.value.code is ErrorCode.E_KB_PATH_MISSING
    assert caught.value.details == {"path": "docs/not-there.md", "base_version": "V1.0"}


async def test_submission_validation_errors(kb: Kb) -> None:
    """提交创建的各项校验失败都不落库。"""
    with pytest.raises(CogLinkError) as empty:
        await kb.submissions.create(
            node_id="node-home", base_version="V1.0", summary="", changes=[]
        )
    assert empty.value.code is ErrorCode.E_INVALID_PARAMS

    with pytest.raises(CogLinkError) as duplicate:
        await kb.submissions.create(
            node_id="node-home",
            base_version="V1.0",
            summary="",
            changes=[
                SubmissionChange(path="a.md", action="add", content=b"a"),
                SubmissionChange(path="a.md", action="add", content=b"b"),
            ],
        )
    assert duplicate.value.code is ErrorCode.E_INVALID_PARAMS

    with pytest.raises(CogLinkError) as action:
        await kb.submissions.create(
            node_id="node-home",
            base_version="V1.0",
            summary="",
            changes=[SubmissionChange(path="a.md", action="rename", content=b"a")],
        )
    assert action.value.code is ErrorCode.E_INVALID_PARAMS

    with pytest.raises(CogLinkError) as no_content:
        await kb.submissions.create(
            node_id="node-home",
            base_version="V1.0",
            summary="",
            changes=[SubmissionChange(path="a.md", action="add")],
        )
    assert no_content.value.code is ErrorCode.E_INVALID_PARAMS

    with pytest.raises(CogLinkError) as delete_content:
        await kb.submissions.create(
            node_id="node-home",
            base_version="V1.0",
            summary="",
            changes=[
                SubmissionChange(
                    path="知识库/网络/板卡.md", action="delete", content=b"not allowed"
                )
            ],
        )
    assert delete_content.value.code is ErrorCode.E_INVALID_PARAMS

    with pytest.raises(CogLinkError) as dedupe:
        await kb.submissions.create(
            node_id="node-home",
            base_version="V1.0",
            summary="",
            changes=[
                SubmissionChange(path="a.md", action="add", content=b"a", dedupe_key="0" * 32)
            ],
        )
    assert dedupe.value.code is ErrorCode.E_INVALID_PARAMS

    assert _scalar(kb.db, "SELECT COUNT(*) FROM kb_submission") == 0


async def test_review_validation_and_missing_submission(kb: Kb) -> None:
    with pytest.raises(CogLinkError) as status:
        await kb.submissions.review("sub_missing", status="pending", comment=None, reviewed_by="r")
    assert status.value.code is ErrorCode.E_INVALID_PARAMS

    with pytest.raises(CogLinkError) as missing:
        await kb.submissions.review("sub_missing", status="accepted", comment=None, reviewed_by="r")
    assert missing.value.code is ErrorCode.E_NOT_FOUND


async def test_list_filters_and_cursor_validation(kb: Kb) -> None:
    receipt = await _submit(
        kb,
        changes=[SubmissionChange(path="docs/list.md", action="add", content=b"list")],
    )

    page = await kb.submissions.list_submissions(node_id="node-home", status="pending")
    assert [item.submission_id for item in page.submissions] == [receipt.submission.submission_id]
    assert page.next_cursor is None

    with pytest.raises(CogLinkError) as limit:
        await kb.submissions.list_submissions(node_id="node-home", limit=0)
    assert limit.value.code is ErrorCode.E_INVALID_PARAMS

    with pytest.raises(CogLinkError) as bad_status:
        await kb.submissions.list_submissions(node_id="node-home", status="merged")
    assert bad_status.value.code is ErrorCode.E_INVALID_PARAMS

    with pytest.raises(CogLinkError) as bad_cursor:
        await kb.submissions.list_submissions(node_id="node-home", cursor="sub_missing")
    assert bad_cursor.value.code is ErrorCode.E_INVALID_PARAMS


async def test_apply_with_stale_expected_revision(kb: Kb) -> None:
    receipt = await _submit(
        kb,
        changes=[SubmissionChange(path="docs/rev.md", action="add", content=b"rev")],
    )
    await kb.submissions.review(
        receipt.submission.submission_id,
        status="accepted",
        comment=None,
        reviewed_by="r",
    )
    with pytest.raises(CogLinkError) as caught:
        await kb.submissions.apply_to_draft(
            receipt.submission.submission_id,
            expected_revision=99,
            updated_by="admin",
        )
    assert caught.value.code is ErrorCode.E_KB_REVISION_CONFLICT


async def test_multi_file_submission_aggregate_and_scope(kb: Kb) -> None:
    """多文件提交的聚合 dedupe_key 稳定；get 无 scope 时可读，scope 不符时 403。"""
    receipt = await _submit(
        kb,
        changes=[
            SubmissionChange(path="docs/x.md", action="add", content=b"x"),
            SubmissionChange(path="docs/y.md", action="add", content=b"y"),
        ],
    )
    row = _rows(
        kb.db,
        "SELECT dedupe_key FROM kb_submission WHERE submission_id = ?",
        (receipt.submission.submission_id,),
    )[0]
    assert len(str(row["dedupe_key"])) == 32

    with pytest.raises(CogLinkError) as missing:
        await kb.submissions.get("sub_missing")
    assert missing.value.code is ErrorCode.E_NOT_FOUND

    with pytest.raises(CogLinkError) as forbidden:
        await kb.submissions.get(receipt.submission.submission_id, scope_node_id="node-other")
    assert forbidden.value.code is ErrorCode.E_AUTH_FORBIDDEN
