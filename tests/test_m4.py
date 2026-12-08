"""M4: vault, reports, brief, decision queue, inbox, push, batch reports."""
import json
import os
import time
import types
from datetime import datetime, timedelta

import pytest

from agentco import budget, decisions, events, research_notes, vault, watcher
from agentco.agents import lead
from agentco.dispatcher import Dispatcher, build_tools
from agentco.providers.base import Completion, Usage
from agentco.tasks import store
from agentco.tools import sources

URL_OK = "https://example.com/side-hustles"
URL_BAD = "https://never-fetched.example.org/stats"


# ---- vault ----------------------------------------------------------------------------

def test_vault_never_overwrites_and_write_once_is_idempotent(cfg, conn):
    vault.ensure(cfg)
    a = vault.write_new(cfg, vault.BRIEFS, "2026-12-01 Morning brief", {"type": "brief"}, "one")
    b = vault.write_new(cfg, vault.BRIEFS, "2026-12-01 Morning brief", {"type": "brief"}, "two")
    assert a != b and b.endswith("(2).md")
    assert vault.read(cfg, a) == ({"type": "brief"}, "one\n")
    p1, c1 = vault.write_once(conn, cfg, "brief", "x", vault.BRIEFS, "X", {}, "first")
    p2, c2 = vault.write_once(conn, cfg, "brief", "x", vault.BRIEFS, "X", {}, "second")
    assert (p1, c1, c2) == (p2, True, False)
    assert vault.read(cfg, p1)[1] == "first\n"
    assert not list((vault.root(cfg) / vault.BRIEFS).glob(".tmp-*"))


def test_vault_frontmatter_and_names(cfg):
    vault.ensure(cfg)
    p = vault.write_new(cfg, vault.DECISIONS, 'D0001 Sell "prints"? / maybe', {"answer": ""}, "body")
    assert "/" not in p.split("/", 1)[1] and '"' not in p
    assert vault.update_frontmatter(cfg, p, answer="yes", status="answered")
    fm, body = vault.read(cfg, p)
    assert fm == {"answer": "yes", "status": "answered"} and body.strip() == "body"
    assert vault.parse("no frontmatter") == ({}, "no frontmatter")
    with pytest.raises(ValueError):
        vault.read(cfg, "../outside.md")


def test_config_refuses_forbidden_vault(tmp_path):
    from tests.conftest import make_cfg
    with pytest.raises(ValueError):
        make_cfg(tmp_path, vault_path="~/Desktop/Work-vault")


# ---- simulated day --------------------------------------------------------------------

class DayScript:
    """Scripted models for a whole day. Routes by system prompt (role) and the task text."""

    def __init__(self):
        self.calls = []

    def complete(self, req):
        system, user = req.system, req.messages[0]["content"]
        role = "ceo" if system.startswith("# Role: CEO") else "lead" if system.startswith("# Role: Department Lead") else "worker"
        self.calls.append(role)
        if role == "ceo" and "Write the company daily report" in user:
            data = {"summary": "Research found three leads.", "priorities_tomorrow": ["Score the leads"], "risks": [],
                    "highlights": [{"claim": "Print-on-demand needs no inventory", "source": URL_OK}]}
        elif role == "ceo" and "Write the morning brief" in user:
            data = {"headline": "Three leads found; one decision waits.", "top_items": ["Research closed mission 1"],
                    "urgent": []}
        elif role == "ceo" and "The owner answered decision" in user:
            data = {"assignments": [], "decisions": [], "owner_todos": ["Pick a niche for idea 0"],
                    "note": "Owner approved; to-do recorded."}
        elif role == "ceo" and "The owner says" in user:
            data = {"assignments": [{"department": "research", "mission": "List side hustles"}], "decisions": [],
                    "note": "assigned"}
        elif role == "ceo" and "Scheduled stand-up" in user and "  Report: " in user:
            data = {"assignments": [], "note": "raise it", "decisions": [
                {"question": "Pursue idea 0?", "context": "c", "options": ["yes", "no"], "recommendation": "yes",
                 "cost_risk": "$0"}]}
        elif role == "ceo":
            data = {"assignments": [], "decisions": [], "note": "noted"}
        elif role == "lead" and "department report" in user:
            data = {"summary": "A good first day.", "done": ["Brainstormed 3 ideas"], "next": ["Score them"],
                    "blockers": [], "findings": [{"claim": "POD needs no inventory", "source": URL_OK},
                                                 {"claim": "90% of sellers profit", "source": URL_BAD}]}
        elif role == "lead" and "Plan this mission" in user:
            data = {"reviews": [], "new_tasks": [{"role": "scout", "type": "brainstorm", "why": "w",
                                                  "input_json": json.dumps({"topic": "side hustles", "count": 3})}],
                    "mission_complete": False, "report": "planned", "questions_for_ceo": []}
        elif role == "lead":
            tid = int(user.split("task #")[1].split()[0])
            data = {"reviews": [{"task_id": tid, "accept": True, "reason": "fine"}], "new_tasks": [],
                    "mission_complete": True, "report": "Found 3 ideas.", "questions_for_ceo": []}
        else:
            data = {"ideas": [{"name": f"idea {i}", "description": "d", "why_it_might_work": "w"} for i in range(3)]}
        return Completion(json.dumps(data), Usage(100, 50), req.model, data=data)


