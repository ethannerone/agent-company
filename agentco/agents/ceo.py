"""CEO (Opus tier, reasoning only).

Events handled (each is one fresh wake):
  owner_direction {text}                       new direction from the owner
  mission_report {mission_id}                  a lead closed a mission
  lead_question {department, mission_id, questions}
  budget_threshold {line, threshold, ...}      a budget line crossed 75% / 100%
  owner_answered {decision_id}                 the owner answered a decision
  owner_evidence {todo_id, evidence_id}        the owner sent notes/screenshots for a to-do

The CEO can assign missions to active departments, raise decisions for the owner (SQLite +
a note in the vault's 03 Decisions/), and record owner to-dos. v1 takes no external
actions: an approval becomes a research mission or a to-do for the owner.
Reports and the morning brief are in agentco/reports.py.
"""
from __future__ import annotations

import json
import logging
import re
import threading

from pydantic import BaseModel, Field, field_validator, model_validator

from .. import decisions, events, prompts
from ..schemas import strict_schema
from ..tasks import store
from . import context as cx

log = logging.getLogger("agentco.ceo")


class Assignment(BaseModel):
    department: str = Field(description="Department key, e.g. 'research'.")
    mission: str = Field(description="One substantial question the department can answer, with any constraints.")
    follow_up_of: int = Field(default=0, description="Mission id this builds on, or 0 for a new line of work.")


BLOCKING = ("What company work is waiting on this, in one short sentence (e.g. 'Finance can't model costs until "
            "you pick an image tool'). Empty string if nothing waits.")


class DecisionDraft(BaseModel):
    question: str
    context: str
    options: list[str]
    recommendation: str
    cost_risk: str
    blocking: str = Field(default="", description=BLOCKING)


class TodoDraft(BaseModel):
    title: str = Field(description="Under 10 words, starting with a verb, e.g. 'Browse Etsy best-sellers for mugs'.")
    details: str = Field(description="What to do and what to send back. Short and complete on its own.")
    blocking: str = Field(default="", description=BLOCKING)

    @model_validator(mode="before")
    @classmethod
    def _fill_missing(cls, v):
        """One missing field shouldn't throw away a whole (paid) CEO wake: derive what's missing."""
        if isinstance(v, dict):
            v = dict(v)
            details, title = (v.get("details") or "").strip(), (v.get("title") or "").strip()
            if not title and details:
                v["title"] = details.split(". ")[0][:80]
            if not details and title:
                v["details"] = title
            v.setdefault("blocking", "")
        return v


class CeoOutput(BaseModel):
    assignments: list[Assignment]
    decisions: list[DecisionDraft]
    owner_todos: list[TodoDraft] = Field(default_factory=list,
                                         description="Concrete things only the owner can do (usually empty). Each "
                                                     "stands alone: to change a to-do, retire it and add one complete "
                                                     "replacement, never an 'update to #N'.")
    retire_todos: list[int] = Field(default_factory=list,
                                    description="Ids of open owner to-dos that are replaced, done, or no longer needed.")
    note: str = Field(description="One or two sentences: what you decided and why.")
    evidence_digest: str = Field(default="", description=(
        "Only when the owner sent to-do evidence: a faithful plain-text record of everything it shows that "
        "matters (listing titles, prices, ratings, review counts, badges, shop names, counts), figures exactly "
        "as shown, no inference. The company keeps this record; the screenshots are not shown again. "
        "Otherwise empty."))


    @field_validator("owner_todos", mode="before")
    @classmethod
    def _plain_strings(cls, v):  # tolerate bare strings (older scripted replies, small local models)
        return [{"title": x[:80], "details": x} if isinstance(x, str) else x for x in (v or [])]


SCHEMA = strict_schema(CeoOutput)


def _shop(conn, cfg) -> str:
    from .. import shop_stats
    s = shop_stats.summary(conn, cfg)
    # 2026-12-02: with only listing counts shown, the CEO asked the owner to approve "launching" a shop that
    # was already live.
    return ("OPEN and live on Etsy: the owner opened it and posts each approved design. Never ask the owner whether "
            "to launch or open a shop.\n" + s) if s else "Not open yet."


