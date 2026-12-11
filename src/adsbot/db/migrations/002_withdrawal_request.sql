BEGIN IMMEDIATE;
ALTER TABLE deletion_jobs ADD COLUMN withdraw_amount TEXT;
ALTER TABLE deletion_jobs ADD COLUMN withdraw_started_at INTEGER;
PRAGMA user_version = 2;
COMMIT;