def _drain(d, now=None, rounds=40):
    for _ in range(rounds):
        if not d.run_once(now):
            return
    raise AssertionError("events did not settle")


def _local(cfg, day, hh, mm):
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=cfg.tz)


def test_simulated_day(cfg):
    s = DayScript()
    tools = build_tools(cfg, offline=True)
    d = Dispatcher(cfg, {"ollama": s}, tools=tools)
    c = d.conn
    events.enqueue(c, "owner_direction", {"text": "Find ways to make money"})
    _drain(d)
    events.enqueue(c, "ceo_standup", {})   # the stand-up reviews the finished mission and raises the decision
    _drain(d)
    mission = c.execute("SELECT * FROM tasks WHERE type='mission'").fetchone()
    assert mission["status"] == "done"
    # A page the team fetched during the mission (the citation check allows only these).
    worker = c.execute("SELECT id FROM tasks WHERE parent_id=?", (mission["id"],)).fetchone()["id"]
    sources.link(c, worker, sources.save(c, URL_OK, "Side hustles", "page text"))
    assert c.execute("SELECT COUNT(*) n FROM decisions WHERE status='open'").fetchone()["n"] == 1

    day = (datetime.now(cfg.tz) + timedelta(days=1)).date()  # frozen clock: always ahead of real time
    _drain(d, _local(cfg, day, 18, 1))
    dept = c.execute("SELECT * FROM reports WHERE kind='dept'").fetchone()
    fm, body = vault.read(cfg, dept["vault_path"])
    assert dept["vault_path"].startswith("02 Reports/Research/") and fm["date"] == day.isoformat()
    assert f"([source]({URL_OK}))" in body and URL_BAD not in body and "never fetched" in body
    assert "## Spend this period" in body

    _drain(d, _local(cfg, day, 19, 31))
    ceo = c.execute("SELECT * FROM reports WHERE kind='ceo'").fetchone()
    _, body = vault.read(cfg, ceo["vault_path"])
    assert "Research found three leads." in body and vault.wikilink(dept["vault_path"]) in body

    _drain(d, _local(cfg, day + timedelta(days=1), 6, 31))
    brief = c.execute("SELECT * FROM reports WHERE kind='brief'").fetchone()
    _, body = vault.read(cfg, brief["vault_path"])
    assert "Three leads found" in body and "## Other decisions (1)" in body and "Pursue idea 0?" in body
    assert "## Blocking the company (0)" in body
    pushed = [p for p in tools["notify"].sent if p["title"].startswith("Morning brief")]
    assert len(pushed) == 1 and "1 decision waiting" in pushed[0]["message"]
    assert pushed[0]["click"].startswith("obsidian://open?vault=")

    # The owner answers in the decision note; the next tick wakes the CEO.
    dec = c.execute("SELECT * FROM decisions").fetchone()
    vault.update_frontmatter(cfg, dec["vault_path"], answer=1)
    _drain(d, _local(cfg, day + timedelta(days=1), 6, 40))
    dec = decisions.get(c, dec["id"])
    assert dec["status"] == "closed" and decisions.resolved_answer(dec) == "option 1: yes"
    assert vault.read(cfg, dec["vault_path"])[0]["status"] == "closed"
    assert [t["text"] for t in decisions.open_todos(c)] == ["Pick a niche for idea 0"]
    assert "owner_answered" in [r["type"] for r in c.execute("SELECT type FROM events")]
    assert c.execute("SELECT COUNT(*) n FROM events WHERE status!='done'").fetchone()["n"] == 0
    assert c.execute("SELECT status FROM agents WHERE role='ceo'").fetchone()["status"] == "idle"

    # Unanswered decisions carry over; the next day's brief (nothing new) is plain code, no model call.
    decisions.create(c, cfg, question="Raise the Research cap?", options=["yes", "no"],
                     blocking="Research is paused until you answer.")
    n_calls = len(s.calls)
    _drain(d, _local(cfg, day + timedelta(days=2), 6, 31))
    briefs = c.execute("SELECT vault_path FROM reports WHERE kind='brief' ORDER BY id").fetchall()
    _, body = vault.read(cfg, briefs[-1]["vault_path"])
    assert len(briefs) == 2 and len(s.calls) == n_calls
    assert "Quiet night" in body and "Raise the Research cap?" in body and "Pick a niche for idea 0" in body
    top = body.split("## Blocking the company (1)")[1].split("## Other decisions")[0]
    assert "Raise the Research cap?" in top and "Holding up: Research is paused" in top
    pushed = [p for p in tools["notify"].sent if p["title"].startswith("Morning brief")]
    assert len(pushed) == 2 and pushed[1]["message"].startswith("1 item blocking the company.")


