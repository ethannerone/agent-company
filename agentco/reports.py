"""Department reports, the CEO daily report and the morning brief.

Each is one model call that returns structured JSON; code renders the note, adds what code
already knows (spend, decisions, dates), checks every cited URL against pages the team really
fetched, and writes the note to the vault. Notes are dated and never overwritten.

- dept_report {department, scheduled_for?}   lead writes it (line lead.<dept>; batched in live mode)
- ceo_daily_report {scheduled_for?}          CEO writes it (line ceo; batched); waits for dept batches
- morning_brief {scheduled_for?}             CEO writes it (line brief, spills into ceo; never batched).
                                             Never silent: falls back to a local draft, then plain code.
                                             Pushed to the phone once written.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta

from pydantic import BaseModel, Field

from . import budget, decisions, deferred, events, prompts, vault
from .agents import context as cx
from .agents import lead as lead_agent
from .db import utcnow
from .tasks import store
from .tools import sources

log = logging.getLogger("agentco.reports")

from . import shop_stats  # noqa: E402

TBD = "[TBD: no evidence]"


class Finding(BaseModel):
    claim: str
    source: str = Field(description=f"Source URL taken from the material below, or '{TBD}'.")


class DeptReportOut(BaseModel):
    summary: str = Field(description="Two or three sentences: the lead's own view of the period (opinion).")
    done: list[str] = Field(description="What the department did this period.")
    findings: list[Finding] = Field(description="Factual findings, each with its source URL.")
    next: list[str]
    blockers: list[str]


class CeoReportOut(BaseModel):
    summary: str = Field(description="Two to four sentences: the CEO's synthesis (opinion).")
    highlights: list[Finding] = Field(description="The most important findings, each with its source URL.")
    priorities_tomorrow: list[str]
    risks: list[str]


class BriefOut(BaseModel):
    headline: str = Field(description="One sentence: the single most important thing this morning.")
    top_items: list[str] = Field(description="At most five short items the owner should know.")
    urgent: list[str] = Field(description="Only things that need the owner today; usually empty.")


# ---- shared helpers -----------------------------------------------------------------

def period_date(cfg, ev: events.Event) -> str:
    """The report's date in the company timezone: the scheduled fire time if any, else now."""
    s = ev.payload.get("scheduled_for")
    t = datetime.fromisoformat(s) if s else utcnow()
    return t.astimezone(cfg.tz).strftime("%Y-%m-%d")


def _long_date(date: str) -> str:
    d = datetime.strptime(date, "%Y-%m-%d")
    return f"{d.strftime('%A')} {d.day} {d.strftime('%B %Y')}"


def _last_report_at(conn: sqlite3.Connection, kind: str, department_id: int | None = None) -> str:
    q, args = "SELECT MAX(created_at) t FROM reports WHERE kind=?", [kind]
    if department_id is not None:
        q += " AND department_id=?"
        args.append(department_id)
    return conn.execute(q, args).fetchone()["t"] or ""


def _note_written(conn, kind: str, ref: str) -> bool:
    return conn.execute("SELECT 1 FROM vault_notes WHERE kind=? AND ref=?", (kind, ref)).fetchone() is not None


def _ref(ev: events.Event, prefix: str = "") -> str:
    return f"{prefix}{ev.payload.get('scheduled_for') or f'event-{ev.id}'}"


def _fetched_urls_for_dept(conn, department_id: int) -> set[str]:
    out = set()
    for r in conn.execute(
        "SELECT DISTINCT s.url, s.final_url FROM sources s JOIN task_sources ts ON ts.source_id=s.id "
        "JOIN tasks t ON t.id=ts.task_id WHERE t.department_id=?", (department_id,)):
        out.add(r["url"])
        if r["final_url"]:
            out.add(r["final_url"])
    return out


def _all_fetched_urls(conn) -> set[str]:
    out = set()
    for r in conn.execute("SELECT url, final_url FROM sources"):
        out.add(r["url"])
        if r["final_url"]:
            out.add(r["final_url"])
    return out


def _cite_list(srcs, limit: int = 60) -> str:
    """Fetched pages for a report prompt, searches first (one Etsy search backs a whole niche's figures)."""
    rows = sorted(srcs, key=lambda r: "search" not in (r["title"] or "").lower())
    lines = [f"- {r['title'] or ''} {r['url']}" for r in rows[:limit]]
    if len(rows) > limit:
        lines.append(f"- ...and {len(rows) - limit} more pages")
    return "\n".join(lines)


