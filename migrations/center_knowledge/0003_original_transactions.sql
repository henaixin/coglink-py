-- The marker commits with the upload. Recovery discards a journal only after checking it.
CREATE TABLE kb_original_transaction (
  transaction_id TEXT PRIMARY KEY
);