def test_quiet_department_writes_no_report(cfg):
    d = Dispatcher(cfg, {"ollama": DayScript()}, tools=build_tools(cfg, offline=True))
    events.enqueue(d.conn, "dept_report", {"department": "research"})
    _drain(d)
    assert d.conn.execute("SELECT COUNT(*) n FROM reports").fetchone()["n"] == 0


# ---- brief never goes silent ------------------------------------------------------------

class Broken:
    def complete(self, req):
        raise ConnectionError("model unreachable")


def test_brief_falls_back_to_plain_code_when_no_model_can_run(live_cfg):
    tools = build_tools(live_cfg, offline=True)
    d = Dispatcher(live_cfg, {"ollama": Broken(), "anthropic": Broken()}, tools=tools)
    budget.set_kill_switch(d.conn, True)  # an urgent signal, so the model path is tried and parks
    decisions.create(d.conn, live_cfg, question="Keep going?", options=["yes", "no"])
    events.enqueue(d.conn, "morning_brief", {})
    _drain(d)
    r = d.conn.execute("SELECT * FROM reports WHERE kind='brief'").fetchone()
    fm, body = vault.read(live_cfg, r["vault_path"])
    assert fm["plain_fallback"] and "Plain-code version" in body and "kill switch" in body
    assert "Keep going?" in body and len(tools["notify"].sent) == 1
    assert d.conn.execute("SELECT COUNT(*) n FROM ledger").fetchone()["n"] == 0


def test_brief_uses_local_draft_when_over_budget(live_cfg):
    tools = build_tools(live_cfg, offline=True)
    local = DayScript()
    d = Dispatcher(live_cfg, {"ollama": local, "anthropic": Broken()}, tools=tools)
    for line in ("brief", "ceo"):
        budget.set_line_cap(d.conn, live_cfg, line, 0)
    d.conn.execute("INSERT INTO events(type, payload_json, due_at, status, last_error, finished_at) "
                   "VALUES ('x', '{}', '2000-01-01', 'failed', 'boom', '2999-01-01')")  # urgent signal
    events.enqueue(d.conn, "morning_brief", {})
    _drain(d)
    r = d.conn.execute("SELECT * FROM reports WHERE kind='brief'").fetchone()
    fm, body = vault.read(live_cfg, r["vault_path"])
    assert fm["drafted_by_local"] and "Drafted by the local model" in body and "Three leads found" in body