def _check_findings(findings: list[dict], allowed: set[str]) -> list[str]:
    """Render findings; a URL the team never fetched is replaced by TBD (citation check)."""
    lines = []
    for f in findings:
        claim, src = f["claim"].strip(), f["source"].strip()
        if not claim:
            continue
        if src and src != TBD and sources.norm_url(src) in allowed:
            lines.append(f"- {claim} ([source]({src}))")
        elif src and src != TBD:
            lines.append(f"- {claim} {TBD} *(cited a page the team never fetched; removed)*")
        else:
            lines.append(f"- {claim} {TBD}")
    return lines


def _bullets(items: list[str], empty: str = "(none)") -> str:
    items = [i.strip() for i in items if i and i.strip()]
    return "\n".join(f"- {i}" for i in items) if items else empty


def _banner(meta: dict) -> str:
    if meta.get("drafted_by_local"):
        return f"> Drafted by the local model: {meta.get('fallback_reason', '')}. Treat it as a rough draft.\n\n"
    if meta.get("fallback_reason"):
        return f"> Plain-code version (no model): {meta['fallback_reason']}.\n\n"
    return ""


def _record(conn, kind: str, department_id: int, period: str, path: str, meta: dict, summary: str) -> None:
    conn.execute("INSERT INTO reports(kind, department_id, period, vault_path, drafted_by_local, summary) "
                 "VALUES (?,?,?,?,?,?)", (kind, department_id, period, path,
                                          int(bool(meta.get("drafted_by_local") or meta.get("fallback_reason"))),
                                          cx.clip(summary, 500)))


def _spend_since(conn, since: str, department_id: int | None = None, line: str | None = None) -> int:
    if department_id is None:
        return conn.execute("SELECT COALESCE(SUM(cost_micro),0) s FROM ledger WHERE at > ?", (since,)).fetchone()["s"]
    return conn.execute(
        "SELECT COALESCE(SUM(cost_micro),0) s FROM ledger WHERE at > ? AND (line=? OR task_id IN "
        "(SELECT id FROM tasks WHERE department_id=?))", (since, line, department_id)).fetchone()["s"]


def _budget_md(conn, cfg) -> str:
    s = budget.summary(conn, cfg)
    rows = "\n".join(f"| {k} | ${v['spent_usd']:.2f} | ${v['cap_usd']:.2f} |" for k, v in s["lines"].items())
    return (f"${s['spent_usd']:.2f} of ${s['cap_usd']:.0f} spent in {s['month']} (mode: {s['mode']}"
            f"{', kill switch ON' if s['kill_switch'] else ''}).\n\n| Line | Spent | Cap |\n|---|---|---|\n{rows}")


# ---- department report --------------------------------------------------------------

