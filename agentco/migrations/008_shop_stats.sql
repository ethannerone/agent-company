-- Daily snapshot of the owner's own Etsy shop (public data via the official API; free, read-only).
CREATE TABLE shop_daily (
  day TEXT PRIMARY KEY,                 -- company-timezone date
  sales INTEGER, reviews INTEGER, rating REAL, active INTEGER,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE shop_listing_daily (
  day TEXT NOT NULL,
  listing_id INTEGER NOT NULL,
  title TEXT NOT NULL,
  price REAL, currency TEXT,
  views INTEGER, favorites INTEGER,
  PRIMARY KEY (day, listing_id)
);