# ---- budget parks become decisions ------------------------------------------------------

def _ctx(cfg, conn):
    return types.SimpleNamespace(cfg=cfg, conn=conn, tools={})


def test_budget_park_raises_one_decision_and_raise_reruns_work(live_cfg, live_conn):
    c = live_conn
    mid = store.create(c, store.dept_id(c, "research"), "mission", {"mission": "m"})
    tid = store.create(c, store.dept_id(c, "research"), "brainstorm", {"topic": "t"}, parent_id=mid)
    store.update(c, tid, status="parked")
    e1 = events.enqueue(c, "task_run", {"task_id": tid})
    e2 = events.enqueue(c, "task_run", {"task_id": tid, "tier": "sonnet"})
    for e in (e1, e2):
        decisions.on_budget_parked(_ctx(live_cfg, c), events.Event(0, "budget_parked", {
            "event_id": e, "event_type": "task_run", "line": "workers", "reason": "line workers cap reached"}, 1))
    rows = decisions.open_rows(c)
    assert len(rows) == 1 and rows[0]["kind"] == "budget" and len(json.loads(rows[0]["payload_json"])["parked"]) == 2
    assert vault.read(live_cfg, rows[0]["vault_path"])[0]["status"] == "open"

    before = budget.line_cap_micro(c, live_cfg, "workers", budget.month_key(live_cfg))
    assert decisions.answer(c, live_cfg, rows[0]["id"], "1", via="ui")
    after = budget.line_cap_micro(c, live_cfg, "workers", budget.month_key(live_cfg))
    assert after - before == 5 * budget.MICRO
    reruns = c.execute("SELECT payload_json FROM events WHERE type='task_run' AND id > ?", (e2,)).fetchall()
    assert len(reruns) == 2
    assert decisions.get(c, rows[0]["id"])["status"] == "closed"
    assert not c.execute("SELECT 1 FROM events WHERE type='owner_answered'").fetchone()  # code handles budget answers


def test_budget_wait_lets_the_mission_finish(live_cfg, live_conn):
    c = live_conn
    mid = store.create(c, store.dept_id(c, "research"), "mission", {"mission": "m"})
    tid = store.create(c, store.dept_id(c, "research"), "brainstorm", {"topic": "t"}, parent_id=mid)
    store.update(c, tid, status="parked")
    e = events.enqueue(c, "task_run", {"task_id": tid})
    decisions.on_budget_parked(_ctx(live_cfg, c), events.Event(0, "budget_parked", {
        "event_id": e, "event_type": "task_run", "line": "workers", "reason": "line workers cap reached"}, 1))
    did = decisions.open_rows(c)[0]["id"]
    decisions.answer(c, live_cfg, did, "no, wait", via="cli")
    assert c.execute("SELECT 1 FROM events WHERE type='batch_finished'").fetchone()


def test_yaml_yes_answer_in_note_is_read_as_yes(cfg, conn):
    vault.ensure(cfg)
    did = decisions.create(conn, cfg, question="Go?", options=["go", "stop"])
    path = vault.root(cfg) / decisions.get(conn, did)["vault_path"]
    path.write_text(path.read_text().replace("answer: ''", "answer: yes"))
    assert watcher.scan_answers(conn, cfg) == 1
    assert decisions.get(conn, did)["answer"] == "yes"
    assert conn.execute("SELECT 1 FROM events WHERE type='owner_answered'").fetchone()


def test_kill_switch_park_raises_no_decision(live_cfg, live_conn):
    decisions.on_budget_parked(_ctx(live_cfg, live_conn), events.Event(0, "budget_parked", {
        "event_id": 1, "event_type": "x", "line": "ceo", "reason": "kill switch is on"}, 1))
    assert decisions.open_rows(live_conn) == []


# ---- inbox ------------------------------------------------------------------------------

