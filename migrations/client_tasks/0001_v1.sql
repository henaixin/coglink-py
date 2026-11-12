-- local-client 的 state/tasks.db · schema v1
-- 只落 `11` §3.4 的 `local_task` 一张表（`specs/R2-P2.md` §5 第 6 条裁定）。
-- §3.4 的其余表（kb_meta / kb_mirror / kb_doc / kb_fts / kb_sync_state）仍归 R3，
-- 它们属于 index.db 那一面，不在 tasks.db。
--
-- 这张表的存在理由只有一个：**发送前持久化**（TASK-004）。
-- 结果可能在 WS 回包与本地登记之间抢到前面，所以「任务已存在」这条事实必须在
-- `task` 帧发出去之前落盘，等待者才能靠它把早到的结果交付回去。
--
-- 不存明文参数：只存脱敏 JSON 与参数 MD5（与 center 的 task 表同口径）。
-- SSH 密码 / 私钥 / 设备密码只存在于当次调用内存，任何情况下都不落盘。
CREATE TABLE local_task (
  task_id TEXT PRIMARY KEY,
  request_id TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN (
    'pending','dispatched','running','succeeded','failed',
    'timeout_not_started','timeout_unknown','cancelled'
  )),
  action TEXT NOT NULL,
  params_redacted_json TEXT NOT NULL,
  params_md5 TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
-- 「崩溃后重开，哪些任务还不知道结果」是启动时的第一条查询。
CREATE INDEX idx_local_task_status ON local_task(status, updated_at DESC);