def _refresh_shop(ctx) -> None:
    """Re-read our Etsy shop (and Printify costs) at each stand-up, not only at the morning brief, so the CEO and
    the stand-up note never work from a day-old picture. Free, read-only; a failure never blocks the stand-up."""
    from .. import shop_stats
    try:
        shop_stats.snapshot(ctx.conn, ctx.cfg, (getattr(ctx, "tools", None) or {}).get("etsy"))
    except Exception:
        log.exception("shop refresh at stand-up failed")


def company_state(conn, cfg) -> str:
    """Where everything stands right now, built from the database: what every agent should treat as current."""
    todos = "\n".join(f"- #{t['id']} {decisions.todo_title(t)}" for t in decisions.open_todos(conn)) or "None."
    missions = cx.missions(conn, "IN ('pending','running','escalated')") or "None."
    return (f"### Our Etsy shop\n{_shop(conn, cfg)}\n\n"
            f"### The owner's standing direction (latest first)\n{_owner_guidance(conn) or 'None.'}\n\n"
            f"### Open owner decisions\n{cx.open_decisions(conn) or 'None.'}\n\n"
            f"### Owner to-dos\n{todos}\n\n"
            f"### Open missions\n{missions}\n")


def _worker_tools(cfg) -> str:
    """Each available task type and the active departments that can run it: a mission only gets done by a
    department whose team has the task types it needs (#647: pricing research sent to Finance, which can't search)."""
    from ..tasks.catalog import CATALOG
    active = {d.key for d in cfg.departments if d.active}
    out = []
    for t in CATALOG.values():
        if t.available is not None and not t.available():
            continue
        depts = sorted({r.department for r in cfg.roles if t.name in r.task_types and r.department in active})
        out.append(f"- {t.name} ({', '.join(depts) or 'no active department'}): {t.description}")
    return "\n".join(out)


def _describe(conn, ev: events.Event) -> str:
    p = ev.payload
    if ev.type == "ceo_standup":
        return ("Scheduled stand-up. First review the missions that finished since your last stand-up (below): "
                "what did we learn, what still blocks a recommendation to the owner, and do any lead questions need "
                "an answer? Then, using the owner's standing direction, start the next most useful mission(s). Make "
                "each one substantial (a real question worth a few dozen worker tasks), not a single fact; don't "
                "chase details that wouldn't change a decision. Use follow_up_of when a mission builds on a finished "
                "one. If nothing is worth the money right now, start nothing and say why. The owner's standing "
                "direction overrides older mission reports: never re-raise a question, to-do or decision it "
                "already settles, even if a report still lists it as open.")
    if ev.type == "owner_direction":
        return f"The owner says:\n{p.get('text', '')}"
    if ev.type == "mission_report":
        m = store.get(conn, p["mission_id"])
        dept = store.dept_key(conn, m.department_id)
        qs = "".join(f"\n- {q}" for q in m.input.get("questions_for_ceo", []))
        return (f"The {dept} lead closed mission #{m.id}: {m.input.get('mission', '')}\n\n"
                f"Report:\n{(m.output or {}).get('report', '')}\n\n"
                + (f"The lead's open questions for you:{qs}\n\n" if qs else "") +
                "Decide: follow up with another mission, raise a decision for the owner, or simply note it.")
    if ev.type == "lead_question":
        qs = "\n".join(f"- {q}" for q in p.get("questions", []))
        return f"The {p.get('department')} lead asks (mission #{p.get('mission_id')}):\n{qs}"
    if ev.type == "owner_answered":
        d = decisions.get(conn, p["decision_id"])
        opts = "\n".join(f"{i}. {o}" for i, o in enumerate(decisions.options(d), 1)) or "(none)"
        return (f"The owner answered decision #{d['id']}: {d['question']}\n\nContext: {d['context']}\n"
                f"Options:\n{opts}\nYour recommendation was: {d['recommendation']}\n\n"
                f"The owner's answer: {decisions.resolved_answer(d)}\n\n"
                "Act on it. An approval becomes a research mission or an owner to-do (the company takes no "
                "external actions). A rejection may need nothing beyond a note.")
    if ev.type == "owner_evidence":
        t = decisions.get_todo(conn, p["todo_id"])
        e = conn.execute("SELECT * FROM todo_evidence WHERE id=?", (p["evidence_id"],)).fetchone()
        n = len(json.loads(e["files_json"] or "[]"))
        return (f"The owner sent evidence for to-do #{t['id']}: {decisions.todo_title(t)}\n"
                f"The to-do asked: {t['text']}\n\nThe owner's notes:\n{e['text'] or '(none)'}\n\n"
                + (f"{n} screenshot(s) are attached to this message.\n\n" if n else "") +
                "This is owner-reported evidence from their own browsing: treat it as real data the team could "
                "not fetch, and say 'owner-reported (to-do #" + str(t["id"]) + ")' wherever it is used. Write "
                "evidence_digest. Then act on it: start the mission(s) it unblocks (put the figures they need "
                "into the mission text), and retire any to-do it completes.")
    if ev.type == "budget_threshold":
        return (f"Budget alert: line '{p['line']}' has used ${p['used_usd']:.2f} of ${p['cap_usd']:.2f} "
                f"({int(p['threshold'] * 100)}%) for {p['month']}. Decide whether work should slow down "
                "or the owner should be asked to raise the cap.")
    return f"Event {ev.type}: {json.dumps(p)}"