def on_dept_report(ctx, ev: events.Event) -> None:
    conn, cfg = ctx.conn, ctx.cfg
    dept = ev.payload["department"]
    d = cfg.department(dept)
    if d is None or not d.active:
        log.info("dept_report for %s skipped (inactive or unknown)", dept)
        return
    ref = _ref(ev, f"{dept}:")
    if _note_written(conn, "dept_report", ref):
        return
    dept_id = store.dept_id(conn, dept)
    agent = cx.agent_id(conn, dept, "lead")
    since = _last_report_at(conn, "dept", dept_id)
    missions = conn.execute("SELECT * FROM tasks WHERE type='mission' AND department_id=? AND updated_at > ? "
                            "ORDER BY id", (dept_id, since)).fetchall()
    tasks = conn.execute("SELECT * FROM tasks WHERE parent_id IS NOT NULL AND department_id=? AND updated_at > ? "
                         "ORDER BY id", (dept_id, since)).fetchall()
    if not missions and not tasks:
        cx.log(conn, agent, ev.id, "dept_report", "No activity since the last report; nothing written.")
        return

    date = period_date(cfg, ev)
    spend = _spend_since(conn, since, dept_id, f"lead.{dept}")
    m_lines = []
    for m in missions:
        out = json.loads(m["output_json"]) if m["output_json"] else {}
        text = json.loads(m["input_json"]).get("mission", "")
        line = f"- mission #{m['id']} [{m['status']}]: {cx.clip(text, 300)}"
        line += f"\n  Report: {cx.clip(out['report'], 2500)}" if out.get("report") else \
            f"\n  Progress: {cx.clip(m['progress_note'] or '', 300)}"
        m_lines.append(line)
    counts: dict[str, int] = {}
    for t in tasks:
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    problems = [f"- task #{t['id']} {t['type']} [{t['status']}]: {cx.clip(t['progress_note'] or '', 200)}"
                for t in tasks if t["status"] in ("exhausted", "parked", "failed")]
    srcs = conn.execute(
        "SELECT DISTINCT s.url, s.title FROM sources s JOIN task_sources ts ON ts.source_id=s.id "
        "JOIN tasks t ON t.id=ts.task_id WHERE t.department_id=? AND t.updated_at > ?", (dept_id, since)).fetchall()

    user = cx.assemble([
        ("Task", f"Write the {d.name} department report for {date}. Cover what was done, findings with sources, "
                 "what's next, and blockers. Every finding needs a source URL from the material below or "
                 f"'{TBD}'. Keep your opinion in the summary, not in findings. Spend is added by code."),
        # Newer than the missions below: where they differ, the owner's word and the live shop win.
        ("The owner's standing direction (latest first; newer than the missions below)", _owner_now(conn)),
        *([("Our Etsy shop (live)", _shop_now(conn, cfg))] if dept == "shop" else []),
        # Before the missions: assemble() trims from the end, and on 2026-12-02 sixteen mission reports filled
        # the context, so the page list was cut and every Etsy finding came out uncited.
        ("Pages the team fetched this period (cite these)", _cite_list(srcs)),
        ("Problems", "\n".join(problems[:30])),
        ("Worker tasks this period", ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) or "none"),
        ("Missions active this period", "\n".join(m_lines)),
    ], cfg.agents.context_chars)
    state = {"dept": dept, "date": date, "ref": ref, "spend_micro": spend, "event_id": ev.id,
             "missions": [m["id"] for m in missions], "problems": problems, "counts": counts}
    call = deferred.Call(cfg.agents.lead_tier, lead_agent._system(cfg, dept), user, f"lead.{dept}",
                         cfg.reports.max_tokens)
    cx.set_status(conn, agent, "working")
    try:
        deferred.generate(ctx, "dept_report", call, state, batch=True)
    finally:
        cx.set_status(conn, agent, "idle")


def _finish_dept(ctx, state: dict, data: DeptReportOut | None, meta: dict) -> None:
    conn, cfg = ctx.conn, ctx.cfg
    dept, date = state["dept"], state["date"]
    d = cfg.department(dept)
    dept_id = store.dept_id(conn, dept)
    if data is None:  # plain-code version
        ms = [store.get(conn, mid) for mid in state["missions"]]
        data = DeptReportOut(
            summary="No model summary available.",
            done=[f"Mission #{m.id} [{m.status}]: {cx.clip(m.input.get('mission', ''), 200)}" for m in ms],
            findings=[], next=[f"Continue mission #{m.id}" for m in ms if m.status != "done"],
            blockers=[p.lstrip("- ") for p in state["problems"]])
    findings = _check_findings([f.model_dump() for f in data.findings], _fetched_urls_for_dept(conn, dept_id))
    cap = budget.line_cap_micro(conn, cfg, f"lead.{dept}", budget.month_key(cfg)) / budget.MICRO
    line_spent = budget.spent_micro(conn, budget.month_key(cfg), f"lead.{dept}") / budget.MICRO
    body = (f"# {d.name} report: {_long_date(date)}\n\n{_banner(meta)}"
            f"## Summary (lead's view)\n{data.summary}\n\n"
            f"## What was done\n{_bullets(data.done)}\n\n"
            f"## Findings (evidence)\n{chr(10).join(findings) or '(none this period)'}\n\n"
            f"## What's next\n{_bullets(data.next)}\n\n"
            f"## Blockers\n{_bullets(data.blockers)}\n\n"
            f"## Spend this period\n- ${state['spend_micro'] / budget.MICRO:.4f} on this department's work "
            f"(lead, workers, search)\n- lead.{dept} line: ${line_spent:.2f} of ${cap:.2f} this month\n"
            f"- Tasks: {', '.join(f'{k} {v}' for k, v in sorted(state['counts'].items())) or 'none'}\n")
    fm = {"type": "dept_report", "department": dept, "date": date, "missions": state["missions"],
          "drafted_by_local": bool(meta.get("drafted_by_local")), "plain_fallback": bool(meta.get("fallback_reason"))
          and not meta.get("drafted_by_local"), "model": meta.get("model", ""),
          "cost_usd": round(meta.get("cost_micro", 0) / budget.MICRO, 4)}
    path, created = vault.write_once(conn, cfg, "dept_report", state["ref"], vault.dept_folder(cfg, dept),
                                     f"{date} {d.name} report", fm, body)
    if created:
        _record(conn, "dept", dept_id, date, path, meta, data.summary)
        cx.log(conn, cx.agent_id(conn, dept, "lead"), state.get("event_id"), "dept_report",
               f"Wrote the {d.name} report: {cx.clip(data.summary, 200)}", {"path": path, **meta},
               meta.get("model"), meta.get("cost_micro", 0))


