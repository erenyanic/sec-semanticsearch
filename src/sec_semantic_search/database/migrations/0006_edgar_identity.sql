-- The EDGAR identity on the user's profile (D68).
--
-- SEC wants a name and an email address with every request. Both are
-- encrypted by the application with a data key (0005, D61) and bound to
-- their column and row, so a copy of the database does not show them.
--
-- Whoever has none cannot ingest. An admin sees only whether one is set.
-- No new grant: the application's rights on `users` cover the columns.

ALTER TABLE users
    ADD COLUMN edgar_name bytea,
    ADD COLUMN edgar_email bytea,
    ADD CONSTRAINT users_edgar_identity_complete
        CHECK ((edgar_name IS NULL) = (edgar_email IS NULL));
