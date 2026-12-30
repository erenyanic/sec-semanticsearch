-- One placeholder stands in for every deleted account (D65).
--
-- Deleting an account removes its row, and with it the username, the
-- password and the EDGAR identity. What refers to the account passes to the
-- placeholder, user 0, by itself: a column that names an account has 0 as
-- its default and ON DELETE SET DEFAULT. So no table can be forgotten in the
-- code, and one that lacks the rule stops the delete.
--
-- It is no account. The space in its name keeps it from ever being anyone's
-- username, identities start at 1, and the constraint keeps it disabled and
-- without rights.
--
-- No new grant: the rights on the three tables stay as they are.

ALTER TABLE users
    DROP CONSTRAINT users_username_check,
    ADD CONSTRAINT users_username_check CHECK (
        id = 0 OR (username ~ '^[a-z0-9][a-z0-9._@-]*$' AND length(username) BETWEEN 2 AND 64)
    ),
    ADD CONSTRAINT users_deleted_user CHECK (
        id <> 0
        OR (username = 'deleted user' AND role = 'user' AND status = 'disabled'
            AND edgar_name IS NULL)
    );

INSERT INTO users (id, username, role, status) OVERRIDING SYSTEM VALUE
VALUES (0, 'deleted user', 'user', 'disabled');

-- Until now a deleted account left NULL. So did a task from before 0007,
-- whose user nobody knows any more.
UPDATE task_history SET user_id = 0 WHERE user_id IS NULL;
UPDATE api_tokens SET created_by = 0 WHERE created_by IS NULL;

ALTER TABLE task_history
    ALTER COLUMN user_id SET DEFAULT 0,
    ALTER COLUMN user_id SET NOT NULL,
    DROP CONSTRAINT task_history_user_id_fkey,
    ADD CONSTRAINT task_history_user_id_fkey
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE SET DEFAULT;

ALTER TABLE api_tokens
    ALTER COLUMN created_by SET DEFAULT 0,
    ALTER COLUMN created_by SET NOT NULL,
    DROP CONSTRAINT api_tokens_created_by_fkey,
    ADD CONSTRAINT api_tokens_created_by_fkey
        FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET DEFAULT;
