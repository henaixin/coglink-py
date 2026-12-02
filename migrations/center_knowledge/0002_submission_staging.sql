-- center_knowledge · schema v2（R22 审核 → 待发布 → 发布）
-- 审核通过后可以先进入草稿（待发布），等管理员手动发布；
-- 发布事务再把已暂存的提交标记到具体版本。

ALTER TABLE kb_submission ADD COLUMN staged_at TEXT;
ALTER TABLE kb_submission ADD COLUMN staged_revision INTEGER;
ALTER TABLE kb_submission ADD COLUMN published_version TEXT;

CREATE INDEX idx_submission_staging
  ON kb_submission(staged_at, published_version);
