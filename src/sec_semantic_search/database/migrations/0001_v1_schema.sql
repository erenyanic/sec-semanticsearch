-- The v1 schema: the three tables the SQLite registry held, in PostgreSQL (D126, D53).
--
-- Same columns and constraints as before, with PostgreSQL types: dates are
-- `date`, time stamps `timestamptz` (D63's retention needs them, S-4.10), and
-- the task lists `jsonb`. Later migrations change them (D58 drops
-- `UNIQUE (ticker, form_type, filing_date)` at step 4).
--
-- No foreign key from `segments` to `filings`: every delete removes a
-- filing's segments explicitly, in the same transaction (AD#10).
--
-- Grants: the app role gets exactly what `MetadataRegistry` does with each
-- table. `UPDATE` only where it writes `ON CONFLICT ... DO UPDATE`. The
-- maintenance role gets nothing yet: no maintenance job exists before
-- step 3. Inserting into an identity column needs no right on its sequence.

CREATE TABLE filings (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ticker text NOT NULL,
    form_type text NOT NULL,
    filing_date date NOT NULL,
    accession_number text NOT NULL UNIQUE,
    chunk_count integer NOT NULL,
    ingested_at timestamptz NOT NULL,
    UNIQUE (ticker, form_type, filing_date)
);

CREATE INDEX idx_filings_ingested_at ON filings (ingested_at);

-- The parent segment of each chunk, shown around a search hit (AD#10).
CREATE TABLE segments (
    accession_number text NOT NULL,
    segment_index integer NOT NULL,
    path text NOT NULL,
    content_type text NOT NULL,
    content text NOT NULL,
    PRIMARY KEY (accession_number, segment_index)
);

-- Finished ingest tasks, kept after the in-memory task manager forgets them (AD#17).
CREATE TABLE task_history (
    task_id text PRIMARY KEY,
    status text NOT NULL,
    tickers jsonb,
    form_types jsonb NOT NULL,
    results jsonb NOT NULL,
    error text,
    started_at timestamptz,
    completed_at timestamptz,
    filings_done integer NOT NULL DEFAULT 0,
    filings_skipped integer NOT NULL DEFAULT 0,
    filings_failed integer NOT NULL DEFAULT 0
);

GRANT SELECT, INSERT, DELETE ON filings TO {app};
GRANT SELECT, INSERT, UPDATE, DELETE ON segments TO {app};
GRANT SELECT, INSERT, UPDATE, DELETE ON task_history TO {app};
