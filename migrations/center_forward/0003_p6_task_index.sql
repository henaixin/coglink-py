-- center_forward · schema v3（R6-05 / PERF-006）
-- 只新增索引，不改 0001 的表与列；可重复执行（IF NOT EXISTS）。

-- 管理员任务列表固定排序 `created_at DESC, task_id DESC`（keyset 分页）。
-- 复合索引与排序键同向，避免 `SCAN task` + `USE TEMP B-TREE FOR ORDER BY`。
CREATE INDEX IF NOT EXISTS idx_task_created_at ON task(created_at DESC, task_id DESC);