# ---- CEO daily report ---------------------------------------------------------------

def _owner_now(conn) -> str:
    from .agents.ceo import _owner_guidance
    return _owner_guidance(conn, 5)


def _shop_now(conn, cfg) -> str:
    from .agents.ceo import _shop
    return _shop(conn, cfg)


def _missions_since(conn, since: str) -> str:
    rows = conn.execute("SELECT id, output_json FROM tasks WHERE type='mission' AND status='done' AND updated_at > ? "
                        "ORDER BY id", (since,)).fetchall()
    return "\n".join(f"- #{r['id']}: {cx.clip(json.loads(r['output_json'] or '{}').get('report', ''), 600)}"
                     for r in rows) or "None."


def on_ceo_daily_report(ctx, ev: events.Event) -> None:
    conn, cfg = ctx.conn, ctx.cfg
    ref = _ref(ev)
    if _note_written(conn, "ceo_report", ref):
        return
    pending = conn.execute("SELECT COUNT(*) n FROM batches WHERE purpose='dept_report' "
                           "AND status IN ('submitting','submitted')").fetchone()["n"]
    waited = ev.payload.get("waited_min", 0)
    if pending and waited < cfg.reports.ceo_waits_for_dept_minutes:
        events.enqueue(conn, "ceo_daily_report", {**ev.payload, "waited_min": waited + 10},
                       due_at=utcnow() + timedelta(minutes=10), dedupe_key=f"ceo_wait:{ref}:{waited + 10}")
        return
    agent = cx.agent_id(conn, "ceo", "ceo")
    since = _last_report_at(conn, "ceo")
    dept_reports = conn.execute("SELECT r.*, d.name dname FROM reports r JOIN departments d ON d.id=r.department_id "
                                "WHERE r.kind='dept' AND r.created_at > ? ORDER BY r.id", (since,)).fetchall()
    closed = conn.execute("SELECT id FROM tasks WHERE type='mission' AND status='done' AND updated_at > ?",
                          (since,)).fetchall()
    if not dept_reports and not closed:
        cx.log(conn, agent, ev.id, "ceo_daily_report", "Nothing new since the last company report; nothing written.")
        return
    date = period_date(cfg, ev)
    bodies = []
    for r in dept_reports:
        try:
            _, body = vault.read(cfg, r["vault_path"])
        except (FileNotFoundError, ValueError):
            body = r["summary"] or ""
        bodies.append(f"### {r['dname']} ({r['period']})\n{cx.clip(body, 5000)}")
    from .agents.ceo import _owner_guidance, _shop
    user = cx.assemble([
        ("Task", f"Write the company daily report for {date}: a synthesis across departments, priorities for "
                 f"tomorrow, and risks. Every highlight needs a source URL from the reports below or '{TBD}'. "
                 "Keep your opinion in the summary. Spend vs budget is added by code. The owner's standing "
                 "direction and our shop's live state are newer than the department reports: where they differ, "
                 "they win, so don't plan work the owner has already done or decided."),
        # The 2026-12-01 report saw only dept reports, so it said "nothing posted" and planned a launch pack
        # and a shop opening the owner had already finished.
        ("The owner's standing direction (latest first)", _owner_guidance(conn)),
        ("Our Etsy shop (live)", _shop(conn, cfg)),
        ("Department reports", "\n\n".join(bodies)),
        ("Missions closed since the last company report", cx.missions(conn, "= 'done'", limit=10)),
        ("Open missions", cx.missions(conn, "IN ('pending','running','escalated')")),
        ("Open owner decisions", cx.open_decisions(conn)),
        ("Budget", cx.budget_line(conn, cfg)),
    ], cfg.agents.context_chars)
    state = {"date": date, "ref": ref, "event_id": ev.id, "spend_micro": _spend_since(conn, since),
             "dept_reports": [r["vault_path"] for r in dept_reports]}
    call = deferred.Call("opus", prompts.charter("ceo"), user, "ceo", cfg.reports.max_tokens)
    cx.set_status(conn, agent, "working")
    try:
        deferred.generate(ctx, "ceo_report", call, state, batch=True)
    finally:
        _ceo_rest(conn, agent)


