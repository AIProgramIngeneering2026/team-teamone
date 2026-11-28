-- v1: durable createJob results. One user intent can produce only one job.
CREATE TABLE IF NOT EXISTS api_bookings (
    job_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    request_key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    space_id TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    status TEXT NOT NULL,
    checks TEXT NOT NULL,
    response_status INTEGER NOT NULL,
    response_body TEXT NOT NULL,
    UNIQUE(user_id, request_key)
);
CREATE INDEX IF NOT EXISTS api_bookings_space ON api_bookings(space_id, status);
