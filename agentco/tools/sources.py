"""Fetched pages ("sources") and which tasks used them. Basis of the citation check."""
from __future__ import annotations

import hashlib
import re
import sqlite3
from urllib.parse import urlsplit, urlunsplit

from ..db import iso, utcnow

URL_RE = re.compile(r"https?://[^\s<>\"'\])]+")


def norm_url(url: str) -> str:
    """Canonical form for matching: lowercase scheme/host, no fragment, no trailing slash or punctuation."""
    url = url.strip().rstrip(".,;:!?)]}'\"")
    p = urlsplit(url)
    path = p.path.rstrip("/") or ""
    return urlunsplit((p.scheme.lower(), p.netloc.lower().removeprefix("www."), path, p.query, ""))


def urls_in(text: str) -> list[str]:
    return [norm_url(u) for u in URL_RE.findall(text or "")]


_TYPO = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-",
                       "\u00a0": " ", "\u2026": "..."})


def norm_text(t: str) -> str:
    """Lowercase, single spaces, and typographic quotes/dashes folded to plain ASCII."""
    return re.sub(r"\s+", " ", (t or "").translate(_TYPO)).strip().lower()


def quote_in(quote: str, text: str) -> bool:
    """True if `quote` appears in `text`, ignoring case and whitespace differences."""
    q = norm_text(quote).strip(" .\"'“”…")
    return bool(q) and q in norm_text(text)


def save(conn: sqlite3.Connection, url: str, title: str, text: str, final_url: str | None = None) -> int:
    key = norm_url(url)
    conn.execute(
        "INSERT INTO sources(url, title, fetched_at, text_hash, text, final_url) VALUES (?,?,?,?,?,?) "
        "ON CONFLICT(url) DO UPDATE SET title=excluded.title, fetched_at=excluded.fetched_at, "
        "text_hash=excluded.text_hash, text=excluded.text, final_url=excluded.final_url",
        (key, title, iso(utcnow()), hashlib.sha256(text.encode()).hexdigest(), text,
         norm_url(final_url) if final_url else None),
    )
    return conn.execute("SELECT id FROM sources WHERE url=?", (key,)).fetchone()["id"]


def get(conn: sqlite3.Connection, url: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM sources WHERE url=?", (norm_url(url),)).fetchone()


def link(conn: sqlite3.Connection, task_id: int, source_id: int) -> None:
    conn.execute("INSERT INTO task_sources(task_id, source_id) VALUES (?,?) ON CONFLICT DO NOTHING",
                 (task_id, source_id))


SHARED_SOURCE_DAYS = 60


_COLS = "s.id, s.url, s.title, s.final_url, s.fetched_at"  # no page text: callers that quote use text_of()


def known_sources(conn: sqlite3.Connection, mission_id: int | None, days: int = SHARED_SOURCE_DAYS) -> dict[str, dict]:
    """Pages that may be cited from this mission: its own fetches plus any page the company fetched (and
    stored) in the last `days`. A citation still always points at stored page text we really retrieved.
    Entries carry url/title/fetched_at, not the text (that would load every page on every check)."""
    rows = conn.execute(f"SELECT {_COLS} FROM sources s WHERE s.text IS NOT NULL AND s.text != '' "
                        "AND s.fetched_at > strftime('%Y-%m-%dT%H:%M:%fZ','now', ?)", (f"-{days} days",)).fetchall()
    out = _pages(rows)
    out.update(mission_sources(conn, mission_id))
    return out


def _pages(rows) -> dict[str, dict]:
    out = {}
    for r in rows:
        page = {"id": r["id"], "url": r["url"], "title": r["title"], "fetched_at": r["fetched_at"]}
        out[r["url"]] = page
        if r["final_url"]:
            out[r["final_url"]] = page
    return out


def text_of(conn: sqlite3.Connection, page: dict | None) -> str:
    """Stored text of a page from known_sources()/mission_sources() ('' if none)."""
    if not page:
        return ""
    row = conn.execute("SELECT text FROM sources WHERE id=?", (page["id"],)).fetchone()
    return (row["text"] if row else "") or ""


def mission_sources(conn: sqlite3.Connection, mission_id: int | None) -> dict[str, dict]:
    """Every page fetched by any task of this mission, keyed by normalized URL (and final URL)."""
    if mission_id is None:
        return {}
    rows = conn.execute(
        f"""SELECT DISTINCT {_COLS} FROM sources s
           JOIN task_sources ts ON ts.source_id = s.id
           JOIN tasks t ON t.id = ts.task_id
           WHERE t.parent_id = ? OR t.id = ?""",
        (mission_id, mission_id),
    ).fetchall()
    return _pages(rows)
