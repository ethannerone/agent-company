-- M4: decision kinds, owner to-dos, vault note bookkeeping, inbox pickups, deferred (batch) calls.
ALTER TABLE decisions ADD COLUMN kind TEXT NOT NULL DEFAULT 'general';
ALTER TABLE decisions ADD COLUMN payload_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE decisions ADD COLUMN raised_by TEXT;
ALTER TABLE reports ADD COLUMN summary TEXT;

-- One row per vault note the system wrote, so a retried event never writes the same note twice.
CREATE TABLE vault_notes (
  kind TEXT NOT NULL,
  ref TEXT NOT NULL,
  path TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  PRIMARY KEY (kind, ref)
);

-- Owner notes picked up from "00 Inbox/".
CREATE TABLE inbox_items (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  text_hash TEXT NOT NULL,
  event_id INTEGER REFERENCES events(id),
  moved_to TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  UNIQUE (name, text_hash)
);

-- Things the owner agreed to do (v1 takes no external actions; approvals become to-dos or missions).
CREATE TABLE todos (
  id INTEGER PRIMARY KEY,
  text TEXT NOT NULL,
  decision_id INTEGER REFERENCES decisions(id),
  status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','done')),
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  done_at TEXT
);

-- Model calls submitted to the Batch API; the budget reservation is held until the result arrives.
CREATE TABLE batches (
  id INTEGER PRIMARY KEY,
  purpose TEXT NOT NULL,
  state_json TEXT NOT NULL,
  request_json TEXT NOT NULL,
  line TEXT NOT NULL,
  reservation_id INTEGER,
  estimate_micro INTEGER NOT NULL DEFAULT 0,
  provider_batch_id TEXT,
  status TEXT NOT NULL DEFAULT 'submitting'
    CHECK (status IN ('submitting','submitted','done','failed')),
  polls INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  finished_at TEXT
);
