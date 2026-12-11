BEGIN IMMEDIATE;
ALTER TABLE deletion_jobs ADD COLUMN account_id TEXT;
PRAGMA user_version = 3;
COMMIT;
