CREATE TABLE cache_entries (scope TEXT NOT NULL, key BLOB NOT NULL, value BLOB NOT NULL, size INTEGER NOT NULL,
  created_at REAL NOT NULL, expires_at REAL NOT NULL, last_used_at REAL NOT NULL, PRIMARY KEY (scope, key));
CREATE INDEX cache_entries_last_used ON cache_entries (last_used_at);
CREATE INDEX cache_entries_expires ON cache_entries (expires_at);
