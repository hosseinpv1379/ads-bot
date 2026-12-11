BEGIN IMMEDIATE;
ALTER TABLE ad_snapshots ADD COLUMN account_id TEXT;
PRAGMA user_version = 4;
COMMIT;
