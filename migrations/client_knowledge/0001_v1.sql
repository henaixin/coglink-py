-- client_knowledge · schema v1（`11` §3.4 本地知识库库，`local_task` 已由 R2 落在 tasks.db）
-- schema_meta 由迁移器统一创建并写入 schema_version，不在此重复声明。
--
-- `kb_fts` 用 unicode61；连续汉字在写库前由应用层展开成空格分隔的原文/单字/双字/三字
-- （`coglink.kb.tokenizer`），因此双字词 `板卡`/`网络` 不依赖 trigram 的最短长度。
-- 索引只从本地正文重建，本迁移不引入任何远端依赖。
CREATE TABLE kb_meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE kb_mirror (
  path TEXT PRIMARY KEY,
  md5 TEXT NOT NULL,
  size INTEGER NOT NULL
);

CREATE TABLE kb_doc (
  doc_id TEXT PRIMARY KEY,
  origin TEXT NOT NULL CHECK (origin IN ('local','center')),
  path TEXT NOT NULL,
  title TEXT,
  tags_json TEXT NOT NULL DEFAULT '[]',
  md5 TEXT NOT NULL,
  size INTEGER NOT NULL,
  mtime TEXT NOT NULL,
  UNIQUE(origin, path)
);

CREATE VIRTUAL TABLE kb_fts USING fts5(
  doc_id UNINDEXED,
  path,
  title,
  body_tokens,
  tokenize = 'unicode61'
);

CREATE TABLE kb_sync_state (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  mirror_version TEXT,
  manifest_md5 TEXT,
  negative_checked_at TEXT,
  pending_report INTEGER NOT NULL DEFAULT 0
);
