CREATE TABLE schema_version (version INTEGER NOT NULL);
CREATE TABLE tenants (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL);
CREATE TABLE api_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL REFERENCES tenants(id), key_hash BLOB NOT NULL UNIQUE,
  prefix TEXT NOT NULL, scope TEXT NOT NULL CHECK (scope IN ('api','admin')), limits_profile TEXT NOT NULL,
  created_at TEXT NOT NULL, revoked_at TEXT);
CREATE TABLE usage_daily (key_id TEXT NOT NULL REFERENCES api_keys(id), day TEXT NOT NULL, model TEXT NOT NULL, route TEXT NOT NULL,
  requests INTEGER NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL, cost_usd REAL NOT NULL,
  PRIMARY KEY (key_id, day, model, route));
