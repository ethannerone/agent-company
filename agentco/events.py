"""Durable event queue in SQLite.

Lifecycle: pending -> claimed -> done | failed. A failed or crash-interrupted event is
retried once (MAX_ATTEMPTS = 2), then marked failed for good.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime

from .db import iso, utcnow

MAX_ATTEMPTS = 2


@dataclass
class Event:
    id: int
    type: str
    payload: dict
    attempts: int

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "Event":
        return cls(r["id"], r["type"], json.loads(r["payload_json"]), r["attempts"])


def enqueue(
    conn: sqlite3.Connection,
    type: str,
    payload: dict | None = None,
    *,
    due_at: datetime | None = None,
    dedupe_key: str | None = None,
) -> int | None:
    """Add an event. Returns its id, or None if dedupe_key already exists."""
    cur = conn.execute(
        "INSERT INTO events(type, payload_json, due_at, dedupe_key) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(dedupe_key) DO NOTHING",
        (type, json.dumps(payload or {}), iso(due_at or utcnow()), dedupe_key),
    )
    return cur.lastrowid if cur.rowcount else None


def claim(conn: sqlite3.Connection, limit: int, now: datetime | None = None) -> list[Event]:
    """Atomically claim up to `limit` due events. Safe across threads and processes."""
    if limit <= 0:
        return []
    now_s = iso(now or utcnow())
    rows = conn.execute(
        """
        UPDATE events SET status='claimed', attempts=attempts+1, claimed_at=?
        WHERE id IN (
          SELECT id FROM events WHERE status='pending' AND due_at<=?
          ORDER BY due_at, id LIMIT ?
        ) AND status='pending'
        RETURNING id, type, payload_json, attempts
        """,
        (now_s, now_s, limit),
    ).fetchall()
    return sorted((Event.from_row(r) for r in rows), key=lambda e: e.id)


def complete(conn: sqlite3.Connection, event_id: int) -> None:
    conn.execute(
        "UPDATE events SET status='done', finished_at=?, last_error=NULL WHERE id=?",
        (iso(utcnow()), event_id),
    )


def fail(conn: sqlite3.Connection, event_id: int, error: str) -> str:
    """Record a failure. Returns the new status: 'pending' (will retry) or 'failed'."""
    row = conn.execute(
        """
        UPDATE events SET
          status = CASE WHEN attempts < ? THEN 'pending' ELSE 'failed' END,
          last_error = ?,
          finished_at = CASE WHEN attempts < ? THEN NULL ELSE ? END
        WHERE id=? RETURNING status
        """,
        (MAX_ATTEMPTS, error[:2000], MAX_ATTEMPTS, iso(utcnow()), event_id),
    ).fetchone()
    return row["status"]


def recover(conn: sqlite3.Connection) -> int:
    """On startup: events left 'claimed' by a crash are retried once or failed. Returns count."""
    rows = conn.execute(
        """
        UPDATE events SET
          status = CASE WHEN attempts < ? THEN 'pending' ELSE 'failed' END,
          last_error = 'interrupted (dispatcher restart)'
        WHERE status='claimed' RETURNING id
        """,
        (MAX_ATTEMPTS,),
    ).fetchall()
    return len(rows)
