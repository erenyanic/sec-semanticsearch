-- Personal accounts, their passwords, one-time links and sessions (D1, D2, D11, D12).
--
-- A user row does not assume a password: the password is a row of its own,
-- so another way to sign in can be added beside it (D11).
--
-- Links and sessions are stored only as the SHA-256 of a random 256-bit
-- token. The token itself leaves the server once and is never stored.
--
-- Usernames are stored in lower case, so two accounts cannot differ only in
-- capitals.
--
-- `sessions` is a normal, logged table; backups leave it out (D2, D62).

CREATE TABLE users (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    username text NOT NULL UNIQUE
        CHECK (username ~ '^[a-z0-9][a-z0-9._@-]*$' AND length(username) BETWEEN 2 AND 64),
    role text NOT NULL CHECK (role IN ('admin', 'user')),
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE password_credentials (
    user_id bigint PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
    password_hash text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- One row per link sent to set a password: an enrolment or a reset.
CREATE TABLE enrolment_links (
    token_hash bytea PRIMARY KEY CHECK (length(token_hash) = 32),
    user_id bigint NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    used_at timestamptz
);

CREATE INDEX idx_enrolment_links_user_id ON enrolment_links (user_id);

CREATE TABLE sessions (
    token_hash bytea PRIMARY KEY CHECK (length(token_hash) = 32),
    user_id bigint NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX idx_sessions_user_id ON sessions (user_id);

GRANT SELECT, INSERT, UPDATE, DELETE ON users TO {app};
GRANT SELECT, INSERT, UPDATE ON password_credentials TO {app};
GRANT SELECT, INSERT, UPDATE, DELETE ON enrolment_links TO {app};
GRANT SELECT, INSERT, DELETE ON sessions TO {app};
