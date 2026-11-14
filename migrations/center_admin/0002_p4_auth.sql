-- admin.db · schema v2（P4-01 认证与会话）
-- 只新增，不改旧迁移：0001 的列与约束保持原样。

-- 注 5 / 安全规则 S4：token 只存加盐哈希 + prefix（前 8 字符）。
-- expires_at 由 admin_token_ttl_days 在签发时算出；旧记录为 NULL 表示「未设置过期」。
ALTER TABLE admin_token ADD COLUMN prefix TEXT;
ALTER TABLE admin_token ADD COLUMN expires_at TEXT;
CREATE INDEX IF NOT EXISTS idx_admin_token_prefix ON admin_token(prefix);

-- 注 6 / 安全规则 S3：按用户名统计登录失败并锁定。
-- 行在窗口过期或被 CLI 解锁时删除，不保留历史（历史在 admin_audit）。
CREATE TABLE IF NOT EXISTS admin_login_lock (
  username TEXT PRIMARY KEY COLLATE NOCASE,
  failure_count INTEGER NOT NULL DEFAULT 0,
  window_started_at TEXT NOT NULL,
  locked_until TEXT,
  last_failed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_admin_login_lock_locked_until
  ON admin_login_lock(locked_until);
