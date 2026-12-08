"""Read models for the office UI, built straight from SQLite on every request.

The UI never keeps its own copy of the truth: every status it shows comes from a
snapshot computed here, and the live stream re-sends the snapshot whenever the
`fingerprint` of the relevant tables changes.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime
from urllib.parse import urlsplit

from .. import budget, decisions
from ..config import Config
from ..db import utcnow

OPEN = ("pending", "running", "escalated", "parked")


def _age_s(ts: str | None) -> int | None:
    if not ts:
        return None
    return int((utcnow() - datetime.fromisoformat(ts.replace("Z", "+00:00"))).total_seconds())


def task_label(type_: str, inp: dict) -> str:
    """A few words for a speech bubble / task row."""
    if type_ == "mission":
        return inp.get("mission", "")[:80]
    if "url" in inp:
        return f"{type_}: {urlsplit(inp['url']).netloc.removeprefix('www.')}"
    for k in ("query", "topic", "opportunity", "brief", "focus"):
        if inp.get(k):
            return f"{type_}: {str(inp[k])[:40]}"
    if inp.get("claims"):
        return f"{type_}: {len(inp['claims'])} claims"
    return type_


def fingerprint(conn: sqlite3.Connection) -> str:
    """Cheap digest of everything the office shows. Changes whenever the UI should refresh."""
    row = conn.execute("""SELECT
        (SELECT COALESCE(MAX(id),0)||'/'||COALESCE(MAX(claimed_at),'')||'/'||COALESCE(MAX(finished_at),'') FROM events),
        (SELECT COUNT(*) FROM events WHERE status IN ('pending','claimed')),
        (SELECT group_concat(id||':'||status||':'||COALESCE(current_task_id,''), ',') FROM agents),
        (SELECT COALESCE(MAX(updated_at),'')||'/'||COUNT(*) FROM tasks),
        (SELECT COUNT(*)||'/'||COALESCE(MAX(answered_at),'')||'/'||SUM(status='open') FROM decisions),
        (SELECT COALESCE(MAX(id),0) FROM reports),
        (SELECT COALESCE(MAX(id),0) FROM agent_log),
        (SELECT COUNT(*)||'/'||COALESCE(SUM(cost_micro),0) FROM ledger),
        (SELECT group_concat(key||'='||value) FROM settings),
        (SELECT COUNT(*)||'/'||COALESCE(SUM(status='open'),0) FROM todos),
        (SELECT COUNT(*)||'/'||SUM(digest != '') FROM todo_evidence)""").fetchone()
    return hashlib.sha1(json.dumps(list(row)).encode()).hexdigest()[:16]


# ---- snapshot ---------------------------------------------------------------------------

def _agents(conn: sqlite3.Connection, cfg: Config, n_open_decisions: int) -> list[dict]:
    active = {d.key: d.active for d in cfg.departments}
    rows = conn.execute("""
        SELECT a.*, d.key dept, t.type t_type, t.status t_status, t.tier t_tier, t.input_json t_input,
               t.updated_at t_updated
        FROM agents a JOIN departments d ON d.id=a.department_id
        LEFT JOIN tasks t ON t.id=a.current_task_id
        ORDER BY d.id, CASE a.role WHEN 'ceo' THEN 0 WHEN 'lead' THEN 1 ELSE 2 END, a.id""").fetchall()
    out = []
    for r in rows:
        status = r["status"]
        if not active.get(r["dept"], True):
            status = "asleep"  # dormant department
        elif r["t_status"] == "escalated":
            status = "escalated"
        bubble = ""
        if status == "working":
            if r["t_type"]:
                inp = json.loads(r["t_input"] or "{}")
                bubble = f"mission #{r['current_task_id']}" if r["t_type"] == "mission" else task_label(r["t_type"], inp)
                if r["t_tier"] and r["t_type"] != "mission":
                    bubble += f" ({r['t_tier']})"
            else:
                bubble = "thinking…"
        elif status == "waiting_owner":
            bubble = f"{n_open_decisions} decision{'s' if n_open_decisions != 1 else ''} for you"
        elif status == "escalated":
            bubble = f"escalated to {r['t_tier']}" if r["t_tier"] else "escalated"
        out.append({"id": r["id"], "name": r["name"], "title": r["title"] or r["role"], "role": r["role"],
                    "role_key": r["role_key"], "department": r["dept"], "status": status, "db_status": r["status"],
                    "current_task_id": r["current_task_id"], "bubble": bubble})
    return out


JOB_LABELS = {"ceo_daily_report": "Company report", "morning_brief": "Morning brief", "ceo_standup": "CEO stand-up"}


def _when(cfg: Config, t: datetime) -> str:
    local, today = t.astimezone(cfg.tz), utcnow().astimezone(cfg.tz).date()
    clock = local.strftime("%-I:%M%p").lower().replace(":00", "")
    if local.date() == today:
        return clock
    return ("tomorrow " if (local.date() - today).days == 1 else local.strftime("%a ")) + clock


def status_line(conn: sqlite3.Connection, cfg: Config, b: dict) -> dict:
    """One line for the top bar: why the office is quiet, what it's doing, or what happens next."""
    from croniter import croniter

    from .. import scheduler

    now = utcnow()
    nxt = []
    for job in scheduler.jobs(cfg):
        t = croniter(job.cron, now.astimezone(cfg.tz)).get_next(datetime)
        if job.event == "dept_report":
            d = cfg.department(job.payload.get("department", ""))
            label = f"{d.name if d else 'Department'} report"
        else:
            label = JOB_LABELS.get(job.event, job.name.replace("_", " ").capitalize())
        nxt.append((t, label))
    t, label = min(nxt) if nxt else (None, "")
    next_up = f"Next: {label} at {_when(cfg, t)}" if t else ""

    if b["kill_switch"]:
        return {"state": "paused", "text": "Paused: kill switch is on. No paid work until you turn it off."}
    cap = min(b["cap_usd"], b["ceiling_usd"]) if b.get("ceiling_usd") is not None else b["cap_usd"]
    if b["spent_usd"] >= cap - 0.05:
        why = "spend ceiling" if b.get("ceiling_usd") is not None and b["ceiling_usd"] < b["cap_usd"] else "monthly cap"
        return {"state": "paused", "text": f"Paused: {why} reached. Work resumes next month or when it's raised."}
    if b.get("pace_allowed_usd") is not None and b["spent_usd"] >= b["pace_allowed_usd"] - 0.05:
        return {"state": "paused", "text": f"Today's budget is used; work resumes tomorrow. {next_up}".strip()}
    running = conn.execute("SELECT COUNT(*) n FROM tasks WHERE type='mission' AND status IN ('pending','running','escalated')"
                           ).fetchone()["n"]
    busy = conn.execute("SELECT COUNT(*) n FROM events WHERE status='claimed'").fetchone()["n"]
    if running or busy:
        what = f"{running} mission{'s' if running != 1 else ''} in progress" if running else "Working"
        return {"state": "working", "text": f"{what}. {next_up}".strip()}
    return {"state": "idle", "text": f"Quiet. {next_up}".strip()}