def _finish_ceo(ctx, state: dict, data: CeoReportOut | None, meta: dict) -> None:
    conn, cfg = ctx.conn, ctx.cfg
    date = state["date"]
    if data is None:
        data = CeoReportOut(summary="No model synthesis available; see the department reports linked below.",
                            highlights=[], priorities_tomorrow=[], risks=[])
    highlights = _check_findings([f.model_dump() for f in data.highlights], _all_fetched_urls(conn))
    links = "\n".join(f"- {vault.wikilink(p)}" for p in state["dept_reports"]) or "(none)"
    body = (f"# Company report: {_long_date(date)}\n\n{_banner(meta)}"
            f"## Summary (CEO's view)\n{data.summary}\n\n"
            f"## Highlights (evidence)\n{chr(10).join(highlights) or '(none)'}\n\n"
            f"## Priorities for tomorrow\n{_bullets(data.priorities_tomorrow)}\n\n"
            f"## Risks\n{_bullets(data.risks)}\n\n"
            f"## Spend vs budget\nSince the last company report: ${state['spend_micro'] / budget.MICRO:.4f}\n\n"
            f"{_budget_md(conn, cfg)}\n\n## Department reports\n{links}\n")
    fm = {"type": "ceo_report", "date": date, "drafted_by_local": bool(meta.get("drafted_by_local")),
          "plain_fallback": bool(meta.get("fallback_reason")) and not meta.get("drafted_by_local"),
          "model": meta.get("model", ""), "cost_usd": round(meta.get("cost_micro", 0) / budget.MICRO, 4)}
    path, created = vault.write_once(conn, cfg, "ceo_report", state["ref"], f"{vault.REPORTS}/CEO",
                                     f"{date} Company report", fm, body)
    if created:
        _record(conn, "ceo", store.dept_id(conn, "ceo"), date, path, meta, data.summary)
        cx.log(conn, cx.agent_id(conn, "ceo", "ceo"), state.get("event_id"), "ceo_daily_report",
               f"Wrote the company report: {cx.clip(data.summary, 200)}", {"path": path, **meta},
               meta.get("model"), meta.get("cost_micro", 0))


# ---- morning brief ------------------------------------------------------------------

