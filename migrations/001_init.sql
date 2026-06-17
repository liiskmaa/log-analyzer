-- 001_init.sql
-- Core schema for the log intelligence system. All timestamps are timestamptz
-- (stored UTC). Designed for safe upserts and idempotent aggregation.

-- Restart-safe tail offsets are owned by Fluent Bit (its `DB` SQLite file per
-- input), so there is no ingestion_state table here.

-- Severity ranking helper, used to escalate (never downgrade) a group's
-- severity during upserts.
CREATE OR REPLACE FUNCTION la_sev_rank(s TEXT) RETURNS INT AS $$
    SELECT CASE s
        WHEN 'critical' THEN 3
        WHEN 'warning'  THEN 2
        WHEN 'info'     THEN 1
        ELSE 0
    END
$$ LANGUAGE sql IMMUTABLE;

-- ---------------------------------------------------------------------------
-- exceptions: one row per deterministically-grouped issue (by fingerprint).
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS exceptions (
    id                  BIGSERIAL PRIMARY KEY,
    fingerprint         TEXT        NOT NULL,
    exception_class     TEXT        NOT NULL,
    normalized_message  TEXT        NOT NULL,
    sample_message      TEXT,
    sample_request_path TEXT,
    sample_frames       JSONB       NOT NULL DEFAULT '[]'::jsonb,
    severity            TEXT        NOT NULL DEFAULT 'warning',
    status              TEXT        NOT NULL DEFAULT 'open',  -- open | resolved | ignored
    sources             TEXT[]      NOT NULL DEFAULT '{}',
    first_seen          TIMESTAMPTZ NOT NULL,
    last_seen           TIMESTAMPTZ NOT NULL,
    total_count         BIGINT      NOT NULL DEFAULT 0,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT exceptions_fingerprint_key UNIQUE (fingerprint),
    CONSTRAINT exceptions_severity_chk CHECK (severity IN ('info','warning','critical')),
    CONSTRAINT exceptions_status_chk   CHECK (status IN ('open','resolved','ignored'))
);

CREATE INDEX IF NOT EXISTS idx_exceptions_last_seen ON exceptions (last_seen DESC);
CREATE INDEX IF NOT EXISTS idx_exceptions_severity  ON exceptions (severity, status);

-- ---------------------------------------------------------------------------
-- exception_events: raw individual occurrences.
-- Records arrive from Fluent Bit (tail + multiline), which delivers at-least-once
-- and does not expose a per-record byte offset. We dedup on
-- UNIQUE(source_name, content_hash, occurred_at): content_hash is the SHA-1 of
-- the assembled raw block, so a Fluent Bit retry of the same record collides and
-- is ignored (ON CONFLICT DO NOTHING). Two byte-identical occurrences within the
-- same sub-second timestamp are the only ambiguous case (may under-count by one).
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS exception_events (
    id                 BIGSERIAL PRIMARY KEY,
    source_name        TEXT        NOT NULL,
    content_hash       TEXT        NOT NULL,
    fingerprint        TEXT        NOT NULL,
    exception_class    TEXT        NOT NULL,
    message            TEXT,
    normalized_message TEXT        NOT NULL,
    request_path       TEXT,
    top_frames         JSONB       NOT NULL DEFAULT '[]'::jsonb,
    severity           TEXT        NOT NULL DEFAULT 'warning',
    occurred_at        TIMESTAMPTZ NOT NULL,
    raw_excerpt        TEXT,
    aggregated         BOOLEAN     NOT NULL DEFAULT FALSE,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT exception_events_dedup_key UNIQUE (source_name, content_hash, occurred_at)
);

CREATE INDEX IF NOT EXISTS idx_events_fingerprint ON exception_events (fingerprint);
CREATE INDEX IF NOT EXISTS idx_events_occurred_at ON exception_events (occurred_at);
-- Partial index keeps the aggregation scan tiny: only unprocessed rows.
CREATE INDEX IF NOT EXISTS idx_events_unaggregated
    ON exception_events (id) WHERE aggregated = FALSE;

-- ---------------------------------------------------------------------------
-- hourly_exception_stats: aggregated counts per (exception, hour bucket).
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS hourly_exception_stats (
    exception_id BIGINT      NOT NULL REFERENCES exceptions (id) ON DELETE CASCADE,
    bucket_hour  TIMESTAMPTZ NOT NULL,         -- date_trunc('hour', occurred_at)
    count        BIGINT      NOT NULL DEFAULT 0,
    prev_count   BIGINT      NOT NULL DEFAULT 0,
    growth_pct   NUMERIC,                       -- NULL when no prior data
    sources      TEXT[]      NOT NULL DEFAULT '{}',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (exception_id, bucket_hour)
);

CREATE INDEX IF NOT EXISTS idx_hourly_bucket ON hourly_exception_stats (bucket_hour DESC);

-- ---------------------------------------------------------------------------
-- alerts: dedup ledger so we never spam the same alert twice.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS alerts (
    id          BIGSERIAL PRIMARY KEY,
    fingerprint TEXT        NOT NULL,
    alert_type  TEXT        NOT NULL,           -- new_critical | spike
    bucket_hour TIMESTAMPTZ NOT NULL,
    payload     JSONB       NOT NULL DEFAULT '{}'::jsonb,
    sent_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT alerts_dedup_key UNIQUE (fingerprint, alert_type, bucket_hour)
);

-- ---------------------------------------------------------------------------
-- llm_reports: stored LLM (or fallback) summaries for audit/history.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS llm_reports (
    id           BIGSERIAL PRIMARY KEY,
    generated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    window_start TIMESTAMPTZ NOT NULL,
    window_end   TIMESTAMPTZ NOT NULL,
    model        TEXT,
    source       TEXT        NOT NULL DEFAULT 'ollama',  -- ollama | fallback
    summary      TEXT,
    payload      JSONB       NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_llm_reports_generated ON llm_reports (generated_at DESC);