def test_inbox_note_becomes_owner_direction_after_it_settles(cfg, conn):
    vault.ensure(cfg)
    note = vault.root(cfg) / vault.INBOX / "Etsy idea.md"
    note.write_text("Look into selling printable planners.\n")
    now = datetime.now().astimezone()
    assert watcher.scan_inbox(conn, cfg, now + timedelta(seconds=5)) == 0  # still being typed
    assert watcher.scan_inbox(conn, cfg, now + timedelta(seconds=120)) == 1
    ev = conn.execute("SELECT * FROM events WHERE type='owner_direction'").fetchone()
    assert "printable planners" in json.loads(ev["payload_json"])["text"]
    assert not note.exists() and (vault.root(cfg) / vault.INBOX_SENT / "Etsy idea.md").exists()
    (vault.root(cfg) / vault.INBOX / "Untitled.md").write_text("")
    assert watcher.scan_inbox(conn, cfg, now + timedelta(seconds=240)) == 0  # empty notes are ignored


# ---- research notes ---------------------------------------------------------------------

def test_mission_close_writes_opportunity_notes(cfg, conn):
    dept = store.dept_id(conn, "research")
    mid = store.create(conn, dept, "mission", {"mission": "Score POD"})
    tid = store.create(conn, dept, "score_opportunity", {"opportunity": "POD"}, parent_id=mid)
    sources.link(conn, tid, sources.save(conn, URL_OK, "Side hustles", "text"))
    store.update(conn, tid, status="done", output={
        "name": "Print on demand", "startup_cost_usd": "$0-50", "owner_hours_per_week": "3-5",
        "time_to_first_dollar": "[TBD: no evidence]", "monthly_income_range_usd": "[TBD: no evidence]",
        "risk": "low", "automation_potential": "medium", "evidence_strength": "weak",
        "evidence": [f"No inventory needed {URL_OK}", f"Sellers earn $5k/month {URL_BAD}"], "opinion": "Worth a look."})
    vault.ensure(cfg)
    lead.close_without_lead(conn, cfg, mid, "done")
    lead.close_without_lead(conn, cfg, mid, "done")  # retried close: no second note
    notes = list((vault.root(cfg) / vault.RESEARCH).glob("*.md"))
    assert [n.name for n in notes] == ["Print on demand.md"]
    fm, body = vault.parse(notes[0].read_text())
    assert fm["risk"] == "low" and fm["mission"] == mid
    assert "unverified" in body.split(URL_BAD)[1].splitlines()[0] and "## Agent opinion (not evidence)" in body
    assert f"[Side hustles]({URL_OK})" in body


# ---- batch reports (live mode) ----------------------------------------------------------

class FakeBatch:
    """Anthropic stand-in with a Batch API: 'processing' for `wait` polls, then the result."""

    def __init__(self, wait=1, outcome="succeeded"):
        self.wait, self.outcome = wait, outcome
        self.submitted, self.direct, self.polls = [], [], 0

    def _reply(self, req):
        data = {"summary": "Batched report.", "done": ["x"], "findings": [], "next": [], "blockers": []}
        return Completion(json.dumps(data), Usage(1000, 500), req.model, data=data)

    def complete(self, req):
        assert not req.batch
        self.direct.append(req)
        return self._reply(req)

    def submit_batch(self, req, custom_id):
        assert req.batch
        self.submitted.append(custom_id)
        return f"msgbatch_{len(self.submitted)}"

    def poll_batch(self, batch_id, req):
        self.polls += 1
        if self.polls <= self.wait:
            return "processing", None, ""
        if self.outcome != "succeeded":
            return self.outcome, None, "server error"
        return "succeeded", self._reply(req), ""


def _no_schedules(cfg):
    """These tests move the clock forward; scheduled reports must not fire on top of the one under test."""
    cfg.schedules = []
    for d in cfg.departments:
        d.report_cron = None


def _research_activity(conn):
    mid = store.create(conn, store.dept_id(conn, "research"), "mission", {"mission": "m"})
    store.update(conn, mid, status="done", output={"report": "r"})


