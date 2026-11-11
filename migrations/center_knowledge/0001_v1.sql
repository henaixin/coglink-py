-- knowledge.db · schema v1（`11` §3.3 原文）
-- schema_meta 由迁移器统一创建并写入 schema_version，不在此重复声明。

CREATE TABLE kb_blob (
  md5 TEXT PRIMARY KEY,
  content BLOB NOT NULL,
  size INTEGER NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE kb_release (
  release_id TEXT PRIMARY KEY,
  major INTEGER NOT NULL,
  minor INTEGER NOT NULL,
  version TEXT NOT NULL UNIQUE,
  base_version TEXT,
  summary TEXT NOT NULL,
  manifest_md5 TEXT NOT NULL,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(major, minor)
);

CREATE TABLE kb_release_file (
  release_id TEXT NOT NULL REFERENCES kb_release(release_id) ON DELETE CASCADE,
  path TEXT NOT NULL,
  blob_md5 TEXT NOT NULL REFERENCES kb_blob(md5),
  size INTEGER NOT NULL,
  PRIMARY KEY(release_id, path)
);
CREATE INDEX idx_release_file_path ON kb_release_file(path);

CREATE TABLE kb_draft (
  draft_id INTEGER PRIMARY KEY CHECK (draft_id = 1),
  base_version TEXT,
  revision INTEGER NOT NULL DEFAULT 1,
  updated_by TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE kb_draft_file (
  path TEXT PRIMARY KEY,
  action TEXT NOT NULL CHECK (action IN ('add','modify','delete')),
  blob_md5 TEXT REFERENCES kb_blob(md5),
  size INTEGER,
  updated_at TEXT NOT NULL,
  CHECK (
    (action = 'delete' AND blob_md5 IS NULL AND size IS NULL)
    OR
    (action IN ('add','modify') AND blob_md5 IS NOT NULL AND size IS NOT NULL)
  )
);

CREATE TABLE kb_submission (
  submission_id TEXT PRIMARY KEY,
  node_id TEXT NOT NULL,
  base_version TEXT,
  status TEXT NOT NULL CHECK (status IN ('pending','accepted','rejected')),
  summary TEXT NOT NULL,
  dedupe_key TEXT NOT NULL,
  created_at TEXT NOT NULL,
  reviewed_at TEXT,
  reviewed_by TEXT,
  review_comment TEXT
);
CREATE INDEX idx_submission_status_time ON kb_submission(status, created_at DESC);

CREATE TABLE kb_submission_file (
  submission_id TEXT NOT NULL REFERENCES kb_submission(submission_id) ON DELETE CASCADE,
  path TEXT NOT NULL,
  action TEXT NOT NULL CHECK (action IN ('add','modify','delete')),
  blob_md5 TEXT REFERENCES kb_blob(md5),
  size INTEGER,
  PRIMARY KEY(submission_id, path),
  CHECK (
    (action = 'delete' AND blob_md5 IS NULL AND size IS NULL)
    OR
    (action IN ('add','modify') AND blob_md5 IS NOT NULL AND size IS NOT NULL)
  )
);

-- 知识库节点身份。**不存 token 哈希**：控制端只有一个 client_token，
-- 其哈希只存在于 forward.db 的 principal 表（全库唯一一份）；
-- 此处 node_id 与 principal(role='client').entity_id 是同一个值，
-- 属逻辑外键（跨库无法建物理外键），由唯一创建入口保证一致。
CREATE TABLE kb_node (
  node_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
  created_at TEXT NOT NULL
);

CREATE TABLE kb_node_applied (
  node_id TEXT PRIMARY KEY REFERENCES kb_node(node_id) ON DELETE CASCADE,
  applied_version TEXT,
  last_check_at TEXT,
  last_sync_at TEXT,
  last_status TEXT CHECK (last_status IN ('ok','failed','pending')),
  last_error_code TEXT,
  bytes_downloaded INTEGER,
  duration_ms INTEGER,
  updated_at TEXT NOT NULL
);

CREATE TABLE kb_sync_event (
  event_id TEXT PRIMARY KEY,
  node_id TEXT NOT NULL,
  request_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('check','download','apply','report','submit')),
  from_version TEXT,
  to_version TEXT,
  mode TEXT CHECK (mode IN ('delta','full')),
  status TEXT NOT NULL CHECK (status IN ('ok','failed')),
  error_code TEXT,
  bytes INTEGER,
  duration_ms INTEGER,
  created_at TEXT NOT NULL
);
CREATE INDEX idx_sync_event_node_time ON kb_sync_event(node_id, created_at DESC);
