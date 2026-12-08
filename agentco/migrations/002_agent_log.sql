-- One row per agent wake: what woke it and what it decided (for reports, UI bubbles, audits).
CREATE TABLE agent_log (
  id INTEGER PRIMARY KEY,
  agent_id INTEGER NOT NULL REFERENCES agents(id),
  event_id INTEGER REFERENCES events(id),
  trigger TEXT NOT NULL,
  summary TEXT NOT NULL,
  detail_json TEXT,
  model TEXT,
  cost_micro INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX agent_log_agent ON agent_log(agent_id, id);
