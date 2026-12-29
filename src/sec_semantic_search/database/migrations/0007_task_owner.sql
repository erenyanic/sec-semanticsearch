-- Who started an ingest task (D3).
--
-- Users see only their own tasks, also after the task manager has moved a
-- finished one here. Without a user (the account was deleted, or the row is
-- older than this column) only an admin sees it.
--
-- No new grant: the application's rights on `task_history` cover the column.

ALTER TABLE task_history
    ADD COLUMN user_id bigint REFERENCES users (id) ON DELETE SET NULL;

-- Deleting an account looks its tasks up.
CREATE INDEX idx_task_history_user_id ON task_history (user_id);
