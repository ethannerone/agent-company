-- Owner calls on single designs after approval: 'dropped' (won't be sold) or 'apparel' (remade for
-- apparel instead). Dropped designs are left out of uploads and drafts.
CREATE TABLE design_flags (
  task_id INTEGER PRIMARY KEY REFERENCES tasks(id),
  status TEXT NOT NULL CHECK (status IN ('dropped','apparel')),
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
