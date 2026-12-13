CREATE TABLE IF NOT EXISTS app_logs (
    id BIGSERIAL PRIMARY KEY,
    ts TIMESTAMPTZ NOT NULL DEFAULT now(),
    level VARCHAR(10) NOT NULL,
    logger VARCHAR(100) NOT NULL,
    message TEXT NOT NULL,
    username VARCHAR(100),
    path TEXT,
    exc TEXT
);
CREATE INDEX IF NOT EXISTS app_logs_ts ON app_logs (ts DESC);
CREATE INDEX IF NOT EXISTS app_logs_message_trgm ON app_logs USING gin (message gin_trgm_ops);
