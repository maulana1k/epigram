CREATE TABLE jobs (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL REFERENCES tenants(id),
  key_id TEXT NOT NULL REFERENCES api_keys(id), name TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('queued','running','succeeded','failed','cancelled')),
  attempt INTEGER NOT NULL DEFAULT 0, payload BLOB NOT NULL, payload_sha256 BLOB NOT NULL,
  idempotency_key TEXT, webhook TEXT, checkpoint TEXT, done INTEGER NOT NULL DEFAULT 0, total INTEGER, error TEXT,
  lease_owner TEXT, lease_expires REAL, lease_s REAL, run_after REAL NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, finished_at TEXT,
  UNIQUE (tenant_id, name, idempotency_key));
CREATE INDEX jobs_queue ON jobs (state, run_after, created_at);
CREATE INDEX jobs_tenant ON jobs (tenant_id);
CREATE INDEX jobs_finished ON jobs (finished_at) WHERE finished_at IS NOT NULL;
