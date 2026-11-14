# 知识库同步流程（管理端）

1. 审核队列：`GET /api/v1/admin/kb/submissions?status=pending`
2. 给出结论：`POST /api/v1/admin/kb/submissions/{id}/review`
3. 草稿变更：`PATCH /api/v1/admin/kb/drafts/{node_id}`，必须带 `expected_revision`
4. 发布：`POST /api/v1/admin/kb/releases`，版本由 center 分配
5. 分发观测：`GET /api/v1/admin/kb/nodes`

所有写操作先读当前 revision，再提交；冲突返回 409 时重新读取，不覆盖。
