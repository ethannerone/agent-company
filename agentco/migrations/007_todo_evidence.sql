-- What the owner sends back for a to-do: notes + screenshots, one row per submission.
-- Files live in the vault (07 Evidence/); `digest` is the CEO's plain-text record of what they show.
CREATE TABLE todo_evidence (
  id INTEGER PRIMARY KEY,
  todo_id INTEGER NOT NULL REFERENCES todos(id),
  text TEXT NOT NULL DEFAULT '',
  files_json TEXT NOT NULL DEFAULT '[]',
  note_path TEXT,
  digest TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX todo_evidence_todo ON todo_evidence(todo_id);
