-- center_forward · schema v4（R21 一次性客户端登记）
-- 管理员签发短期登记码；客户端兑换一次后获得独立 client 身份。

CREATE TABLE client_enroll_token (
  enroll_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  token_hash TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  used_at TEXT NULL,
  used_node_id TEXT NULL
);

CREATE INDEX idx_client_enroll_token_hash ON client_enroll_token(token_hash);
CREATE INDEX idx_client_enroll_token_expires ON client_enroll_token(expires_at);
