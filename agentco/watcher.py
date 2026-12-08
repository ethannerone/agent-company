"""Plain-code vault watcher, run by the dispatcher every `vault.scan_seconds`.

- `00 Inbox/`: a note that has been unchanged for `inbox_settle_seconds` (Obsidian autosaves
  while you type) becomes an `owner_direction` event, then moves to `00 Inbox/Sent/`.
- `03 Decisions/`: an open decision whose note has a non-empty `answer:` is answered.
"""
from __future__ import annotations

import hashlib
import logging
import sqlite3
from datetime import datetime

from . import decisions, events, vault
from .config import Config
from .db import utcnow

log = logging.getLogger("agentco.watcher")

MAX_DIRECTION_CHARS = 4000


def scan(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None) -> dict:
    return {"answers": scan_answers(conn, cfg), "inbox": scan_inbox(conn, cfg, now)}


def scan_answers(conn: sqlite3.Connection, cfg: Config) -> int:
    n = 0
    for row in decisions.open_rows(conn):
        if not row["vault_path"]:
            continue
        try:
            fm, _ = vault.read(cfg, row["vault_path"])
        except (FileNotFoundError, ValueError):
            continue
        ans = fm.get("answer")
        if isinstance(ans, bool):  # YAML reads `answer: yes` / `answer: no` as booleans
            ans = "yes" if ans else "no"
        if ans is None or not str(ans).strip():
            continue
        if decisions.answer(conn, cfg, row["id"], str(ans), via="vault"):
            n += 1
    return n


def scan_inbox(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None) -> int:
    inbox = vault.root(cfg) / vault.INBOX
    if not inbox.is_dir():
        return 0
    now_ts = (now or utcnow()).timestamp()
    n = 0
    for p in sorted(inbox.glob("*.md")):
        if p.name.startswith("."):
            continue
        try:
            if now_ts - p.stat().st_mtime < cfg.vault.inbox_settle_seconds:
                continue  # still being written
            text = p.read_text(encoding="utf-8")
        except (FileNotFoundError, UnicodeDecodeError):
            continue
        fm, body = vault.parse(text)
        body = body.strip()
        if not body or fm.get("type") == "readme":
            continue
        h = hashlib.sha256(body.encode()).hexdigest()
        rel = f"{vault.INBOX}/{p.name}"
        seen = conn.execute("SELECT id FROM inbox_items WHERE name=? AND text_hash=?", (p.name, h)).fetchone()
        if seen is None:
            direction = f"(From the owner's note \"{p.stem}\")\n{body[:MAX_DIRECTION_CHARS]}"
            eid = events.enqueue(conn, "owner_direction", {"text": direction, "source": "vault", "note": p.name})
            conn.execute("INSERT INTO inbox_items(name, text_hash, event_id) VALUES (?,?,?)", (p.name, h, eid))
            n += 1
            log.info("inbox note %r -> owner_direction event %s", p.name, eid)
        moved = vault.move(cfg, rel, vault.INBOX_SENT)
        conn.execute("UPDATE inbox_items SET moved_to=? WHERE name=? AND text_hash=?", (moved, p.name, h))
    return n
