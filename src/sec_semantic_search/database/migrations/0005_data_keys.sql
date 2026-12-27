-- The data keys that encrypt single columns (D61, D6).
--
-- Each is locked by the column master key, which is never in the database:
-- it is a secret file, or it stays in the cloud's key service (D121).
-- `locked_by` names which, as in COLUMN_KEY_SOURCE.
--
-- An encrypted value carries the version of its data key. A rotation adds a
-- version; the older ones stay, because without them what they encrypted
-- could never be read again. So the application may not delete one, and may
-- change only how it is locked, for a new master key.

CREATE TABLE data_keys (
    version integer PRIMARY KEY CHECK (version >= 1),
    locked_by text NOT NULL,
    locked_key bytea NOT NULL CHECK (length(locked_key) <= 8192),
    created_at timestamptz NOT NULL DEFAULT now()
);

GRANT SELECT, INSERT, UPDATE (locked_by, locked_key) ON data_keys TO {app};