def test_dept_report_goes_through_batch_api_in_live_mode(live_cfg):
    _no_schedules(live_cfg)
    fb = FakeBatch(wait=1)
    d = Dispatcher(live_cfg, {"anthropic": fb, "ollama": Broken()}, tools=build_tools(live_cfg, offline=True))
    c = d.conn
    _research_activity(c)
    events.enqueue(c, "dept_report", {"department": "research"})
    d.run_once()
    assert fb.submitted and not fb.direct
    held = c.execute("SELECT * FROM ledger").fetchone()
    assert held["reserved"] == 1 and held["line"] == "lead.research"
    assert c.execute("SELECT COUNT(*) n FROM reports").fetchone()["n"] == 0
    d.run_once(datetime.now().astimezone() + timedelta(seconds=301))  # poll 1: processing; poll 2: result
    assert fb.polls == 2
    led = c.execute("SELECT * FROM ledger").fetchone()
    expected = budget.llm_cost_micro(live_cfg, "anthropic/claude-sonnet-5-5", Usage(1000, 500), batch=True)
    assert fb.submitted and live_cfg.agents.lead_tier == "sonnet"  # dept reports are written by the (Sonnet) lead
    assert led["reserved"] == 0 and led["cost_micro"] == expected
    r = c.execute("SELECT * FROM reports WHERE kind='dept'").fetchone()
    fm, body = vault.read(live_cfg, r["vault_path"])
    assert "Batched report." in body and fm["cost_usd"] == round(expected / budget.MICRO, 4)


def test_failed_batch_reruns_directly(live_cfg):
    _no_schedules(live_cfg)
    fb = FakeBatch(wait=0, outcome="errored")
    d = Dispatcher(live_cfg, {"anthropic": fb, "ollama": Broken()}, tools=build_tools(live_cfg, offline=True))
    _research_activity(d.conn)
    events.enqueue(d.conn, "dept_report", {"department": "research"})
    d.run_once()
    d.run_once(datetime.now().astimezone() + timedelta(seconds=301))
    assert len(fb.direct) == 1
    assert d.conn.execute("SELECT status FROM batches").fetchone()["status"] == "failed"
    assert d.conn.execute("SELECT COUNT(*) n FROM reports WHERE kind='dept'").fetchone()["n"] == 1
    assert d.conn.execute("SELECT COUNT(*) n FROM ledger WHERE reserved=1").fetchone()["n"] == 0


def test_ceo_report_waits_for_department_batches(live_cfg):
    _no_schedules(live_cfg)
    fb = FakeBatch(wait=99)
    d = Dispatcher(live_cfg, {"anthropic": fb, "ollama": Broken()}, tools=build_tools(live_cfg, offline=True))
    _research_activity(d.conn)
    events.enqueue(d.conn, "dept_report", {"department": "research"})
    d.run_once()
    events.enqueue(d.conn, "ceo_daily_report", {})
    d.run_once()
    waits = d.conn.execute("SELECT payload_json FROM events WHERE type='ceo_daily_report' AND status='pending'").fetchall()
    assert len(waits) == 1 and json.loads(waits[0]["payload_json"])["waited_min"] == 10


def test_ceiling_and_kill_switch_parks_resume_once(live_cfg, live_conn):
    c = live_conn
    orig = events.enqueue(c, "mission_assigned", {"mission_id": 5})
    events.enqueue(c, "budget_parked", {"event_id": orig, "event_type": "mission_assigned", "line": "lead.research",
                                        "reason": "monthly cap reached ($0.20 left)"})
    line = events.enqueue(c, "task_run", {"task_id": 9})
    events.enqueue(c, "budget_parked", {"event_id": line, "event_type": "task_run", "line": "workers",
                                        "reason": "line workers cap reached"})
    assert decisions.resume_parked(c) == 1
    assert decisions.resume_parked(c) == 0
    n = c.execute("SELECT COUNT(*) n FROM events WHERE type='mission_assigned'").fetchone()["n"]
    assert n == 2


def test_ceo_guidance_expands_option_number_answers(conn, cfg):
    from agentco.agents.ceo import _owner_guidance
    did = decisions.create(conn, cfg, question="Which image tool?", options=["Claude SVG", "Midjourney"])
    decisions.answer(conn, cfg, did, "2")
    events.enqueue(conn, "owner_direction", {"text": "Contract question is answered."})
    events.enqueue(conn, "owner_direction", {"text": "Contract question is answered."})   # budget re-queue copy
    g = _owner_guidance(conn)
    assert "Which image tool? -> option 2: Midjourney" in g and g.count("Contract question is answered.") == 1