def snapshot(conn: sqlite3.Connection, cfg: Config) -> dict:
    b = budget.summary(conn, cfg)
    open_dec = decisions.open_rows(conn)
    agents = _agents(conn, cfg, len(open_dec))
    month = b["month"]
    depts = []
    for d in cfg.departments:
        dept_id = conn.execute("SELECT id FROM departments WHERE key=?", (d.key,)).fetchone()["id"]
        counts = dict(conn.execute("SELECT status, COUNT(*) FROM tasks WHERE department_id=? AND type!='mission' "
                                   "AND status IN ('pending','running','escalated','parked') GROUP BY status",
                                   (dept_id,)).fetchall())
        missions = conn.execute("SELECT COUNT(*) n FROM tasks WHERE department_id=? AND type='mission' "
                                "AND status IN ('pending','running','escalated')", (dept_id,)).fetchone()["n"]
        line = b["lines"].get(f"lead.{d.key}", {"spent_usd": 0, "cap_usd": 0})
        depts.append({
            "key": d.key, "name": d.name, "active": d.active,
            "headcount": sum(1 for a in agents if a["department"] == d.key),
            "open_tasks": sum(counts.values()), "task_counts": counts, "open_missions": missions,
            "lead_line": line, "spent_month_usd": _dept_spend(conn, dept_id, d.key, month) / budget.MICRO,
        })
    latest = {}
    for kind in ("brief", "ceo"):
        r = conn.execute("SELECT id, period, summary, created_at FROM reports WHERE kind=? ORDER BY id DESC LIMIT 1",
                         (kind,)).fetchone()
        latest[kind] = dict(r) if r else None
    return {
        "company": cfg.company.get("name", "Agent Company"), "floor": 1,
        "mode": cfg.mode, "budget": b, "departments": depts, "agents": agents,
        "decisions": [_decision(r) for r in open_dec],
        "todos": [_todo(t) for t in decisions.open_todos(conn)],
        "desk": _desk_counts(conn),
        "status": status_line(conn, cfg, b),
        "latest": latest, "moments": _moments(conn), "version": fingerprint(conn),
        "generated_at": utcnow().isoformat(),
    }


