-- Counters of the rate limits and of failed sign-ins (D4, D25).
--
-- UNLOGGED: a count is not worth a disk flush. After a database crash the
-- counters start from zero, which is accepted (D78); backups leave them out
-- (D62).
--
-- `subject` is an account's id, or the SHA-256 of a username or an address:
-- people type passwords into the username field, and a client chooses the
-- address it claims to have, at any length.

CREATE UNLOGGED TABLE rate_counters (
    bucket text NOT NULL,
    subject text NOT NULL CHECK (length(subject) <= 64),
    window_start timestamptz NOT NULL,
    count integer NOT NULL CHECK (count >= 0),
    PRIMARY KEY (bucket, subject, window_start)
);

GRANT SELECT, INSERT, UPDATE, DELETE ON rate_counters TO {app};
