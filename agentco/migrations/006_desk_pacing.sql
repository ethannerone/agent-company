-- Owner desk: what each decision / to-do is holding up. Pacing: each parked event is resumed at most once.
ALTER TABLE decisions ADD COLUMN blocking TEXT NOT NULL DEFAULT '';
ALTER TABLE todos ADD COLUMN title TEXT;
ALTER TABLE todos ADD COLUMN blocking TEXT NOT NULL DEFAULT '';
CREATE TABLE resumed_parks (
  event_id INTEGER PRIMARY KEY REFERENCES events(id),
  resumed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
-- Parks from before this migration were handled by hand or by the old high-water mark.
INSERT INTO resumed_parks(event_id) SELECT id FROM events WHERE type='budget_parked';
