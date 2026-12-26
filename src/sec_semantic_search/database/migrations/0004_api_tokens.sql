-- Tokens for programs that call the API (D45).
--
-- As with sessions, only the SHA-256 of the random token is stored. A row
-- stays after its token is revoked, so the list shows what existed.
--
-- A token belongs to the installation, not to the admin who made it: it goes
-- on working when that account is deleted.
--
-- Which permissions exist is the application's business (identity/tokens.py):
-- one it does not know opens nothing.

CREATE TABLE api_tokens (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 64),
    permission text NOT NULL,
    token_hash bytea NOT NULL UNIQUE CHECK (length(token_hash) = 32),
    created_by bigint REFERENCES users (id) ON DELETE SET NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    last_used_at timestamptz,
    expires_at timestamptz,
    revoked_at timestamptz
);

-- Two tokens in use never share a name; a revoked one's can be used again.
CREATE UNIQUE INDEX idx_api_tokens_name ON api_tokens (name) WHERE revoked_at IS NULL;

-- The application can never change what an existing token opens.
GRANT SELECT, INSERT, UPDATE (last_used_at, revoked_at) ON api_tokens TO {app};
