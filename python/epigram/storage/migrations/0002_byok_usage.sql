CREATE TABLE tenant_secrets (tenant_id TEXT NOT NULL REFERENCES tenants(id), provider TEXT NOT NULL,
  master_key_id TEXT NOT NULL, nonce BLOB NOT NULL, ciphertext BLOB NOT NULL, fingerprint TEXT NOT NULL,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY (tenant_id, provider));
CREATE TABLE usage_daily_new (key_id TEXT NOT NULL REFERENCES api_keys(id), day TEXT NOT NULL, model TEXT NOT NULL,
  route TEXT NOT NULL, key_source TEXT NOT NULL DEFAULT 'env' CHECK (key_source IN ('env','tenant')),
  requests INTEGER NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL, cost_usd REAL NOT NULL,
  units REAL NOT NULL DEFAULT 0, cache_hits INTEGER NOT NULL DEFAULT 0, saved_usd REAL NOT NULL DEFAULT 0,
  PRIMARY KEY (key_id, day, model, route, key_source));
INSERT INTO usage_daily_new (key_id, day, model, route, key_source, requests, tokens_in, tokens_out, cost_usd)
  SELECT key_id, day, model, route, 'env', requests, tokens_in, tokens_out, cost_usd FROM usage_daily;
DROP TABLE usage_daily;
ALTER TABLE usage_daily_new RENAME TO usage_daily;