def test_ceo_report_sees_owner_direction_and_shop(conn, cfg, monkeypatch):
    from types import SimpleNamespace
    from agentco import reports
    seen = []
    monkeypatch.setattr(reports.deferred, "generate", lambda ctx, kind, call, state, batch: seen.append(call.user))
    _research_activity(conn)
    events.enqueue(conn, "owner_direction", {"text": "Shop is live; run a one-week shop sprint."})
    ev = events.Event(events.enqueue(conn, "ceo_daily_report", {}), "ceo_daily_report", {}, 0)
    reports.on_ceo_daily_report(SimpleNamespace(conn=conn, cfg=cfg), ev)
    assert seen and "one-week shop sprint" in seen[0] and "Our Etsy shop" in seen[0]


def test_brief_sees_owner_direction_shop_and_newer_missions(conn, cfg, monkeypatch):
    from types import SimpleNamespace
    from agentco import reports, shop_stats
    seen = []
    monkeypatch.setattr(reports.deferred, "generate", lambda ctx, kind, call, state, **k: seen.append(call.user))
    monkeypatch.setattr(shop_stats, "snapshot", lambda *a, **k: False)
    conn.execute("INSERT INTO reports(kind, period, vault_path, summary, created_at) "
                 "VALUES ('ceo', '2026-12-01', 'x.md', 'Nothing posted yet.', '2026-01-01T00:00:00Z')")
    mid = store.create(conn, store.dept_id(conn, "shop"), "mission", {"mission": "m"})
    store.update(conn, mid, status="done", output={"report": "Three tee designs finished."})
    events.enqueue(conn, "owner_direction", {"text": "Run a one-week shop sprint."})
    ev = events.Event(events.enqueue(conn, "morning_brief", {}), "morning_brief", {}, 0)
    reports.on_morning_brief(SimpleNamespace(conn=conn, cfg=cfg), ev)
    u = seen[0]
    assert "one-week shop sprint" in u and "Three tee designs finished." in u and "Our Etsy shop" in u


def test_dept_report_keeps_cite_list_when_missions_fill_the_context(cfg, conn, monkeypatch):
    """2026-12-02: sixteen long mission reports filled the prompt and the page list (last) was cut off."""
    from agentco import deferred, reports
    sent = []
    monkeypatch.setattr(deferred, "generate", lambda ctx, purpose, call, state, batch: sent.append(call.user))
    dept = store.dept_id(conn, "research")
    for _ in range(20):
        mid = store.create(conn, dept, "mission", {"mission": "m"})
        store.update(conn, mid, status="done", output={"report": "x" * 3000})
    tid = store.create(conn, dept, "web_search", {"query": "q"}, parent_id=mid)
    sources.link(conn, tid, sources.save(conn, "https://openapi.etsy.com/v3/s?k=mug", "Etsy API search: mug", "t"))
    reports.on_dept_report(_ctx(cfg, conn), events.Event(1, "dept_report", {"department": "research"}, 1))
    assert "https://openapi.etsy.com/v3/s?k=mug" in sent[0]


def test_brief_ignores_a_company_report_the_local_model_drafted(live_cfg):
    """12-05/06: pace-parked company reports were local drafts with wrong claims; the brief repeated them."""
    tools = build_tools(live_cfg, offline=True)
    d = Dispatcher(live_cfg, {"ollama": Broken(), "anthropic": Broken()}, tools=tools)
    vault.ensure(live_cfg)
    p = vault.write_new(live_cfg, f"{vault.REPORTS}/CEO", "local", {"type": "ceo_report"}, "Republish everything.")
    d.conn.execute("INSERT INTO reports(kind, department_id, period, vault_path, drafted_by_local, summary) "
                   "VALUES ('ceo', NULL, '2026-12-06', ?, 1, 'x')", (p,))
    events.enqueue(d.conn, "morning_brief", {})
    _drain(d)
    fm, body = vault.read(live_cfg, d.conn.execute("SELECT vault_path FROM reports WHERE kind='brief'").fetchone()[0])
    assert not fm["plain_fallback"] and not fm["drafted_by_local"] and "Republish" not in body