def on_morning_brief(ctx, ev: events.Event) -> None:
    conn, cfg = ctx.conn, ctx.cfg
    date = period_date(cfg, ev)
    if _note_written(conn, "brief", date):
        return
    try:
        shop_stats.snapshot(conn, cfg, (getattr(ctx, "tools", None) or {}).get("etsy"))
    except Exception:
        log.exception("shop snapshot failed")   # never blocks the brief
    agent = cx.agent_id(conn, "ceo", "ceo")
    since = _last_report_at(conn, "brief")
    # 12-06: a company report the local model drafted (pace park) is unreliable; the brief must not repeat it.
    latest = conn.execute("SELECT * FROM reports WHERE kind='ceo' AND created_at > ? AND drafted_by_local=0 "
                          "ORDER BY id DESC LIMIT 1", (since,)).fetchone()
    urgent = _urgent_signals(conn, since)
    state = {"date": date, "event_id": ev.id, "urgent": urgent,
             "ceo_report": latest["vault_path"] if latest else None}
    if latest is None and not urgent:
        # Nothing new to synthesize: the plain brief (decisions, to-dos, budget) costs nothing.
        _finish_brief(ctx, state, None, {"quiet": True})
        return
    report = ""
    if latest:
        try:
            report = vault.read(cfg, latest["vault_path"])[1]
        except (FileNotFoundError, ValueError):
            report = latest["summary"] or ""
    user = cx.assemble([
        ("Task", f"Write the morning brief for {date}. It is short: a headline, at most five top items, and "
                 "anything urgent. Decisions waiting on the owner, to-dos and budget are listed by code below "
                 "your text, so don't repeat them. No new facts beyond the material here. The company report "
                 "was written last night; the owner's direction, the live shop and the missions finished since are "
                 "newer and win where they differ."),
        ("Urgent signals (from code)", "\n".join(f"- {u}" for u in urgent)),
        # 2026-12-02: the brief only saw last night's company report, so it said "nothing posted" about a live
        # shop and missed the 3 missions that finished after the report.
        ("The owner's standing direction (latest first)", _owner_now(conn)),
        ("Our Etsy shop (live)", _shop_now(conn, cfg)),
        ("Missions finished since the company report", _missions_since(conn, latest["created_at"] if latest else since)),
        ("Latest company report", cx.clip(report, 8000)),
        ("Open owner decisions", cx.open_decisions(conn)),
        ("Budget", cx.budget_line(conn, cfg)),
    ], cfg.agents.context_chars)
    call = deferred.Call("opus", prompts.charter("ceo"), user, "brief", min(cfg.reports.max_tokens, 3000))
    cx.set_status(conn, agent, "working")
    try:
        deferred.generate(ctx, "brief", call, state, batch=False, never_raise=True)
    finally:
        _ceo_rest(conn, agent)


def _urgent_signals(conn, since: str) -> list[str]:
    out = []
    for r in conn.execute("SELECT type, last_error FROM events WHERE status='failed' AND finished_at > ?", (since,)):
        out.append(f"Event {r['type']} failed: {cx.clip(r['last_error'] or '', 150)}")
    for r in conn.execute("SELECT id, type, progress_note FROM tasks WHERE status='parked'"):
        out.append(f"Task #{r['id']} ({r['type']}) is parked: {cx.clip(r['progress_note'] or '', 150)}")
    paced = conn.execute("SELECT COUNT(*) n FROM events WHERE type='budget_parked' AND created_at > ? "
                         "AND payload_json LIKE '%daily pace%'", (since,)).fetchone()["n"]
    if paced:
        out.append(f"Budget pacing paused {paced} item(s) to keep spend on track for the month; they resume daily.")
    for r in conn.execute("SELECT payload_json FROM events WHERE type='budget_threshold' AND created_at > ?", (since,)):
        p = json.loads(r["payload_json"])
        out.append(f"Budget line {p['line']} passed {int(p['threshold'] * 100)}% "
                   f"(${p['used_usd']:.2f} of ${p['cap_usd']:.2f})")
    if budget.kill_switch_on(conn):
        out.append("The kill switch is ON: no paid calls are being made.")
    return out[:15]


def _age_days(cfg, created_at: str) -> int:
    made = datetime.fromisoformat(created_at.replace("Z", "+00:00")).astimezone(cfg.tz).date()
    return (utcnow().astimezone(cfg.tz).date() - made).days


def _waiting(cfg, created_at: str) -> str:
    age = _age_days(cfg, created_at)
    return f" *(waiting {age} day{'s' if age != 1 else ''})*" if age >= 1 else ""


def _desk_md(conn, cfg) -> tuple[str, int, int]:
    """Owner's desk for the brief: blocking items first, then other decisions, then to-dos."""
    decs, todos = decisions.open_rows(conn), decisions.open_todos(conn)

    def dec_line(r):
        link = vault.wikilink(r["vault_path"], f"D{r['id']:04d}") if r["vault_path"] else f"#{r['id']}"
        rec = f" Recommended: {cx.clip(r['recommendation'], 150)}" if r["recommendation"] else ""
        deadline = f" **Deadline {r['deadline']}.**" if r["deadline"] else ""
        return f"- {link}: {r['question']}{rec}{deadline}{_waiting(cfg, r['created_at'])}"

    def todo_line(t):
        return f"- To-do #{t['id']}: **{decisions.todo_title(t)}**{_waiting(cfg, t['created_at'])}"

    blocking = sorted([(r["created_at"], dec_line(r) + f"\n  Holding up: {r['blocking']}") for r in decs if r["blocking"]] +
                      [(t["created_at"], todo_line(t) + f"\n  Holding up: {t['blocking']}") for t in todos if t["blocking"]])
    other_d = [dec_line(r) for r in decs if not r["blocking"]]
    other_t = [todo_line(t) for t in todos if not t["blocking"]]
    parts = [f"## Blocking the company ({len(blocking)})\n" + ("\n".join(b for _, b in blocking) or
                                                            "Nothing. The company isn't waiting on you."),
             f"## Other decisions ({len(other_d)})\n" + ("\n".join(other_d) or "None."),
             f"## Your to-dos ({len(other_t)})\n" + ("\n".join(other_t) or "None.")]
    return "\n\n".join(parts), len(blocking), len(decs)


