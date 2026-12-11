BEGIN IMMEDIATE;

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    role TEXT NOT NULL CHECK (role IN ('admin', 'viewer')),
    lang TEXT NOT NULL DEFAULT 'fa' CHECK (lang IN ('fa', 'en')),
    alerts_on INTEGER NOT NULL DEFAULT 1 CHECK (alerts_on IN (0, 1))
);

CREATE TABLE IF NOT EXISTS drafts (
    user_id INTEGER PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
    step TEXT NOT NULL,
    data_json TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_actions (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(user_id),
    kind TEXT NOT NULL,
    ad_id INTEGER,
    payload_json TEXT NOT NULL,
    idempotency_key TEXT,
    status TEXT NOT NULL CHECK (status IN
        ('pending', 'executing', 'done', 'failed', 'unknown', 'expired', 'cancelled')),
    error_code TEXT,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS pending_actions_status_expiry
    ON pending_actions(status, expires_at);

CREATE TABLE IF NOT EXISTS deletion_jobs (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(user_id),
    ad_id INTEGER NOT NULL,
    state TEXT NOT NULL,
    run_after INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    idempotency_key TEXT NOT NULL,
    error_code TEXT,
    created_at INTEGER NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS one_open_delete ON deletion_jobs(ad_id)
    WHERE state NOT IN ('done', 'failed', 'cancelled');

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    ad_id INTEGER,
    amount TEXT,
    result TEXT NOT NULL,
    detail_json TEXT
);

CREATE INDEX IF NOT EXISTS audit_log_at_action ON audit_log(at, action);

CREATE TABLE IF NOT EXISTS ad_snapshots (
    ad_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL,
    remaining_budget TEXT,
    last_alert TEXT,
    seen_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS targeting_presets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    target_json TEXT NOT NULL
);

PRAGMA user_version = 1;

COMMIT;
