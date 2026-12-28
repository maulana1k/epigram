-- Feedback: one row per request id and tenant; a repeat post replaces it.
-- `correction` and `label` are stored per `[storage] log_prompts` (redacted by default). No foreign key to the event
-- log: the request is never looked up when feedback is posted, and the export joins only the same tenant's records.
CREATE TABLE feedback (tenant_id TEXT NOT NULL REFERENCES tenants(id), request_id TEXT NOT NULL,
  key_id TEXT NOT NULL REFERENCES api_keys(id), score INTEGER NOT NULL CHECK (score IN (-1, 0, 1)),
  label TEXT, correction TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  PRIMARY KEY (tenant_id, request_id));
CREATE INDEX feedback_updated ON feedback (updated_at);
