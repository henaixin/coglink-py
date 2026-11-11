-- forward.db · schema v1（`11` §3.2 原文）
-- schema_meta 由迁移器统一创建并写入 schema_version，不在此重复声明。

-- 二者是「身份」。控制端用 client_token 的哈希；被控端用首启 enroll 下发的
-- device_secret 的哈希（明文只在 201 响应里出现一次，不落库、不写日志）。
-- 内置 edge_token 不在这张表里，见 edge_enroll_token。
-- device_code / entity_id 的 UNIQUE 就是设备码查重本身：INSERT 冲突即撞码，
-- 换一个候选码重插；不允许「先 SELECT 再 INSERT」——并发下会两台机器共用一个码。
CREATE TABLE principal (
  principal_id TEXT PRIMARY KEY,
  role TEXT NOT NULL CHECK (role IN ('client','edge')),
  entity_id TEXT NOT NULL,
  device_code TEXT,                        -- 仅 role=edge；client 为 NULL（SQLite 允许多个 NULL）
  install_id TEXT,                         -- 仅 role=edge；换码后旧记录置 NULL，见下方唯一索引
  superseded_by TEXT,                      -- 旧记录被哪台新 device_id 取代
  name TEXT,
  secret_hash TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
  capabilities_json TEXT NOT NULL DEFAULT '[]',
  client_version TEXT,
  created_at TEXT NOT NULL,
  last_seen_at TEXT,                       -- 每次 WS 注册与心跳刷新；配额淘汰与排序都靠它

  -- 身份作废：非空表示「已要求重新申领」。register 判定顺序是它 > enabled > secret，
  -- 命中即返回 E_DEVICE_RESET，不做密码比对（S22）。reset 后设备重新 enroll 成功时，
  -- 本记录转 enabled=0 + superseded_by=新 device_id + install_id=NULL。
  reenroll_required_at TEXT,
  -- 清理：非空表示已从活跃集移除，默认列表隐藏、计数不计入配额。
  -- 语义是「禁用」而非「删行」——审计要留（与 DELETE /edge/devices/{id} 同一口径）。
  purged_at TEXT,
  purge_reason TEXT CHECK (purge_reason IN ('manual','quota')),
  evicted_by_device_id TEXT,               -- 配额淘汰时记「被哪台新设备挤掉的」

  UNIQUE(role, entity_id)
);
CREATE UNIQUE INDEX uq_principal_device_code ON principal(device_code) WHERE device_code IS NOT NULL;
-- install_id 也必须是唯一的：换码时旧记录置 NULL、新记录接管，才能保证「一个 install_id
-- 只指向一条现行记录」。若允许重复，幂等查询会同时命中两条，写回哪条都不对。
CREATE UNIQUE INDEX uq_principal_install ON principal(install_id) WHERE install_id IS NOT NULL;
-- 配额淘汰与设备列表排序都走 (role, enabled, last_seen_at)，避免全表扫。
-- 从未连过的记录 last_seen_at 为 NULL，排序时用 IFNULL(last_seen_at, created_at) 当基准。
CREATE INDEX idx_principal_edge_seen ON principal(role, enabled, last_seen_at);
CREATE INDEX idx_principal_edge_purged ON principal(purged_at) WHERE purged_at IS NOT NULL;

-- 内置注册令牌，按批次管理。程序包内嵌的是它的明文；
-- 库里只存哈希。整批泄露时按 enroll_id 一键吊销。
CREATE TABLE edge_enroll_token (
  enroll_id TEXT PRIMARY KEY,
  token_hash TEXT NOT NULL UNIQUE,
  batch_label TEXT,
  enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
  max_uses INTEGER,
  used_count INTEGER NOT NULL DEFAULT 0,
  expires_at TEXT,
  created_at TEXT NOT NULL
);

-- 每次 enroll 都留痕：哪个批次、登记了哪台设备、从哪来、结果如何。
CREATE TABLE edge_enroll_event (
  event_id TEXT PRIMARY KEY,
  enroll_id TEXT NOT NULL REFERENCES edge_enroll_token(enroll_id),
  device_id TEXT NOT NULL,
  install_id TEXT NOT NULL,
  result TEXT NOT NULL CHECK (result IN (
    'registered','already_registered','conflict','rejected'
  )),
  client_ip TEXT,
  client_version TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX idx_enroll_event_device ON edge_enroll_event(device_id);
CREATE INDEX idx_enroll_event_time ON edge_enroll_event(created_at DESC);

CREATE TABLE task (
  task_id TEXT PRIMARY KEY,
  request_id TEXT NOT NULL,
  client_id TEXT NOT NULL,
  device_id TEXT NOT NULL,
  conn_id TEXT NOT NULL,
  action TEXT NOT NULL,
  params_redacted_json TEXT NOT NULL,
  params_md5 TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN (
    'pending','dispatched','running','succeeded','failed',
    'timeout_not_started','timeout_unknown','cancelled'
  )),
  outcome TEXT CHECK (outcome IN (
    'succeeded','failed','not_executed','unknown','busy','cancelled'
  )),
  error_code TEXT,
  error_json TEXT,
  exit_code INTEGER,
  duration_ms INTEGER,
  cancel_requested_at TEXT,
  created_at TEXT NOT NULL,
  dispatched_at TEXT,
  started_at TEXT,
  last_progress_at TEXT,
  expires_at TEXT NOT NULL,
  finished_at TEXT
);
CREATE INDEX idx_task_status_expires ON task(status, expires_at);
CREATE INDEX idx_task_device_time ON task(device_id, created_at DESC);
CREATE INDEX idx_task_request ON task(request_id);

CREATE TABLE task_event (
  event_id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL REFERENCES task(task_id) ON DELETE CASCADE,
  event_type TEXT NOT NULL,
  phase TEXT,
  data_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);
CREATE INDEX idx_task_event_task ON task_event(task_id, created_at);

CREATE TABLE task_output (
  task_id TEXT PRIMARY KEY REFERENCES task(task_id) ON DELETE CASCADE,
  head BLOB,
  tail BLOB,
  md5 TEXT,
  size INTEGER NOT NULL DEFAULT 0,
  file_path TEXT,
  created_at TEXT NOT NULL
);