MISSION_STARTERS = ("owner_direction", "owner_answered", "owner_evidence", "ceo_standup", "mission_report")


def _unreviewed(conn) -> list:
    """Finished missions the CEO hasn't reviewed at a stand-up yet."""
    from ..db import get_setting
    since = get_setting(conn, "ceo_reviewed_at", "")
    return conn.execute("SELECT * FROM tasks WHERE type='mission' AND status='done' AND updated_at > ? ORDER BY id",
                        (since,)).fetchall()


MISSION_COST_FLOOR = 250_000  # $0.25: never assume a mission is cheaper than this


def _mission_cost(conn) -> int:
    """What one mission should be budgeted at: 1.5x the median of the last 10 finished ones (at least $0.25)."""
    costs = sorted(r["c"] for r in conn.execute(
        "SELECT (SELECT COALESCE(SUM(cost_micro),0) FROM ledger l WHERE l.task_id=m.id "
        "OR l.task_id IN (SELECT id FROM tasks WHERE parent_id=m.id)) c "
        "FROM (SELECT id FROM tasks WHERE type='mission' AND status='done' ORDER BY id DESC LIMIT 10) m"))
    median = costs[len(costs) // 2] if costs else 0
    return max(MISSION_COST_FLOOR, median * 3 // 2)


def _affordable(conn, cfg) -> int:
    """New missions today's budget room can carry to a finish, after the open missions finish theirs.
    No daily mission count (owner, 2026-12-01): the daily budget decides."""
    from .. import budget
    return max(0, budget.room_micro(conn, cfg) // _mission_cost(conn) - _open_missions(conn))


def queue_report(ctx, ev: events.Event) -> None:
    """A mission closed. No CEO wake (that was the biggest cost): the next stand-up reviews it."""
    cx.log(ctx.conn, cx.agent_id(ctx.conn, "ceo", "ceo"), ev.id, ev.type,
           f"Mission #{ev.payload['mission_id']} report queued for the next stand-up review.")


def _open_missions(conn) -> int:
    return conn.execute("SELECT COUNT(*) n FROM tasks WHERE type='mission' "
                        "AND status IN ('pending','running','escalated')").fetchone()["n"]


# One CEO wake at a time. On 12-03 two parked owner_answered wakes resumed together at midnight; neither saw the
# other's new mission, so both started the same tee-margin mission (#858, #860). Run serially, the second sees the first.
_WAKE = threading.Lock()


def on_event(ctx, ev: events.Event) -> None:
    with _WAKE:
        _on_event(ctx, ev)


def _on_event(ctx, ev: events.Event) -> None:
    conn, cfg = ctx.conn, ctx.cfg
    agent = cx.agent_id(conn, "ceo", "ceo")
    from ..db import iso, set_setting, utcnow
    woke_at = iso(utcnow())
    if ev.type in ("ceo_standup", "owner_evidence", "owner_answered", "owner_direction"):
        # Live numbers before the CEO decides, even if a stand-up is then skipped. Owner wakes too: on 12-02 the
        # CEO judged "the shop still shows 2 listings" from the 9:00 snapshot an hour after the owner posted.
        _refresh_shop(ctx)
    reports = _unreviewed(conn) if ev.type == "ceo_standup" else []
    affordable = _affordable(conn, cfg)
    busy = _open_missions(conn) >= cfg.agents.max_open_missions or affordable == 0
    if ev.type == "ceo_standup" and busy and not reports:
        cx.log(conn, agent, ev.id, ev.type, "Stand-up skipped: open-mission limit reached or no budget left today, and no reports are waiting.")
        return  # no model call: nothing to review and nothing could be started
    slots = 0
    if ev.type in MISSION_STARTERS:
        slots = min(max(0, cfg.agents.max_open_missions - _open_missions(conn)), affordable)
    room = (f"You may start at most {slots} new mission(s) now (today's budget has room for about {affordable} more "
            f"after the open ones finish). Follow-ups go at most "
            f"{cfg.agents.max_followup_depth} level deep and each mission gets at most one." if slots else
            "You may not start new missions now (" + ("today's budget is used up; it refills tomorrow" if not affordable
                                                      else "open-mission limit reached") + "). "
            "If more work is needed, write it in your note as a pending follow-up; you'll see your notes on the next "
            "wake and can start it when a slot frees. Don't ask the owner about it.")
    asked = _decisions_today(conn, cfg)
    left = max(0, cfg.agents.max_owner_decisions_per_day - asked)
    ask_room = (f"You may raise at most {left} owner decision(s) today ({asked} raised so far). Use them only for "
                "what only the owner can decide." if left else
                "No owner decisions left today: decide yourself, or write the question in your note for tomorrow's brief.")
    active = [d for d in cfg.departments if d.active]
    depts = "\n".join(f"- {d.key}: {d.name}" for d in active)
    dormant = ", ".join(d.key for d in cfg.departments if not d.active) or "none"

    user = cx.assemble([
        ("What woke you", _describe(conn, ev)),
        ("Missions finished since your last review", _report_digest(conn, reports)),
        ("Mission limit", room),
        ("Owner questions", ask_room),
        ("The owner's standing direction (latest first)", _owner_guidance(conn)),
        ("Your recent notes (you wrote these on earlier wakes)", _recent_notes(conn, agent)),
        ("Active departments", f"{depts}\nDormant (do not assign): {dormant}"),
        ("What the workers can do, and which department runs each (check before assigning a mission or giving the owner a to-do)", _worker_tools(cfg)),
        ("Open missions", cx.missions(conn, "IN ('pending','running','escalated')")),
        ("Open owner decisions", cx.open_decisions(conn)),
        ("Owner to-dos", "\n".join(f"- #{t['id']} {decisions.todo_title(t)}" for t in decisions.open_todos(conn))),
        ("Our Etsy shop (the owner posts; code checks the pricing plan)", _shop(conn, cfg)),
        ("Budget", cx.budget_line(conn, cfg)),
        ("Recently completed missions", cx.missions(conn, "= 'done'", limit=5)),
    ], cfg.agents.context_chars)

    cx.set_status(conn, agent, "working")
    try:
        content = _with_screenshots(conn, cfg, ev, user)
        comp, cost = ctx.complete("opus", prompts.charter("ceo"), [{"role": "user", "content": content}],
                                  line="ceo", schema=SCHEMA, max_tokens=cfg.agents.max_tokens_per_wake)
        out = CeoOutput.model_validate(comp.data if comp.data is not None else json.loads(comp.text))
    except BaseException:
        _rest(conn, agent)
        raise

    notes, started = [], []
    active_keys = {d.key for d in active}
    for a in out.assignments:
        key = a.department.strip().lower()
        if key not in active_keys:
            notes.append(f"skipped assignment to inactive/unknown department {a.department!r}")
            continue
        if slots <= 0:
            notes.append(f"skipped mission for {key}: follow-up/open-mission limit reached")
            continue
        # Re-check the limits and insert in one write transaction: two CEO wakes can run at once
        # (e.g. a lead question and the mission report for the same mission).
        source = a.follow_up_of or None
        depth = 0
        if source is not None:
            parent = conn.execute("SELECT input_json FROM tasks WHERE id=? AND type='mission'", (source,)).fetchone()
            if parent is None:
                source = None  # unknown id: treat as a new line of work
            else:
                depth = json.loads(parent["input_json"]).get("depth", 0) + 1
                if depth > cfg.agents.max_followup_depth:
                    notes.append(f"skipped follow-up of #{source}: deeper than {cfg.agents.max_followup_depth} level(s)")
                    continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            dup = source is not None and conn.execute(
                "SELECT 1 FROM tasks WHERE type='mission' AND json_extract(input_json,'$.follow_up_of')=?", (source,)
            ).fetchone() is not None
            full = (_open_missions(conn) >= cfg.agents.max_open_missions
                    or _affordable(conn, cfg) <= 0)
            if dup or full:
                conn.execute("COMMIT")
                notes.append(f"skipped mission for {key}: " + ("mission #%s already has a follow-up" % source if dup
                                                               else "open-mission limit reached or no budget left today"))
                if full:
                    slots = 0
                continue
            mid = store.create(conn, store.dept_id(conn, key), "mission",
                               {"mission": a.mission, "from": "ceo", "depth": depth, "follow_up_of": source})
            events.enqueue(conn, "mission_assigned", {"mission_id": mid})
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        slots -= 1
        notes.append(f"mission #{mid} -> {key}")
        started.append((mid, key, a.mission))

    answered = ev.payload.get("decision_id") if ev.type == "owner_answered" else None
    for d in out.decisions:
        if _settled(d.question, d.context):
            notes.append(f"dropped decision the owner already settled: {cx.clip(d.question, 120)}")
            continue
        if left <= 0:
            notes.append(f"skipped owner decision (daily limit): {cx.clip(d.question, 120)}")
            continue
        left -= 1
        did = decisions.create(conn, cfg, question=d.question, context=d.context, options=d.options,
                               recommendation=d.recommendation, cost_risk=d.cost_risk, blocking=d.blocking.strip())
        notes.append(f"decision #{did} raised")
    open_ids = {t["id"] for t in decisions.open_todos(conn)}
    for tid in out.retire_todos:
        if tid in open_ids and decisions.finish_todo(conn, tid):
            notes.append(f"owner to-do #{tid} retired")
    for t in out.owner_todos[:5]:
        if _settled(t.title, t.details):
            notes.append(f"dropped to-do the owner already settled: {cx.clip(t.title, 120)}")
            continue
        if t.title.strip() or t.details.strip():
            tid = decisions.add_todo(conn, t.details.strip() or t.title.strip(), answered, title=t.title.strip(),
                                     blocking=t.blocking.strip())
            notes.append(f"owner to-do #{tid}")
    if answered is not None:
        decisions.close(conn, cfg, answered, cx.clip(out.note, 300))
    if ev.type == "owner_evidence" and out.evidence_digest.strip():
        conn.execute("UPDATE todo_evidence SET digest=? WHERE id=?",
                     (out.evidence_digest.strip(), ev.payload["evidence_id"]))
    _rest(conn, agent)

    if ev.type == "ceo_standup":
        set_setting(conn, "ceo_reviewed_at", woke_at)  # reports up to this wake are reviewed
        try:
            _standup_note(ctx, ev, out, reports, started, notes, cost)
        except Exception:
            log.exception("stand-up note failed")  # the wake's work is already applied
    skipped = [n for n in notes if n.startswith(("skipped", "dropped"))]
    summary = out.note + (f" [code: {'; '.join(skipped)}]" if skipped else "")
    cx.log(conn, agent, ev.id, ev.type, cx.clip(summary, 400),
           {"assignments": [a.model_dump() for a in out.assignments],
            "decisions": [d.model_dump() for d in out.decisions], "notes": notes}, comp.model, cost)


def _standup_note(ctx, ev, out: CeoOutput, reviewed, started, notes, cost: int) -> None:
    """Plain code, no model call: what the stand-up reviewed and started, saved to the vault and pushed."""
    from .. import budget, vault
    from ..db import utcnow
    conn, cfg = ctx.conn, ctx.cfg
    now = utcnow().astimezone(cfg.tz)
    stamp = now.strftime("%Y-%m-%d %H%M")
    rev = "\n\n".join(f"### Mission #{r['id']}\n{cx.clip(json.loads(r['output_json'] or '{}').get('report', ''), 1200)}"
                       for r in reviewed) or "Nothing new finished since the last stand-up."
    new = "\n".join(f"- #{mid} ({key}): {cx.clip(m, 400)}" for mid, key, m in started) or "None."
    other = "\n".join(f"- {n}" for n in notes if not n.startswith("mission #")) or "None."
    body = (f"# Stand-up: {now.strftime('%A %d %B, %H:%M')}\n\n**CEO:** {out.note}\n\n"
            f"## Missions reviewed ({len(reviewed)})\n{rev}\n\n## Missions started ({len(started)})\n{new}\n\n"
            f"## Decisions, to-dos and skips\n{other}\n\n"
            f"## Company state after this stand-up\n{company_state(conn, cfg)}\n"
            f"## Cost\nThis stand-up: ${cost / budget.MICRO:.2f}. {cx.budget_line(conn, cfg)}\n")
    fm = {"type": "standup", "date": now.strftime("%Y-%m-%d"), "reviewed": [r["id"] for r in reviewed],
          "started": [m[0] for m in started], "cost_usd": round(cost / budget.MICRO, 4)}
    path, created = vault.write_once(conn, cfg, "standup", str(ev.id), f"{vault.REPORTS}/Stand-ups",
                                     f"{stamp} Stand-up", fm, body)
    notifier = (getattr(ctx, "tools", None) or {}).get("notify")
    if created and notifier is not None:
        asks = sum(n.startswith(("decision #", "owner to-do #")) and "retired" not in n for n in notes)
        msg = f"Reviewed {len(reviewed)} mission(s), started {len(started)}." + \
            (f" {asks} new item(s) on your desk." if asks else "")
        notifier.send(f"Stand-up {now.strftime('%H:%M')}", msg,
                      click=cfg.notify.click_url or vault.obsidian_uri(cfg, path), tags="clipboard")


SETTLED = re.compile(r"employment contract|employment agreement|moonlight|\bIP (clause|policy|assignment)|"
                     r"side[- ]work clause|outside[- ]activit|day[- ]job (contract|policy)", re.I)


def _settled(*texts: str) -> bool:
    """The owner settled the employment question (side work allowed outside work hours): never ask again."""
    return any(SETTLED.search(t or "") for t in texts)


def _decisions_today(conn, cfg) -> int:
    """Owner decisions the CEO raised since midnight (company timezone). Budget-gate decisions don't count."""
    from datetime import datetime, time, timezone

    from ..db import iso, utcnow
    midnight = datetime.combine(utcnow().astimezone(cfg.tz).date(), time(), tzinfo=cfg.tz).astimezone(timezone.utc)
    return conn.execute("SELECT COUNT(*) n FROM decisions WHERE raised_by='ceo' AND created_at >= ?",
                        (iso(midnight),)).fetchone()["n"]


def _owner_guidance(conn, n: int = 8) -> str:
    """What the owner has said: recent directions and decision answers, newest first.
    A bare option number ("2") is expanded to the option's text, so the CEO knows what was chosen."""
    dirs = conn.execute("SELECT created_at t, json_extract(payload_json, '$.text') x FROM events "
                        "WHERE type='owner_direction' ORDER BY created_at DESC LIMIT ?", (n,)).fetchall()
    ans = conn.execute("SELECT * FROM decisions WHERE answer IS NOT NULL AND answer != '' AND kind != 'budget' "
                       "ORDER BY answered_at DESC LIMIT ?", (n,)).fetchall()
    seen: set[str] = set()
    rows = []
    for r in dirs:   # a direction parked by the budget is re-queued as a copy: show it once
        if (r["x"] or "") not in seen:
            seen.add(r["x"] or "")
            rows.append((r["t"], "direction", r["x"] or ""))
    rows += [(r["answered_at"], "answer", f"{r['question']} -> {decisions.resolved_answer(r)}") for r in ans]
    evs = conn.execute("SELECT * FROM todo_evidence ORDER BY id DESC LIMIT ?", (n,)).fetchall()
    rows += [(r["created_at"], f"evidence for to-do #{r['todo_id']} (owner-reported)",
              (r["digest"] or r["text"] or "(screenshots not yet read)")) for r in evs]
    rows.sort(key=lambda r: r[0] or "", reverse=True)
    return "\n".join(f"- {t[:10]} {k}: {cx.clip(x, 1500 if k.startswith('evidence') else 400)}"
                     for t, k, x in rows[:n])


def _with_screenshots(conn, cfg, ev, user: str):
    """The wake's user message, plus the owner's screenshots as image blocks when the CEO model can see them."""
    if ev.type != "owner_evidence" or not cfg.model_for("opus").startswith("anthropic/"):
        return user
    import base64

    from .. import vault
    e = conn.execute("SELECT files_json FROM todo_evidence WHERE id=?", (ev.payload["evidence_id"],)).fetchone()
    blocks = [{"type": "text", "text": user}]
    for f in json.loads(e["files_json"] or "[]"):
        try:
            data = vault._abs(cfg, f["path"]).read_bytes()
        except OSError:
            continue
        blocks.append({"type": "image", "source": {"type": "base64", "media_type": f["mime"],
                                                   "data": base64.b64encode(data).decode()}})
    return blocks if len(blocks) > 1 else user


def _report_digest(conn, rows) -> str:
    out = []
    for r in rows:
        inp, outp = json.loads(r["input_json"]), json.loads(r["output_json"] or "{}")
        qs = "".join(f"\n  Lead question: {q}" for q in inp.get("questions_for_ceo", []))
        out.append(f"- mission #{r['id']} (depth {inp.get('depth', 0)}): {cx.clip(inp.get('mission', ''), 300)}\n"
                   f"  Report: {cx.clip(outp.get('report', ''), 3500)}{qs}")
    return "\n".join(out)


def _recent_notes(conn, agent: int, n: int = 6) -> str:
    rows = conn.execute("SELECT created_at, trigger, summary, detail_json FROM agent_log WHERE agent_id=? "
                        "ORDER BY id DESC LIMIT ?", (agent, n)).fetchall()

    def skipped(r) -> str:
        # What code refused (e.g. a follow-up too deep): the summary was written before code applied it.
        notes = json.loads(r["detail_json"] or "{}").get("notes", []) if r["detail_json"] else []
        bad = [x for x in notes if isinstance(x, str) and x.startswith(("skipped", "dropped"))]
        return "".join(f"\n  NOT DONE by code: {cx.clip(x, 200)}" for x in bad)
    return "\n".join(f"- {r['created_at'][:16]} ({r['trigger']}): {cx.clip(r['summary'], 400)}{skipped(r)}"
                     for r in reversed(rows))


def _rest(conn, agent: int) -> None:
    cx.set_status(conn, agent, "waiting_owner" if decisions.open_rows(conn) else "idle")


# mission_report is handled by queue_report (no model call); the stand-up reviews it.
CEO_EVENTS = ("owner_direction", "lead_question", "budget_threshold", "owner_answered", "owner_evidence",
              "ceo_standup")
