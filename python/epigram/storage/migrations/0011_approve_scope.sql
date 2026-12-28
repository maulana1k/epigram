-- The key scope `approve` (decision A38). SQLite cannot change a CHECK, so the table is made again; foreign keys are off
-- while migrations run, and checked after them.
CREATE TABLE api_keys_new (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL REFERENCES tenants(id),
  key_hash BLOB NOT NULL UNIQUE, prefix TEXT NOT NULL,
  scope TEXT NOT NULL CHECK (scope IN ('api','admin','approve')), limits_profile TEXT NOT NULL,
  created_at TEXT NOT NULL, revoked_at TEXT, dev INTEGER NOT NULL DEFAULT 0 CHECK (dev IN (0, 1)));
INSERT INTO api_keys_new (id, tenant_id, key_hash, prefix, scope, limits_profile, created_at, revoked_at, dev)
  SELECT id, tenant_id, key_hash, prefix, scope, limits_profile, created_at, revoked_at, dev FROM api_keys;
DROP TABLE api_keys;
ALTER TABLE api_keys_new RENAME TO api_keys;