def _dept_spend(conn, dept_id: int, key: str, month: str) -> int:
    return conn.execute("SELECT COALESCE(SUM(cost_micro),0) s FROM ledger WHERE month=? AND (line=? OR task_id IN "
                        "(SELECT id FROM tasks WHERE department_id=?))", (month, f"lead.{key}", dept_id)).fetchone()["s"]


def _decision(r: sqlite3.Row) -> dict:
    return {"id": r["id"], "question": r["question"], "context": r["context"], "options": decisions.options(r),
            "recommendation": r["recommendation"], "cost_risk": r["cost_risk"], "deadline": r["deadline"],
            "kind": r["kind"], "status": r["status"], "answer": r["answer"], "created_at": r["created_at"],
            "blocking": r["blocking"] or "",
            "age_s": _age_s(r["created_at"]), "vault_path": r["vault_path"]}


def _todo(t: sqlite3.Row, conn: sqlite3.Connection | None = None) -> dict:
    ev = decisions.evidence_for(conn, t["id"]) if conn is not None else []
    return {"id": t["id"], "title": decisions.todo_title(t), "details": t["text"], "blocking": t["blocking"] or "",
            "decision_id": t["decision_id"], "created_at": t["created_at"], "age_s": _age_s(t["created_at"]),
            "status": t["status"], "done_at": t["done_at"],
            "evidence": [{"id": e["id"], "text": e["text"], "screenshots": len(json.loads(e["files_json"] or "[]")),
                          "note_path": e["note_path"], "read": bool(e["digest"]), "created_at": e["created_at"]}
                         for e in ev]}


def _desk_counts(conn) -> dict:
    d = decisions.open_rows(conn)
    t = decisions.open_todos(conn)
    return {"blocking": sum(1 for r in d if r["blocking"]) + sum(1 for r in t if r["blocking"]),
            "decisions": len(d), "todos": len(t)}


def desk(conn: sqlite3.Connection) -> dict:
    """Everything waiting on the owner, with whatever is holding up the company first (oldest first)."""
    decs = [_decision(r) for r in decisions.open_rows(conn)]
    todos = [_todo(t, conn) for t in decisions.open_todos(conn)]
    blocking = sorted([{"type": "decision", **d} for d in decs if d["blocking"]] +
                      [{"type": "todo", **t} for t in todos if t["blocking"]], key=lambda x: x["created_at"])
    return {"key": "owner", "name": "Your desk", "kind": "owner", "blocking": blocking,
            "decisions": [d for d in decs if not d["blocking"]], "todos": [t for t in todos if not t["blocking"]],
            "done": [_todo(t, conn) for t in decisions.recent_done_todos(conn)]}


def _moments(conn) -> list[dict]:
    """Recent hand-offs the office animates: a worker walks to its lead when a tier fails
    (escalation) and a lead walks to the CEO when it asks a question."""
    out = []
    for r in conn.execute("""SELECT ta.id, ta.tier, ta.failure_reason, ta.created_at, t.agent_id, d.key dept
                             FROM task_attempts ta JOIN tasks t ON t.id=ta.task_id
                             JOIN departments d ON d.id=t.department_id
                             WHERE ta.ok=0 AND t.agent_id IS NOT NULL ORDER BY ta.id DESC LIMIT 10"""):
        out.append({"key": f"esc:{r['id']}", "kind": "escalation", "agent_id": r["agent_id"], "department": r["dept"],
                    "to": "lead", "note": f"{r['tier']} failed", "at": r["created_at"]})
    for r in conn.execute("SELECT id, payload_json, created_at FROM events WHERE type='lead_question' "
                          "ORDER BY id DESC LIMIT 5"):
        p = json.loads(r["payload_json"])
        out.append({"key": f"q:{r['id']}", "kind": "question", "department": p.get("department"), "to": "ceo",
                    "note": "question for the CEO", "at": r["created_at"]})
    return sorted(out, key=lambda m: m["at"])


# ---- room detail ------------------------------------------------------------------------

