"""The Obsidian vault: knowledge and human-readable outputs, written as markdown with frontmatter.

Rules:
- New notes never overwrite an existing file (a numbered suffix is added instead), and the
  write is atomic (temp file + hard link), so the owner never sees a half-written note.
- `write_once` records each note in SQLite by (kind, ref), so a retried event returns the
  note it already wrote instead of writing a second copy.
- Only decision notes are edited after creation (`update_frontmatter`), because they carry
  the owner's answer. Reports, briefs and research notes are dated history.
"""
from __future__ import annotations

import os
import re
import sqlite3
import tempfile
from pathlib import Path
from urllib.parse import quote

import yaml

from .config import Config

INBOX = "00 Inbox"
INBOX_SENT = "00 Inbox/Sent"
BRIEFS = "01 Briefs"
REPORTS = "02 Reports"
DECISIONS = "03 Decisions"
RESEARCH = "04 Research"
DEPARTMENTS = "05 Departments"
LEDGER = "06 Ledger"

_BAD_CHARS = re.compile(r'[\\/:*?"<>|#^\[\]\x00-\x1f]')


def root(cfg: Config) -> Path:
    return Path(os.path.expanduser(cfg.vault_path))


def dept_folder(cfg: Config, dept_key: str) -> str:
    d = cfg.department(dept_key)
    return f"{REPORTS}/{safe_name(d.name if d else dept_key.title())}"


def ensure(cfg: Config) -> Path:
    """Create the folder structure (idempotent)."""
    r = root(cfg)
    folders = [INBOX, INBOX_SENT, BRIEFS, f"{REPORTS}/CEO", DECISIONS, RESEARCH, DEPARTMENTS, LEDGER]
    folders += [dept_folder(cfg, d.key) for d in cfg.departments]
    for f in folders:
        (r / f).mkdir(parents=True, exist_ok=True)
    return r


def safe_name(text: str, limit: int = 80) -> str:
    """A file-name-safe, Obsidian-link-safe version of `text`."""
    s = _BAD_CHARS.sub(" ", text or "")
    s = re.sub(r"\s+", " ", s).strip(" .")
    if len(s) > limit:
        s = s[:limit].rsplit(" ", 1)[0].rstrip(" .") or s[:limit]
    return s or "untitled"


def _abs(cfg: Config, rel: str) -> Path:
    r = root(cfg).resolve()
    p = (r / rel).resolve()
    if r != p and r not in p.parents:
        raise ValueError(f"path escapes the vault: {rel}")
    return p


# ---- markdown + frontmatter ---------------------------------------------------------

def render(frontmatter: dict, body: str) -> str:
    fm = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True, default_flow_style=False).strip()
    return f"---\n{fm}\n---\n\n{body.strip()}\n"


def parse(text: str) -> tuple[dict, str]:
    """Split a note into (frontmatter, body). Bad or missing frontmatter -> ({}, whole text)."""
    if not text.startswith("---"):
        return {}, text
    m = re.match(r"^---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(\r?\n|$)", text, re.S)
    if not m:
        return {}, text
    try:
        fm = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError:
        return {}, text
    if not isinstance(fm, dict):
        return {}, text
    return fm, text[m.end():].lstrip("\r\n")


def read(cfg: Config, rel: str) -> tuple[dict, str]:
    return parse(_abs(cfg, rel).read_text(encoding="utf-8"))


# ---- writing ------------------------------------------------------------------------

def write_new(cfg: Config, folder: str, stem: str, frontmatter: dict, body: str) -> str:
    """Write a new note; never overwrites. Returns its vault-relative path."""
    d = _abs(cfg, folder)
    d.mkdir(parents=True, exist_ok=True)
    content = render(frontmatter, body)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        stem = safe_name(stem, 120)
        for n in range(1, 1000):
            name = f"{stem}.md" if n == 1 else f"{stem} ({n}).md"
            try:
                os.link(tmp, d / name)  # atomic, and fails if the name exists
            except FileExistsError:
                continue
            return f"{folder}/{name}"
        raise RuntimeError(f"too many notes named {stem!r} in {folder}")
    finally:
        os.unlink(tmp)


def write_once(conn: sqlite3.Connection, cfg: Config, kind: str, ref: str, folder: str, stem: str,
               frontmatter: dict, body: str) -> tuple[str, bool]:
    """Write a note unless (kind, ref) was written before. Returns (path, created)."""
    row = conn.execute("SELECT path FROM vault_notes WHERE kind=? AND ref=?", (kind, ref)).fetchone()
    if row:
        return row["path"], False
    path = write_new(cfg, folder, stem, frontmatter, body)
    conn.execute("INSERT INTO vault_notes(kind, ref, path) VALUES (?,?,?) ON CONFLICT DO NOTHING", (kind, ref, path))
    return path, True


def update_frontmatter(cfg: Config, rel: str, **fields) -> bool:
    """Set frontmatter fields on an existing note (decision notes only). False if the note is gone."""
    p = _abs(cfg, rel)
    try:
        fm, body = parse(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    fm.update(fields)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".tmp-", suffix=".md")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(render(fm, body))
    os.replace(tmp, p)
    return True


def move(cfg: Config, rel: str, folder: str) -> str:
    """Move a note into `folder` without overwriting anything there. Returns the new path."""
    src = _abs(cfg, rel)
    d = _abs(cfg, folder)
    d.mkdir(parents=True, exist_ok=True)
    stem = src.stem
    for n in range(1, 1000):
        name = f"{stem}.md" if n == 1 else f"{stem} ({n}).md"
        try:
            os.link(src, d / name)
        except FileExistsError:
            continue
        os.unlink(src)
        return f"{folder}/{name}"
    raise RuntimeError(f"cannot move {rel}")


# ---- links --------------------------------------------------------------------------

def wikilink(rel: str, label: str | None = None) -> str:
    target = rel[:-3] if rel.endswith(".md") else rel
    return f"[[{target}|{label}]]" if label else f"[[{target}]]"


def obsidian_uri(cfg: Config, rel: str) -> str:
    target = rel[:-3] if rel.endswith(".md") else rel
    return f"obsidian://open?vault={quote(root(cfg).name)}&file={quote(target)}"
