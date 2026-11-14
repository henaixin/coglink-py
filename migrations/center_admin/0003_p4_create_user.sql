-- admin.db · schema v3（R4 create-user CLI）：允许 CLI 写入审计。
-- SQLite 无法直接修改 CHECK，需重建表并保留数据。

PRAGMA foreign_keys = OFF;

CREATE TABLE admin_audit_new (
  audit_id TEXT PRIMARY KEY,
  actor_type TEXT NOT NULL CHECK (actor_type IN ('user','token','system','cli')),
  actor_id TEXT NOT NULL,
  action TEXT NOT NULL,
  resource_type TEXT NOT NULL,
  resource_id TEXT,
  request_id TEXT NOT NULL,
  ip TEXT,
  result TEXT NOT NULL CHECK (result IN ('ok','error')),
  error_code TEXT,
  detail_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);

INSERT INTO admin_audit_new (
  audit_id, actor_type, actor_id, action, resource_type, resource_id,
  request_id, ip, result, error_code, detail_json, created_at
)
SELECT
  audit_id, actor_type, actor_id, action, resource_type, resource_id,
  request_id, ip, result, error_code, detail_json, created_at
FROM admin_audit;

DROP TABLE admin_audit;
ALTER TABLE admin_audit_new RENAME TO admin_audit;

CREATE INDEX idx_admin_audit_time ON admin_audit(created_at DESC);
CREATE INDEX idx_admin_audit_request ON admin_audit(request_id);

PRAGMA foreign_keys = ON;
