-- Core schema. Money is stored as integer micro-dollars (1 USD = 1_000_000).

CREATE TABLE companies (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE
);

CREATE TABLE departments (
  id INTEGER PRIMARY KEY,
  company_id INTEGER NOT NULL REFERENCES companies(id),
  key TEXT NOT NULL,
  name TEXT NOT NULL,
  report_cron TEXT,
  UNIQUE (company_id, key)
);

CREATE TABLE agents (
  id INTEGER PRIMARY KEY,
  department_id INTEGER NOT NULL REFERENCES departments(id),
  role TEXT NOT NULL CHECK (role IN ('ceo','lead','worker')),
  name TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'asleep'
    CHECK (status IN ('idle','working','waiting_owner','escalated','asleep')),
  current_task_id INTEGER
);

CREATE TABLE events (
  id INTEGER PRIMARY KEY,
  type TEXT NOT NULL,
  payload_json TEXT NOT NULL DEFAULT '{}',
  dedupe_key TEXT UNIQUE,
  due_at TEXT NOT NULL,                -- ISO-8601 UTC
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending','claimed','done','failed')),
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  claimed_at TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  finished_at TEXT
);
CREATE INDEX events_ready ON events(status, due_at);

CREATE TABLE tasks (
  id INTEGER PRIMARY KEY,
  department_id INTEGER NOT NULL REFERENCES departments(id),
  parent_id INTEGER REFERENCES tasks(id),
  agent_id INTEGER REFERENCES agents(id),
  type TEXT NOT NULL,
  input_json TEXT NOT NULL DEFAULT '{}',
  output_json TEXT,
  tier TEXT,
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending','running','done','escalated','exhausted','parked','failed')),
  attempts INTEGER NOT NULL DEFAULT 0,
  progress_note TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE task_attempts (
  id INTEGER PRIMARY KEY,
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  tier TEXT NOT NULL,
  model TEXT NOT NULL,
  ok INTEGER NOT NULL,
  failure_reason TEXT,
  usage_json TEXT,
  cost_micro INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE ledger (
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  month TEXT NOT NULL,                 -- YYYY-MM in company timezone
  line TEXT NOT NULL,                  -- budget line charged
  kind TEXT NOT NULL CHECK (kind IN ('llm','search')),
  model TEXT,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  cache_read_tokens INTEGER NOT NULL DEFAULT 0,
  cache_write_tokens INTEGER NOT NULL DEFAULT 0,
  cost_micro INTEGER NOT NULL,
  reserved INTEGER NOT NULL DEFAULT 0, -- 1 = pre-call estimate held by the gate, not yet settled
  task_id INTEGER REFERENCES tasks(id)
);
CREATE INDEX ledger_month_line ON ledger(month, line);

-- Owner overrides of a line's cap for a given month (e.g. "raise Research by $5").
CREATE TABLE budget_overrides (
  month TEXT NOT NULL,
  line TEXT NOT NULL,
  cap_micro INTEGER NOT NULL,
  PRIMARY KEY (month, line)
);

-- Threshold crossings already announced, so each fires once per month.
CREATE TABLE budget_alerts (
  month TEXT NOT NULL,
  line TEXT NOT NULL,
  threshold REAL NOT NULL,
  PRIMARY KEY (month, line, threshold)
);

CREATE TABLE settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE decisions (
  id INTEGER PRIMARY KEY,
  company_id INTEGER NOT NULL REFERENCES companies(id),
  question TEXT NOT NULL,
  context TEXT,
  options_json TEXT NOT NULL DEFAULT '[]',
  recommendation TEXT,
  cost_risk TEXT,
  deadline TEXT,
  status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','answered','closed')),
  answer TEXT,
  vault_path TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  answered_at TEXT
);

CREATE TABLE reports (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('dept','ceo','brief')),
  department_id INTEGER REFERENCES departments(id),
  period TEXT NOT NULL,
  vault_path TEXT,
  drafted_by_local INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE sources (
  id INTEGER PRIMARY KEY,
  url TEXT NOT NULL,
  title TEXT,
  fetched_at TEXT NOT NULL,
  text_hash TEXT
);

CREATE TABLE task_sources (
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  source_id INTEGER NOT NULL REFERENCES sources(id),
  PRIMARY KEY (task_id, source_id)
);
