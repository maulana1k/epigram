-- Prompt registry: one row per recorded prompt version and the SHA-256 of its file.
CREATE TABLE prompt_versions (name TEXT NOT NULL, version TEXT NOT NULL, sha256 TEXT NOT NULL,
  recorded_at TEXT NOT NULL, PRIMARY KEY (name, version));
