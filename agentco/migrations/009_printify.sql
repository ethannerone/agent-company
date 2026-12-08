-- Printify (owner decision 2026-12-01): product cost per listing, and design images uploaded to the
-- owner's Printify media library after the owner approves them. One upload per design task.
ALTER TABLE shop_listing_daily ADD COLUMN cost REAL;
CREATE TABLE printify_uploads (
  task_id INTEGER PRIMARY KEY REFERENCES tasks(id),
  decision_id INTEGER,
  upload_id TEXT,
  file_name TEXT NOT NULL,
  error TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