def _finish_brief(ctx, state: dict, data: BriefOut | None, meta: dict) -> None:
    conn, cfg = ctx.conn, ctx.cfg
    date = state["date"]
    if data is None:
        open_m = conn.execute("SELECT id, status, input_json, progress_note FROM tasks WHERE type='mission' "
                              "AND status IN ('pending','running','escalated') ORDER BY id").fetchall()
        items = [f"Mission #{m['id']} [{m['status']}]: {cx.clip(json.loads(m['input_json']).get('mission', ''), 120)}"
                 + (f" ({cx.clip(m['progress_note'], 100)})" if m["progress_note"] else "") for m in open_m]
        headline = "Quiet night: nothing new since the last brief." if meta.get("quiet") else \
            "Plain brief: today's summary could not be written by a model."
        data = BriefOut(headline=headline, top_items=items[:5], urgent=state["urgent"])
    desk_md, n_block, n_dec = _desk_md(conn, cfg)
    report_link = f"\n\nLatest company report: {vault.wikilink(state['ceo_report'])}" if state.get("ceo_report") else ""
    body = (f"# Morning brief: {_long_date(date)}\n\n{_banner(meta)}**{data.headline}**\n\n"
            f"{desk_md}\n\n"
            f"## Top items\n{_bullets(data.top_items[:5])}\n\n"
            f"## Urgent\n{_bullets(data.urgent, 'Nothing urgent.')}\n\n"
            + (f"## Our Etsy shop\n{shop}\n\n" if (shop := shop_stats.summary(conn, cfg)) else "") +
            f"## Budget\n{_budget_md(conn, cfg)}{report_link}\n")
    fm = {"type": "brief", "date": date, "decisions_waiting": n_dec, "blocking": n_block,
          "drafted_by_local": bool(meta.get("drafted_by_local")),
          "plain_fallback": bool(meta.get("fallback_reason")) and not meta.get("drafted_by_local"),
          "model": meta.get("model", ""), "cost_usd": round(meta.get("cost_micro", 0) / budget.MICRO, 4)}
    path, created = vault.write_once(conn, cfg, "brief", date, vault.BRIEFS, f"{date} Morning brief", fm, body)
    if not created:
        return
    _record(conn, "brief", store.dept_id(conn, "ceo"), date, path, meta, data.headline)
    cx.log(conn, cx.agent_id(conn, "ceo", "ceo"), state.get("event_id"), "morning_brief",
           f"Morning brief: {cx.clip(data.headline, 200)}", {"path": path, **meta},
           meta.get("model"), meta.get("cost_micro", 0))
    notifier = (getattr(ctx, "tools", None) or {}).get("notify")
    if notifier is not None:
        msg = (f"{n_block} item{'s' if n_block != 1 else ''} blocking the company. " if n_block else "") + \
            f"{n_dec} decision{'s' if n_dec != 1 else ''} waiting on you."
        if data.urgent:
            msg += " Something needs you today."
        notifier.send(f"Morning brief {date}", msg, click=cfg.notify.click_url or vault.obsidian_uri(cfg, path),
                      tags="sunrise")


def _ceo_rest(conn, agent: int) -> None:
    """CEO shows 'waiting on owner' while decisions are open, else idle."""
    cx.set_status(conn, agent, "waiting_owner" if decisions.open_rows(conn) else "idle")


deferred.register("dept_report", DeptReportOut, _finish_dept)
deferred.register("ceo_report", CeoReportOut, _finish_ceo)
deferred.register("brief", BriefOut, _finish_brief)
