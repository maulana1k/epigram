-- 1 for the admin key that `epigram dev` makes for itself. Only the dev profile accepts it, so a data directory copied
-- from a developer's machine does not bring a working admin key to a server.
ALTER TABLE api_keys ADD COLUMN dev INTEGER NOT NULL DEFAULT 0 CHECK (dev IN (0, 1));
