"""The decision queue: questions only the owner can answer.

A decision lives in SQLite (source of truth for status) and as a note in `03 Decisions/`.
The owner answers in the UI/CLI or by filling `answer:` in the note's frontmatter; either
way `answer()` records it and enqueues `owner_answered`, which wakes the CEO.

Budget decisions (raised by code when a line hits its cap) are applied by code, not the
CEO: "raise" sets a higher line cap for the month and re-runs the parked work; anything
else lets the parked work's missions carry on without it.
"""
from __future__ import annotations

import json
import logging
import sqlite3

from . import budget, events, vault
from .config import Config
from .db import iso, utcnow

log = logging.getLogger("agentco.decisions")

YES_WORDS = ("yes", "y", "raise", "approve", "approved", "ok", "okay", "go", "do it")


def _company_id(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT id FROM companies ORDER BY id LIMIT 1").fetchone()["id"]


def get(conn: sqlite3.Connection, decision_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM decisions WHERE id=?", (decision_id,)).fetchone()


def options(row: sqlite3.Row) -> list[str]:
    return json.loads(row["options_json"] or "[]")


def resolved_answer(row: sqlite3.Row) -> str:
    """The owner's answer, with a bare option number expanded to that option's text."""
    text = (row["answer"] or "").strip()
    opts = options(row)
    head = text.split(maxsplit=1)
    if head and head[0].rstrip(".):").isdigit():
        n = int(head[0].rstrip(".):"))
        if 1 <= n <= len(opts):
            rest = f" ({head[1]})" if len(head) > 1 else ""
            return f"option {n}: {opts[n - 1]}{rest}"
    return text


def create(conn: sqlite3.Connection, cfg: Config, *, question: str, context: str = "", options: list[str] | None = None,
           recommendation: str = "", cost_risk: str = "", deadline: str | None = None, kind: str = "general",
           payload: dict | None = None, raised_by: str = "ceo", blocking: str = "") -> int:
    opts = options or []
    did = conn.execute(
        "INSERT INTO decisions(company_id, question, context, options_json, recommendation, cost_risk, deadline, "
        "kind, payload_json, raised_by, blocking) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (_company_id(conn), question, context, json.dumps(opts), recommendation, cost_risk, deadline, kind,
         json.dumps(payload or {}), raised_by, blocking),
    ).lastrowid
    created = utcnow().astimezone(cfg.tz)
    fm = {"type": "decision", "id": did, "status": "open", "kind": kind, "raised_by": raised_by,
          "created": created.strftime("%Y-%m-%d"), "deadline": deadline or "", "blocking": bool(blocking), "answer": ""}
    opt_lines = "\n".join(f"{i}. {o}" for i, o in enumerate(opts, 1)) or "(open question: answer in your own words)"
    body = (f"# Decision {did}: {question}\n\n"
            + (f"> **Blocking the company:** {blocking}\n\n" if blocking else "") +
            f"## Context\n{context or '(none)'}\n\n"
            f"## Options\n{opt_lines}\n\n"
            f"## Recommendation\n{recommendation or '(none)'}\n\n"
            f"## Cost / risk\n{cost_risk or '(none)'}\n\n"
            "## How to answer\n"
            "Fill in `answer:` in the properties above with an option number or your own words, "
            "for example `answer: 1` or `answer: yes, but cap it at $20`. The CEO picks it up within a minute.\n")
    path, _ = vault.write_once(conn, cfg, "decision", str(did), vault.DECISIONS,
                               f"D{did:04d} {vault.safe_name(question, 70)}", fm, body)
    conn.execute("UPDATE decisions SET vault_path=? WHERE id=?", (path, did))
    return did


def answer(conn: sqlite3.Connection, cfg: Config, decision_id: int, text: str, via: str = "cli") -> bool:
    """Record the owner's answer. False if the decision isn't open (already answered or unknown)."""
    text = str(text).strip()
    if not text:
        return False
    row = conn.execute(
        "UPDATE decisions SET status='answered', answer=?, answered_at=? WHERE id=? AND status='open' RETURNING *",
        (text, iso(utcnow()), decision_id),
    ).fetchone()
    if row is None:
        return False
    if row["vault_path"]:
        vault.update_frontmatter(cfg, row["vault_path"], status="answered", answer=text, answered_via=via)
    log.info("decision %s answered via %s", decision_id, via)
    if row["kind"] == "budget":
        _apply_budget_answer(conn, cfg, row)
    else:
        if row["kind"] == "design_review":
            from .agents import lead
            try:
                if path := lead.launch_pack(conn, cfg, row):
                    log.info("launch pack for decision %s: %s", decision_id, path)
            except Exception:
                log.exception("launch pack for decision %s failed", decision_id)
            events.enqueue(conn, "printify_upload", {"decision_id": decision_id},
                           dedupe_key=f"printify_upload:{decision_id}")
        events.enqueue(conn, "owner_answered", {"decision_id": decision_id}, dedupe_key=f"answered:{decision_id}")
    return True


def close(conn: sqlite3.Connection, cfg: Config, decision_id: int, note: str = "") -> None:
    row = conn.execute("UPDATE decisions SET status='closed' WHERE id=? AND status!='closed' RETURNING vault_path",
                       (decision_id,)).fetchone()
    if row and row["vault_path"]:
        fields = {"status": "closed"}
        if note:
            fields["outcome"] = note
        vault.update_frontmatter(cfg, row["vault_path"], **fields)


def open_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM decisions WHERE status='open' ORDER BY id").fetchall()


# ---- owner to-dos ---------------------------------------------------------------------

def add_todo(conn: sqlite3.Connection, text: str, decision_id: int | None = None, title: str | None = None,
             blocking: str = "") -> int:
    return conn.execute("INSERT INTO todos(text, decision_id, title, blocking) VALUES (?,?,?,?)",
                        (text, decision_id, title, blocking)).lastrowid


def todo_title(row) -> str:
    """The to-do's short title; older to-dos without one use their first sentence."""
    if row["title"]:
        return row["title"]
    import re
    first = re.split(r"(?<=[.!?:])\s|\s\(", row["text"].strip(), maxsplit=1)[0]
    return first if len(first) <= 90 else first[:87].rsplit(" ", 1)[0] + "…"


def finish_todo(conn: sqlite3.Connection, todo_id: int) -> bool:
    cur = conn.execute("UPDATE todos SET status='done', done_at=? WHERE id=? AND status='open'", (iso(utcnow()), todo_id))
    return cur.rowcount > 0


# ---- owner evidence on to-dos ----------------------------------------------------------

EVIDENCE_FOLDER = "07 Evidence"
IMAGE_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
MAX_IMAGE_BYTES = 5_000_000     # the Anthropic API's per-image limit
MAX_IMAGES = 8


class EvidenceError(ValueError):
    pass


def get_todo(conn: sqlite3.Connection, todo_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM todos WHERE id=?", (todo_id,)).fetchone()


def add_evidence(conn: sqlite3.Connection, cfg: Config, todo_id: int, text: str = "",
                 images: list[tuple[str, bytes]] | None = None, via: str = "ui") -> int:
    """The owner sends back what they found for a to-do: notes and/or screenshots ((mime, bytes) pairs).
    Works on open to-dos (which it marks done) and on finished ones. The files and a note go in the vault's
    07 Evidence/, and an `owner_evidence` event wakes the CEO to read them. Returns the evidence id."""
    text, images = (text or "").strip(), images or []
    todo = get_todo(conn, todo_id)
    if todo is None:
        raise EvidenceError(f"no to-do #{todo_id}")
    if not text and not images:
        raise EvidenceError("nothing to add: write a note or attach a screenshot")
    if len(images) > MAX_IMAGES:
        raise EvidenceError(f"at most {MAX_IMAGES} screenshots at a time")
    for mime, data in images:
        if mime not in IMAGE_TYPES:
            raise EvidenceError(f"unsupported file type {mime!r} (use PNG, JPEG, GIF or WebP)")
        if not data:
            raise EvidenceError("a screenshot is empty")
        if len(data) > MAX_IMAGE_BYTES:
            raise EvidenceError(f"a screenshot is {len(data) / 1e6:.1f} MB; the limit is 5 MB")
    eid = conn.execute("INSERT INTO todo_evidence(todo_id, text) VALUES (?,?)", (todo_id, text)).lastrowid
    files = []
    if images:
        adir = vault._abs(cfg, f"{EVIDENCE_FOLDER}/attachments")
        adir.mkdir(parents=True, exist_ok=True)
        for i, (mime, data) in enumerate(images, 1):
            name = f"todo-{todo_id}-e{eid}-{i}.{IMAGE_TYPES[mime]}"
            (adir / name).write_bytes(data)
            files.append({"path": f"{EVIDENCE_FOLDER}/attachments/{name}", "mime": mime})
    title = todo_title(todo)
    body = (f"# Evidence for to-do #{todo_id}: {title}\n\n**The to-do:** {todo['text']}\n\n"
            f"## Owner's notes\n\n{text or '(none)'}\n\n"
            + (f"## Screenshots\n\n" + "\n\n".join(f"![[{f['path'].rsplit('/', 1)[1]}]]" for f in files) + "\n"
               if files else ""))
    note = vault.write_new(cfg, EVIDENCE_FOLDER, f"{utcnow().astimezone(cfg.tz):%Y-%m-%d} To-do {todo_id} evidence",
                           {"type": "evidence", "todo": todo_id, "screenshots": len(files), "via": via,
                            "source": "owner-reported"}, body)
    conn.execute("UPDATE todo_evidence SET files_json=?, note_path=? WHERE id=?", (json.dumps(files), note, eid))
    if todo["status"] == "open":
        finish_todo(conn, todo_id)
    events.enqueue(conn, "owner_evidence", {"todo_id": todo_id, "evidence_id": eid}, dedupe_key=f"evidence:{eid}")
    log.info("evidence #%s for to-do %s via %s (%d screenshot(s))", eid, todo_id, via, len(files))
    return eid


def evidence_for(conn: sqlite3.Connection, todo_id: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM todo_evidence WHERE todo_id=? ORDER BY id", (todo_id,)).fetchall()


def recent_done_todos(conn: sqlite3.Connection, days: int = 7) -> list[sqlite3.Row]:
    """Finished to-dos the owner may still want to add evidence to."""
    from datetime import timedelta
    return conn.execute("SELECT * FROM todos WHERE status='done' AND done_at >= ? ORDER BY done_at DESC",
                        (iso(utcnow() - timedelta(days=days)),)).fetchall()


def open_todos(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM todos WHERE status='open' ORDER BY id").fetchall()


# ---- budget parks -------------------------------------------------------------------

PACE, LIFTABLE = ("daily pace",), ("kill switch", "monthly cap", "daily pace")


def resume_parked(conn: sqlite3.Connection, reasons: tuple[str, ...] = LIFTABLE) -> int:
    """Re-run work parked for one of `reasons` (call after lifting the kill switch or ceiling, or at the start
    of a new day for pacing). Line-cap parks are resumed through their budget decision. Each park runs once."""
    rows = conn.execute("SELECT e.id, e.payload_json FROM events e LEFT JOIN resumed_parks r ON r.event_id=e.id "
                        "WHERE e.type='budget_parked' AND r.event_id IS NULL ORDER BY e.id").fetchall()
    n, standup = 0, False
    for r in rows:
        p = json.loads(r["payload_json"])
        if not any(k in p.get("reason", "") for k in reasons):
            continue
        orig = conn.execute("SELECT type, payload_json FROM events WHERE id=?", (p.get("event_id"),)).fetchone()
        if orig and not (orig["type"] == "ceo_standup" and standup):   # one stand-up covers all missed ones
            standup = standup or orig["type"] == "ceo_standup"
            events.enqueue(conn, orig["type"], json.loads(orig["payload_json"]))
            n += 1
        conn.execute("INSERT INTO resumed_parks(event_id) VALUES (?) ON CONFLICT DO NOTHING", (r["id"],))
    return n


MONTH_END = ("daily pace", "monthly cap")


def new_day(conn: sqlite3.Connection, cfg: Config, now=None) -> int:
    """Once per company-timezone day: re-run work that budget pacing parked yesterday. On the first day of a
    new month, also re-run work parked by last month's cap or ceiling (kill-switch parks wait for the owner)."""
    from .db import get_setting, set_setting

    previous = get_setting(conn, "pace_day") or ""
    today = (now or utcnow()).astimezone(cfg.tz).strftime("%Y-%m-%d")
    if previous == today:
        return 0
    set_setting(conn, "pace_day", today)
    new_month = bool(previous) and previous[:7] != today[:7]  # first run ever: not a month change
    return resume_parked(conn, MONTH_END if new_month else PACE)


def on_budget_parked(ctx, ev: events.Event) -> None:
    """Handler: work hit a budget cap. One open decision per line collects every parked event."""
    conn, cfg = ctx.conn, ctx.cfg
    p = ev.payload
    line, reason = p.get("line", ""), p.get("reason", "")
    parked = {"event_id": p.get("event_id"), "event_type": p.get("event_type")}
    if any(k in reason for k in LIFTABLE) or line not in cfg.budget.lines:
        # Nothing to decide: the kill switch is the owner's own, the $100 cap is a hard rule, and
        # daily-pace parks resume by themselves tomorrow.
        log.warning("work parked (%s); no decision raised", reason)
        return
    month = budget.month_key(cfg)
    for row in conn.execute("SELECT * FROM decisions WHERE kind='budget' AND status='open'"):
        data = json.loads(row["payload_json"])
        if data.get("line") == line and data.get("month") == month:
            if parked not in data["parked"]:
                data["parked"].append(parked)
                conn.execute("UPDATE decisions SET payload_json=? WHERE id=?", (json.dumps(data), row["id"]))
            return
    step = cfg.budget.raise_step_usd
    cap = budget.line_cap_micro(conn, cfg, line, month) / budget.MICRO
    create(
        conn, cfg, kind="budget", raised_by="budget gate",
        question=f"The '{line}' budget line hit its ${cap:.2f} cap for {month}. Raise it by ${step:.0f}?",
        context=f"Work was parked: {reason}. More parked work on this line is added to this decision until you answer.",
        options=[f"Raise '{line}' by ${step:.0f} for {month} and resume the parked work",
                 "Wait until next month; missions carry on without the parked work"],
        recommendation="Raise only if the parked work matters this month. The $100 monthly cap still applies either way.",
        blocking=f"Work on the '{line}' budget line is paused until you answer.",
        cost_risk=f"Up to ${step:.0f} more this month; total monthly spend can never pass ${cfg.budget.monthly_cap_usd:.0f}.",
        payload={"line": line, "month": month, "step_usd": step, "parked": [parked]},
    )


def _says_yes(row: sqlite3.Row) -> bool:
    text = (row["answer"] or "").strip().lower()
    if text.split(maxsplit=1)[:1] == ["1"] or text.startswith("1.") or text.startswith("1)"):
        return True
    return any(text == w or text.startswith(w + " ") or text.startswith(w + ",") for w in YES_WORDS)


def _apply_budget_answer(conn: sqlite3.Connection, cfg: Config, row: sqlite3.Row) -> None:
    from .agents import lead  # late import: lead imports this module

    data = json.loads(row["payload_json"])
    line, month = data["line"], data["month"]
    parked_events = [conn.execute("SELECT type, payload_json FROM events WHERE id=?", (p["event_id"],)).fetchone()
                     for p in data.get("parked", []) if p.get("event_id")]
    parked_events = [e for e in parked_events if e is not None]
    if _says_yes(row):
        if month == budget.month_key(cfg):
            new_cap = budget.line_cap_micro(conn, cfg, line, month) / budget.MICRO + data["step_usd"]
            budget.set_line_cap(conn, cfg, line, new_cap, month)
            outcome = f"raised {line} to ${new_cap:.2f} for {month}; re-ran {len(parked_events)} parked item(s)"
        else:
            outcome = f"new month: {line} is back to its normal cap; re-ran {len(parked_events)} parked item(s)"
        for e in parked_events:
            events.enqueue(conn, e["type"], json.loads(e["payload_json"]))
    else:
        # Let missions finish with what they have: wake each affected lead once for review.
        # Worker parks: wake the lead once to review what the mission has. Lead parks (its own line is
        # out): close the mission by code, since another lead wake would just park again.
        review, close_now = set(), set()
        for e in parked_events:
            p = json.loads(e["payload_json"])
            if e["type"] == "task_run":
                parent = conn.execute("SELECT parent_id FROM tasks WHERE id=?", (p["task_id"],)).fetchone()
                if parent and parent["parent_id"]:
                    review.add(parent["parent_id"])
            elif "mission_id" in p:
                close_now.add(p["mission_id"])
        for mid in close_now:
            lead.close_without_lead(conn, cfg, mid, f"Closed without a final review: the {line} budget line was "
                                               f"exhausted and the owner chose to wait.")
        for mid in review - close_now:
            kids = conn.execute("SELECT status FROM tasks WHERE parent_id=?", (mid,)).fetchall()
            if all(k["status"] in lead.SETTLED for k in kids):
                events.enqueue(conn, "batch_finished", {"mission_id": mid}, dedupe_key=f"budget_wait:{row['id']}:{mid}")
        outcome = "owner chose to wait; parked work stays parked"
    close(conn, cfg, row["id"], outcome)
    log.info("budget decision %s: %s", row["id"], outcome)
