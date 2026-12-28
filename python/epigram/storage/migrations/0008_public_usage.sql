-- Spend of `unsafe_public` routes, so their shared budget survives a restart. Keyed by the synthetic identity
-- `public:<METHOD> <path>`, which is not an API key: there is no foreign key to api_keys and no key hash, so no bearer
-- token can ever match it. Same columns as usage_daily; `epigram costs` reads usage_daily only.
CREATE TABLE public_usage_daily (key_id TEXT NOT NULL CHECK (key_id LIKE 'public:%'), day TEXT NOT NULL,
  model TEXT NOT NULL, route TEXT NOT NULL,
  key_source TEXT NOT NULL DEFAULT 'env' CHECK (key_source IN ('env','tenant')),
  requests INTEGER NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL, cost_usd REAL NOT NULL,
  units REAL NOT NULL DEFAULT 0, cache_hits INTEGER NOT NULL DEFAULT 0, saved_usd REAL NOT NULL DEFAULT 0,
  PRIMARY KEY (key_id, day, model, route, key_source));
