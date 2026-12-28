-- Agent runs (decisions A35 and A38). A run is saved after every step, so a run that stops can go on. A call is claimed
-- (`ready` to `started`) before its tool runs, so no call runs twice.
CREATE TABLE runs (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL REFERENCES tenants(id),
  key_id TEXT NOT NULL REFERENCES api_keys(id), route TEXT NOT NULL, model TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('running','waiting_approval','needs_review','completed','stopped','failed','expired')),
  reason TEXT, history TEXT NOT NULL, options TEXT NOT NULL, tools TEXT NOT NULL,
  steps INTEGER NOT NULL DEFAULT 0, max_steps INTEGER NOT NULL, cost_usd REAL NOT NULL DEFAULT 0, max_cost_usd REAL,
  answer TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, expires_at REAL, finished_at TEXT);
CREATE INDEX runs_tenant ON runs (tenant_id, created_at);
CREATE INDEX runs_open ON runs (state, expires_at) WHERE finished_at IS NULL;
CREATE INDEX runs_finished ON runs (finished_at) WHERE finished_at IS NOT NULL;
CREATE TABLE run_calls (id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  step INTEGER NOT NULL, position INTEGER NOT NULL, model_id TEXT NOT NULL, tool TEXT NOT NULL,
  writes INTEGER NOT NULL CHECK (writes IN (0, 1)), arguments TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('waiting','ready','started','done','failed','rejected','expired','unknown')),
  result TEXT, decided_by TEXT, decided_at TEXT, started_at TEXT, finished_at TEXT,
  UNIQUE (run_id, step, position));
