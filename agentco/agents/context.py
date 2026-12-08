"""Fresh-session context for CEO/lead wakes, built from SQLite (and the vault from M4).

No chat history is carried between wakes. Sections are added in priority order and
the assembled text is capped at cfg.agents.context_chars; lower-priority sections
are trimmed first.
"""
from __future__ import annotations

import json
import sqlite3

from .. import budget
from ..config import Config


def clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 15] + " …[truncated]"


def assemble(sections: list[tuple[str, str]], limit: int) -> str:
    """sections are (title, body) in priority order; trim from the end until under limit."""
    out, used = [], 0
    for title, body in sections:
        block = f"## {title}\n{body.strip() or '(none)'}\n"
        room = limit - used
        if room <= 200:
            break
        if len(block) > room:
            block = clip(block, room)
        out.append(block)
        used += len(block)
    return "\n".join(out)


def agent_id(conn: sqlite3.Connection, dept_key: str, role: str) -> int:
    return conn.execute(
        "SELECT a.id FROM agents a JOIN departments d ON d.id=a.department_id WHERE d.key=? AND a.role=?",
        (dept_key, role),
    ).fetchone()["id"]


def set_status(conn: sqlite3.Connection, agent: int, status: str, task_id: int | None = None) -> None:
    conn.execute("UPDATE agents SET status=?, current_task_id=? WHERE id=?", (status, task_id, agent))


def log(conn: sqlite3.Connection, agent: int, event_id: int | None, trigger: str, summary: str,
        detail: dict | None = None, model: str | None = None, cost_micro: int = 0) -> None:
    conn.execute(
        "INSERT INTO agent_log(agent_id, event_id, trigger, summary, detail_json, model, cost_micro) VALUES (?,?,?,?,?,?,?)",
        (agent, event_id, trigger, summary, json.dumps(detail) if detail else None, model, cost_micro),
    )


def budget_line(conn: sqlite3.Connection, cfg: Config) -> str:
    s = budget.summary(conn, cfg)
    lines = ", ".join(f"{k} ${v['spent_usd']:.2f}/${v['cap_usd']:.0f}" for k, v in s["lines"].items())
    return f"Mode: {s['mode']}. Month {s['month']}: ${s['spent_usd']:.2f} of ${s['cap_usd']:.0f} spent. Lines: {lines}."


def missions(conn: sqlite3.Connection, status_sql: str, limit: int = 10) -> str:
    rows = conn.execute(
        f"""SELECT t.id, d.key dept, t.status, t.input_json, t.output_json, t.progress_note
            FROM tasks t JOIN departments d ON d.id=t.department_id
            WHERE t.type='mission' AND t.status {status_sql} ORDER BY t.id DESC LIMIT ?""",
        (limit,),
    ).fetchall()
    out = []
    for r in rows:
        m = json.loads(r["input_json"]).get("mission", "")
        line = f"- mission #{r['id']} [{r['dept']}, {r['status']}]: {clip(m, 300)}"
        if r["output_json"]:
            report = json.loads(r["output_json"]).get("report", "")
            line += f"\n  Report: {clip(report, 3500)}"
        out.append(line)
    return "\n".join(out)


def open_decisions(conn: sqlite3.Connection) -> str:
    rows = conn.execute("SELECT id, question, status FROM decisions WHERE status='open' ORDER BY id").fetchall()
    return "\n".join(f"- decision #{r['id']}: {clip(r['question'], 300)}" for r in rows)


def awaiting_review(r) -> bool:
    """A finished worker result the lead hasn't accepted yet."""
    return r["status"] == "done" and not (r["progress_note"] or "").startswith("accepted by lead")


def mission_tasks(conn: sqlite3.Connection, mission_id: int, limit: int | None = None) -> str:
    """Every task of the mission. Results still waiting for the lead's verdict keep their full output; if the
    list is longer than `limit`, the other outputs are shortened evenly. (Trimming from the end would cut the
    newest results, the ones the lead must review.)"""
    rows = conn.execute("SELECT * FROM tasks WHERE parent_id=? ORDER BY id", (mission_id,)).fetchall()

    waiting = awaiting_review
    def line(r, n: int) -> str:
        s = f"- task #{r['id']} {r['type']} [{r['status']}, tier={r['tier']}] input={clip(r['input_json'], 400)}"
        if r["output_json"] and n:
            s += f"\n  output={clip(r['output_json'], n)}"
        if r["progress_note"]:
            s += f"\n  note: {clip(r['progress_note'], 300)}"
        return s

    full = "\n".join(line(r, 2500) for r in rows)
    if limit is None or len(full) <= limit:
        return full
    room = limit - sum(len(line(r, 0)) + 1 for r in rows) - 12 * len(rows)
    n_wait = sum(1 for r in rows if r["output_json"] and waiting(r))
    n_other = sum(1 for r in rows if r["output_json"] and not waiting(r))
    w = max(300, min(2500, (room - 150 * n_other) // max(1, n_wait)))   # results awaiting a verdict come first
    per = max(150, (room - w * n_wait) // max(1, n_other))
    return "\n".join(line(r, w if waiting(r) else per) for r in rows)


def refusing_sites(conn: sqlite3.Connection, days: int = 14) -> str:
    """Hosts that refused pages recently (403 / robots.txt), so leads stop planning fetches there."""
    from urllib.parse import urlsplit

    rows = conn.execute(
        "SELECT progress_note FROM tasks WHERE type IN ('fetch_summarize','verify_claims') AND status='exhausted' "
        "AND (progress_note LIKE '%HTTP 403%' OR progress_note LIKE '%HTTP 401%' OR progress_note LIKE '%robots.txt%') "
        "AND updated_at > strftime('%Y-%m-%dT%H:%M:%fZ','now', ?)", (f"-{days} days",)).fetchall()
    hosts: dict[str, int] = {}
    for r in rows:
        for url in __import__("re").findall(r"https?://\S+", r["progress_note"]):
            h = urlsplit(url).netloc.lower().removeprefix("www.")
            hosts[h] = hosts.get(h, 0) + 1
            break
    if not hosts:
        return ""
    listed = ", ".join(f"{h} ({n}x)" for h, n in sorted(hosts.items(), key=lambda x: -x[1]))
    return (f"These sites refused automated fetches recently: {listed}. Don't plan fetches there; "
            "use other sources (official help pages hosted elsewhere, search snippets as weak evidence) "
            "or record the gap as [TBD: no evidence].")