def _tasks(conn, dept_id: int) -> list[dict]:
    rows = conn.execute("""
        SELECT t.*, a.name agent_name, a.title agent_title FROM tasks t LEFT JOIN agents a ON a.id=t.agent_id
        WHERE t.department_id=? AND (t.status IN ('pending','running','escalated','parked')
              OR t.id IN (SELECT id FROM tasks WHERE department_id=? ORDER BY updated_at DESC LIMIT 25))
        ORDER BY CASE WHEN t.status IN ('pending','running','escalated','parked') THEN 0 ELSE 1 END, t.updated_at DESC
        LIMIT 60""", (dept_id, dept_id)).fetchall()
    return [{"id": r["id"], "type": r["type"], "label": task_label(r["type"], json.loads(r["input_json"])),
             "parent_id": r["parent_id"], "agent": r["agent_name"] or ("lead" if r["type"] == "mission" else ""),
             "agent_title": r["agent_title"] or "", "tier": r["tier"], "status": r["status"],
             "attempts": r["attempts"], "age_s": _age_s(r["created_at"]), "updated_s": _age_s(r["updated_at"]),
             "note": r["progress_note"] or ""} for r in rows]


def _reports(conn, where: str = "", args: tuple = (), limit: int = 30) -> list[dict]:
    rows = conn.execute(f"""SELECT r.id, r.kind, r.period, r.summary, r.created_at, r.drafted_by_local, d.key dept,
                                   d.name dept_name
                            FROM reports r LEFT JOIN departments d ON d.id=r.department_id {where}
                            ORDER BY r.id DESC LIMIT ?""", (*args, limit)).fetchall()
    return [dict(r) for r in rows]


def _log(conn, agent_ids: list[int], limit: int = 12) -> list[dict]:
    if not agent_ids:
        return []
    q = ",".join("?" * len(agent_ids))
    rows = conn.execute(f"""SELECT l.created_at, l.trigger, l.summary, l.cost_micro, a.name FROM agent_log l
                            JOIN agents a ON a.id=l.agent_id WHERE l.agent_id IN ({q}) ORDER BY l.id DESC LIMIT ?""",
                        (*agent_ids, limit)).fetchall()
    return [{**dict(r), "cost_usd": r["cost_micro"] / budget.MICRO} for r in rows]


def room(conn: sqlite3.Connection, cfg: Config, key: str) -> dict | None:
    if key == "owner":
        return desk(conn)
    b = budget.summary(conn, cfg)
    if key == "ceo":
        ceo_ids = [r["id"] for r in conn.execute("SELECT a.id FROM agents a JOIN departments d ON d.id=a.department_id "
                                                 "WHERE d.key='ceo'")]
        return {"key": "ceo", "name": "CEO Office", "kind": "ceo",
                "briefs": _reports(conn, "WHERE r.kind='brief'", limit=14),
                "ceo_reports": _reports(conn, "WHERE r.kind='ceo'", limit=14),
                "desk": _desk_counts(conn),
                "log": _log(conn, ceo_ids), "budget": {k: b["lines"][k] for k in ("ceo", "brief") if k in b["lines"]}}
    if key == "boardroom":
        recent = conn.execute("SELECT * FROM decisions WHERE status!='open' ORDER BY id DESC LIMIT 20").fetchall()
        return {"key": "boardroom", "name": "Boardroom", "kind": "boardroom",
                "reports": _reports(conn, limit=50),
                "decisions": [_decision(r) for r in decisions.open_rows(conn)],
                "past_decisions": [_decision(r) for r in recent], "budget": b}
    d = cfg.department(key)
    if d is None:
        return None
    dept_id = conn.execute("SELECT id FROM departments WHERE key=?", (key,)).fetchone()["id"]
    agent_ids = [r["id"] for r in conn.execute("SELECT id FROM agents WHERE department_id=?", (dept_id,))]
    line = b["lines"].get(f"lead.{key}", {"spent_usd": 0, "cap_usd": 0})
    extra = {}
    if key == "shop":
        from ..shop_dashboard import dashboard
        extra["designs"] = dashboard(conn, cfg)
    return {**extra, "key": key, "name": d.name, "kind": "department", "active": d.active,
            "lead": d.lead.model_dump() if d.lead else None, "tasks": _tasks(conn, dept_id),
            "reports": _reports(conn, "WHERE r.kind='dept' AND d.key=?", (key,)),
            "log": _log(conn, agent_ids),
            "budget": {"lead_line": {**line, "left_usd": line["cap_usd"] - line["spent_usd"]},
                       "spent_month_usd": _dept_spend(conn, dept_id, key, b["month"]) / budget.MICRO,
                       "workers_line": b["lines"].get("workers")}}
