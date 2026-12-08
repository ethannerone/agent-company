"""Full owner -> CEO -> lead -> workers -> lead -> CEO loop with a scripted provider (build mode)."""
import json

from agentco import events
from agentco.dispatcher import Dispatcher
from agentco.providers.base import Completion, Usage

IDEAS = {"ideas": [{"name": f"idea {i}", "description": "d", "why_it_might_work": "w"} for i in range(3)]}


class Script:
    """Routes by role (system prompt) and by what the lead is being asked to do."""

    def __init__(self, reject_first=False, ceo_follow_up=False):
        self.reject_first, self.ceo_follow_up = reject_first, ceo_follow_up
        self.lead_reviews = 0
        self.ceo_wakes = 0
        self.calls = []

    def complete(self, req):
        system, user = req.system, req.messages[0]["content"]
        role = "ceo" if system.startswith("# Role: CEO") else "lead" if system.startswith("# Role: Department Lead") else "worker"
        self.calls.append(role)
        if role == "ceo":
            self.ceo_wakes += 1
            if "The owner says" in user:
                data = {"assignments": [{"department": "research", "mission": "List side hustles"},
                                        {"department": "development", "mission": "Build an app"}],
                        "decisions": [], "note": "assigned research"}
            else:
                data = {"assignments": [], "note": "noted report",
                        "decisions": [{"question": "Pursue idea 0?", "context": "c", "options": ["yes", "no"],
                                       "recommendation": "yes", "cost_risk": "$0"}]}
        elif role == "lead":
            if "Plan this mission" in user:
                data = {"reviews": [], "new_tasks": [{"role": "scout", "type": "brainstorm", "why": "w",
                                                      "input_json": json.dumps({"topic": "side hustles", "count": 3})}],
                        "mission_complete": False, "report": "planned", "questions_for_ceo": []}
            else:
                self.lead_reviews += 1
                tid = int(user.split("task #")[1].split()[0])
                if self.reject_first and self.lead_reviews == 1:
                    data = {"reviews": [{"task_id": tid, "accept": False, "reason": "too generic"}], "new_tasks": [],
                            "mission_complete": False, "report": "rejected one", "questions_for_ceo": []}
                else:
                    data = {"reviews": [{"task_id": tid, "accept": True, "reason": "fine"}], "new_tasks": [],
                            "mission_complete": True, "report": "Found 3 ideas. [TBD: no evidence] on income.",
                            "questions_for_ceo": ["Should we score these?"]}
        else:
            data = IDEAS
        return Completion(json.dumps(data), Usage(100, 50), req.model, data=data)


def _drain(d, max_rounds=30):
    for _ in range(max_rounds):
        if not d.run_once():
            return
    raise AssertionError("event loop did not settle")


def test_owner_direction_runs_end_to_end(cfg):
    s = Script()
    d = Dispatcher(cfg, {"ollama": s})
    events.enqueue(d.conn, "owner_direction", {"text": "Find ways to make money"})
    _drain(d)

    missions = d.conn.execute("SELECT * FROM tasks WHERE type='mission'").fetchall()
    assert len(missions) == 1  # development is dormant -> assignment skipped
    m = missions[0]
    assert m["status"] == "done" and "Found 3 ideas" in json.loads(m["output_json"])["report"]
    worker = d.conn.execute("SELECT * FROM tasks WHERE parent_id=?", (m["id"],)).fetchone()
    assert worker["status"] == "done" and "accepted by lead" in worker["progress_note"]

    types = [r["type"] for r in d.conn.execute("SELECT type FROM events ORDER BY id")]
    for t in ("owner_direction", "mission_assigned", "task_run", "batch_finished", "mission_report"):
        assert t in types, t
    assert "lead_question" not in types  # questions ride along with the mission report
    assert json.loads(m["input_json"])["questions_for_ceo"] == ["Should we score these?"]
    assert d.conn.execute("SELECT COUNT(*) n FROM events WHERE status!='done'").fetchone()["n"] == 0
    assert d.conn.execute("SELECT COUNT(*) n FROM decisions").fetchone()["n"] == 0  # report only queued
    events.enqueue(d.conn, "ceo_standup", {})
    _drain(d)
    assert d.conn.execute("SELECT question FROM decisions").fetchone()["question"] == "Pursue idea 0?"
    logs = d.conn.execute("SELECT detail_json FROM agent_log").fetchall()
    assert any("inactive/unknown department" in r["detail_json"] for r in logs)
    statuses = {r["role"]: r["status"] for r in d.conn.execute("SELECT role, status FROM agents")}
    assert statuses["ceo"] == "waiting_owner"


def test_lead_rejection_reruns_task_one_tier_up(cfg):
    s = Script(reject_first=True)
    d = Dispatcher(cfg, {"ollama": s})
    events.enqueue(d.conn, "owner_direction", {"text": "go"})
    _drain(d)
    worker = d.conn.execute("SELECT * FROM tasks WHERE type='brainstorm'").fetchone()
    assert worker["status"] == "done" and worker["tier"] == "sonnet"  # haiku start -> rejected -> sonnet
    assert s.lead_reviews == 2
    tiers = [r["tier"] for r in d.conn.execute("SELECT tier FROM task_attempts ORDER BY id")]
    assert tiers == ["haiku", "sonnet"]


def test_review_rounds_are_capped(cfg):
    class AlwaysReject(Script):
        def complete(self, req):
            out = super().complete(req)
            if out.data.get("mission_complete"):
                tid = out.data["reviews"][0]["task_id"]
                data = {"reviews": [{"task_id": tid, "accept": False, "reason": "again"}], "new_tasks": [],
                        "mission_complete": False, "report": "still not happy", "questions_for_ceo": []}
                return Completion(json.dumps(data), out.usage, req.model, data=data)
            return out

    d = Dispatcher(cfg, {"ollama": AlwaysReject()})
    events.enqueue(d.conn, "owner_direction", {"text": "go"})
    _drain(d)
    m = d.conn.execute("SELECT * FROM tasks WHERE type='mission'").fetchone()
    assert m["status"] == "done"  # closed by the stuck guard / round cap, not looping forever


def test_ceo_follow_ups_are_capped(cfg):
    """Follow-ups go one level deep, one per mission, and the CEO starts at most N missions a day."""
    class Eager(Script):
        def complete(self, req):
            out = super().complete(req)
            if req.system.startswith("# Role: CEO"):
                done = [int(x.split()[0]) for x in req.messages[0]["content"].split("mission #")[1:]
                        if x.split()[0].isdigit()]
                data = {"assignments": [{"department": "research", "mission": f"dig deeper {self.ceo_wakes}",
                                         "follow_up_of": max(done) if done else 0}],
                        "decisions": [], "note": "more"}
                return Completion(json.dumps(data), out.usage, req.model, data=data)
            return out

    cfg.agents.max_followup_depth = 1          # the cap itself is what's tested
    d = Dispatcher(cfg, {"ollama": Eager()})
    events.enqueue(d.conn, "owner_direction", {"text": "go"})
    _drain(d, max_rounds=60)
    for _ in range(3):
        events.enqueue(d.conn, "ceo_standup", {})
        _drain(d, max_rounds=60)
    depths = [json.loads(r["input_json"])["depth"] for r in d.conn.execute(
        "SELECT input_json FROM tasks WHERE type='mission' ORDER BY id")]
    assert depths[:2] == [0, 1] and max(depths) == 1          # never a follow-up of a follow-up
    follow = [json.loads(r["input_json"]).get("follow_up_of") for r in d.conn.execute(
        "SELECT input_json FROM tasks WHERE type='mission'")]
    assert len([f for f in follow if f]) == len({f for f in follow if f})   # one follow-up per mission


def test_two_ceo_wakes_for_one_mission_start_one_follow_up(live_cfg):
    """Two CEO wakes at the same moment (e.g. two owner messages) both try to follow up one mission."""
    import threading

    from agentco.agents import ceo
    from agentco.db import connect
    from agentco.dispatcher import Context
    from agentco.tasks import store

    gate = threading.Barrier(2)

    class Both:
        def complete(self, req):
            gate.wait(timeout=5)  # both wakes have passed the pre-check before either applies
            data = {"assignments": [{"department": "research", "mission": "follow up", "follow_up_of": mid}],
                    "decisions": [], "note": "n"}
            return Completion(json.dumps(data), Usage(1, 1), req.model, data=data)

    cfg = live_cfg  # paid tiers skip the one-at-a-time Ollama lock, so the wakes really overlap
    d = Dispatcher(cfg, {"anthropic": Both(), "ollama": Both()})
    mid = store.create(d.conn, store.dept_id(d.conn, "research"), "mission", {"mission": "m", "depth": 0})
    store.update(d.conn, mid, status="done", output={"report": "r"})
    p1, p2 = {"text": "a"}, {"text": "b"}
    evs = [events.Event(events.enqueue(d.conn, "owner_direction", p1), "owner_direction", p1, 1),
           events.Event(events.enqueue(d.conn, "owner_direction", p2), "owner_direction", p2, 1)]

    def wake(ev):
        c = connect(cfg.db_path)
        ceo._on_event(Context(cfg, c, d.providers, d.ollama_lock), ev)   # bypass the wake lock: test the DB check
        c.close()

    ts = [threading.Thread(target=wake, args=(e,)) for e in evs]
    [t.start() for t in ts]
    [t.join() for t in ts]
    n = d.conn.execute("SELECT COUNT(*) n FROM tasks WHERE json_extract(input_json,'$.follow_up_of')=?", (mid,)).fetchone()["n"]
    assert n == 1


def test_ceo_wakes_run_one_at_a_time_so_the_second_sees_the_first_mission(live_cfg):
    """12-03: two resumed owner_answered wakes ran together and both started the same tee-margin mission."""
    import threading

    from agentco.agents import ceo
    from agentco.db import connect
    from agentco.dispatcher import Context

    prompts = []

    class Ceo:
        def complete(self, req):
            prompts.append(req.messages[0]["content"])
            data = {"assignments": [] if len(prompts) > 1 else [{"department": "research", "mission": "Tee margins XYZ"}],
                    "decisions": [], "note": "n"}
            return Completion(json.dumps(data), Usage(1, 1), req.model, data=data)

    cfg = live_cfg
    d = Dispatcher(cfg, {"anthropic": Ceo(), "ollama": Ceo()})
    evs = [events.Event(events.enqueue(d.conn, "owner_direction", {"text": t}), "owner_direction", {"text": t}, 1)
           for t in ("a", "b")]

    def wake(ev):
        c = connect(cfg.db_path)
        ceo.on_event(Context(cfg, c, d.providers, d.ollama_lock), ev)
        c.close()

    ts = [threading.Thread(target=wake, args=(e,)) for e in evs]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(prompts) == 2 and "Tee margins XYZ" in prompts[1]


def test_ceo_retires_replaced_todos(cfg):
    from agentco import decisions

    class Retire:
        def complete(self, req):
            data = {"assignments": [], "decisions": [], "note": "n", "owner_todos": ["Do B (replaces #1)"],
                    "retire_todos": [1, 999]}
            return Completion(json.dumps(data), Usage(1, 1), req.model, data=data)

    d = Dispatcher(cfg, {"ollama": Retire()})
    decisions.add_todo(d.conn, "Do A")
    events.enqueue(d.conn, "owner_direction", {"text": "x"})
    d.run_once()
    assert [t["text"] for t in decisions.open_todos(d.conn)] == ["Do B (replaces #1)"]


def test_ceo_owner_questions_are_capped_per_day(cfg):
    class Asker:
        def complete(self, req):
            data = {"assignments": [], "note": "n", "decisions": [
                {"question": f"Q{i}?", "context": "c", "options": ["a"], "recommendation": "a", "cost_risk": "-"}
                for i in range(5)]}
            return Completion(json.dumps(data), Usage(1, 1), req.model, data=data)

    d = Dispatcher(cfg, {"ollama": Asker()})
    events.enqueue(d.conn, "owner_direction", {"text": "x"})
    events.enqueue(d.conn, "owner_direction", {"text": "y"})
    d.run_once()
    assert d.conn.execute("SELECT COUNT(*) n FROM decisions").fetchone()["n"] == cfg.agents.max_owner_decisions_per_day
    assert "daily limit" in d.conn.execute("SELECT summary FROM agent_log ORDER BY id DESC").fetchone()["summary"]


def test_standup_starts_work_when_idle_and_is_free_when_busy(cfg, monkeypatch):
    from agentco import shop_stats
    from agentco.tasks import store
    refreshed = []
    monkeypatch.setattr(shop_stats, "snapshot", lambda *a, **k: refreshed.append(1))

    class Planner:
        calls = 0

        def complete(self, req):
            Planner.calls += 1
            assert "Scheduled stand-up" in req.messages[0]["content"]
            assert "standing direction" in req.messages[0]["content"]
            assert "- web_search (research):" in req.messages[0]["content"]  # what workers can do, and where
            data = {"assignments": [{"department": "research", "mission": "next step"}], "decisions": [], "note": "go"}
            return Completion(json.dumps(data), Usage(1, 1), req.model, data=data)

    d = Dispatcher(cfg, {"ollama": Planner()})
    d.handlers = {"ceo_standup": d.handlers["ceo_standup"]}  # only the CEO wake, not the mission it starts
    events.enqueue(d.conn, "ceo_standup", {})
    d.run_once()
    assert Planner.calls == 1
    assert d.conn.execute("SELECT COUNT(*) n FROM tasks WHERE type='mission'").fetchone()["n"] == 1
    from agentco import vault
    note = d.conn.execute("SELECT path FROM vault_notes WHERE kind='standup'").fetchone()
    body = vault.read(cfg, note["path"])[1]
    assert "## Company state after this stand-up" in body and "### Open missions" in body and "next step" in body
    for _ in range(cfg.agents.max_open_missions):
        store.create(d.conn, store.dept_id(d.conn, "research"), "mission", {"mission": "busy"})
    events.enqueue(d.conn, "ceo_standup", {})
    d.run_once()
    assert Planner.calls == 1  # skipped without a model call
    assert len(refreshed) == 2  # the shop is re-read at every stand-up, even a skipped one


def test_ceo_output_tolerates_a_todo_missing_its_title():
    from agentco.agents.ceo import CeoOutput
    out = CeoOutput.model_validate({"assignments": [], "decisions": [], "note": "n",
                                    "owner_todos": [{"details": "Do the Etsy demand check. Twenty minutes."}]})
    assert out.owner_todos[0].title == "Do the Etsy demand check" and out.owner_todos[0].blocking == ""


def test_reports_wait_for_the_standup_and_are_reviewed_once(cfg):
    from agentco.tasks import store

    class Reviewer:
        prompts = []

        def complete(self, req):
            Reviewer.prompts.append(req.messages[0]["content"])
            data = {"assignments": [], "decisions": [], "note": "reviewed"}
            return Completion(json.dumps(data), Usage(1, 1), req.model, data=data)

    d = Dispatcher(cfg, {"ollama": Reviewer()})
    mid = store.create(d.conn, store.dept_id(d.conn, "research"), "mission", {"mission": "mugs"})
    store.update(d.conn, mid, status="done", output={"report": "Cat mugs sell."})
    for _ in range(cfg.agents.max_open_missions):   # company is busy
        store.create(d.conn, store.dept_id(d.conn, "research"), "mission", {"mission": "busy"})
    events.enqueue(d.conn, "mission_report", {"mission_id": mid})
    d.run_once()
    assert Reviewer.prompts == []                                    # no CEO wake per report
    events.enqueue(d.conn, "ceo_standup", {})
    d.run_once()
    assert len(Reviewer.prompts) == 1 and "Cat mugs sell." in Reviewer.prompts[0]   # busy, but reports waiting
    events.enqueue(d.conn, "ceo_standup", {})
    d.run_once()
    assert len(Reviewer.prompts) == 1                                # nothing new to review and still busy: skipped


def test_ceo_never_re_raises_the_settled_employment_question(cfg):
    """The owner said side work is allowed (2026-11-30). A contract to-do or decision is dropped in code."""
    from agentco import decisions

    class Ceo:
        def complete(self, req):
            data = {"assignments": [], "note": "n",
                    "decisions": [{"question": "Does your employment contract allow this?", "context": "c",
                                   "options": ["y"], "recommendation": "y", "cost_risk": "$0"},
                                  {"question": "Approve a $10 tool?", "context": "c", "options": ["y"],
                                   "recommendation": "y", "cost_risk": "$10"}],
                    "owner_todos": [{"title": "Check your moonlighting / IP clause", "details": "read it"},
                                    {"title": "Browse Etsy mugs", "details": "20 min"}]}
            return Completion(json.dumps(data), Usage(1, 1), req.model, data=data)

    d = Dispatcher(cfg, {"ollama": Ceo()})
    d.handlers = {"owner_direction": d.handlers["owner_direction"]}
    events.enqueue(d.conn, "owner_direction", {"text": "go"})
    d.run_once()
    assert [r["question"] for r in decisions.open_rows(d.conn)] == ["Approve a $10 tool?"]
    assert [t["title"] for t in decisions.open_todos(d.conn)] == ["Browse Etsy mugs"]


def test_charters_no_longer_teach_contract_checks():
    from agentco import prompts
    for role in ("ceo", "lead", "research", "shop"):
        text = prompts.charter(role).lower()
        assert "their contract" not in text and "flag any opportunity that could conflict" not in text


def test_mission_closes_when_its_lead_wake_fails_for_good(cfg):
    """A lead wake failing twice (e.g. API out of credit) must not leave the mission holding a slot forever."""
    from agentco.tasks import store

    class Down:
        def complete(self, req):
            raise RuntimeError("API down")

    d = Dispatcher(cfg, {"ollama": Down()})
    mid = store.create(d.conn, store.dept_id(d.conn, "research"), "mission", {"mission": "m"})
    events.enqueue(d.conn, "mission_assigned", {"mission_id": mid})
    d.handlers = {"mission_assigned": d.handlers["mission_assigned"]}
    d.run_once()
    m = store.get(d.conn, mid)
    assert m.status == "done" and "wake failed twice" in m.output["report"]
    assert d.conn.execute("SELECT COUNT(*) n FROM events WHERE type='mission_report'").fetchone()["n"] == 1


def test_standup_writes_a_report_note_and_pushes(cfg):
    from agentco import vault
    from agentco.notify import RecordingNotifier
    from agentco.tasks import store

    class Ceo:
        def complete(self, req):
            data = {"assignments": [{"department": "research", "mission": "Price 15oz mugs"}],
                    "decisions": [], "note": "Mugs look best; pricing next."}
            return Completion(json.dumps(data), Usage(1, 1), req.model, data=data)

    d = Dispatcher(cfg, {"ollama": Ceo()})
    d.tools["notify"] = RecordingNotifier()
    d.handlers = {"ceo_standup": d.handlers["ceo_standup"]}
    mid = store.create(d.conn, store.dept_id(d.conn, "research"), "mission", {"mission": "mugs"})
    store.update(d.conn, mid, status="done", output={"report": "Cat mugs sell."})
    events.enqueue(d.conn, "ceo_standup", {})
    d.run_once()
    path = d.conn.execute("SELECT path FROM vault_notes WHERE kind='standup'").fetchone()["path"]
    fm, body = vault.read(cfg, path)
    assert path.startswith("02 Reports/Stand-ups/") and fm["reviewed"] == [mid] and len(fm["started"]) == 1
    assert "Cat mugs sell." in body and "Price 15oz mugs" in body and "Mugs look best" in body
    assert len(d.tools["notify"].sent) == 1


def test_new_missions_are_limited_by_todays_budget_not_a_count(cfg):
    """Owner, 2026-12-01: no daily mission count; start only what today's budget room can finish."""
    from agentco import budget
    from agentco.agents import ceo
    from agentco.tasks import store

    class Ceo:
        calls = 0

        def complete(self, req):
            Ceo.calls += 1
            data = {"assignments": [{"department": "research", "mission": f"m{i}"} for i in range(3)],
                    "decisions": [], "note": "n"}
            return Completion(json.dumps(data), Usage(1, 1), req.model, data=data)

    d = Dispatcher(cfg, {"ollama": Ceo()})
    d.handlers = {"ceo_standup": d.handlers["ceo_standup"]}
    cfg.budget.pace = True
    room = budget.pace_allowance_micro(d.conn, cfg) - 400_000   # leave $0.40: one $0.25 mission fits
    d.conn.execute("INSERT INTO ledger(month, line, kind, model, cost_micro, reserved) VALUES (?,?,?,?,?,0)",
                   (budget.month_key(cfg), "ceo", "llm", "anthropic/x", room))
    assert ceo._affordable(d.conn, cfg) == 1
    events.enqueue(d.conn, "ceo_standup", {})
    d.run_once()
    assert d.conn.execute("SELECT COUNT(*) n FROM tasks WHERE type='mission'").fetchone()["n"] == 1
    assert ceo._affordable(d.conn, cfg) == 0          # the open mission still has to finish
    events.enqueue(d.conn, "ceo_standup", {})
    d.run_once()
    assert Ceo.calls == 1                             # no budget room and nothing to review: skipped free


def test_lead_sees_newest_results_on_a_big_mission(cfg):
    """#488 (2026-12-01): 69k chars of tasks were trimmed from the end, so the lead never saw its Etsy results."""
    from agentco.agents import context as cx
    from agentco.bootstrap import open_db
    from agentco.tasks import store

    conn = open_db(cfg)
    dept = store.dept_id(conn, "research")
    mid = store.create(conn, dept, "mission", {"mission": "niches"})
    for i in range(30):
        t = store.create(conn, dept, "fetch_summarize", {"url": f"https://x.com/{i}"}, parent_id=mid)
        store.update(conn, t, status="done", output={"summary": "old " + "x" * 3000},
                     progress_note="accepted by lead: fine")
    new = store.create(conn, dept, "etsy_search", {"keywords": "nana mug"}, parent_id=mid)
    store.update(conn, new, status="done", output={"median_price": 21.5, "pad": "y" * 3000}, progress_note="done (code)")
    s = cx.mission_tasks(conn, mid, 28000)
    assert len(s) <= 28000 and '"median_price": 21.5' in s and f"task #{new}" in s
    assert s.count("task #") == 31                               # every task still listed


def test_lead_is_told_which_review_round_it_is_on(cfg):
    from agentco.tasks import store

    class Lead:
        prompts = []

        def complete(self, req):
            Lead.prompts.append(req.messages[0]["content"])
            data = {"reviews": [], "new_tasks": [], "mission_complete": False, "report": "p", "questions_for_ceo": []}
            return Completion(json.dumps(data), Usage(1, 1), req.model, data=data)

    d = Dispatcher(cfg, {"ollama": Lead()})
    d.conn.execute("INSERT INTO events(type, payload_json, status, due_at) VALUES ('owner_direction', ?, 'done', '2026-12-01T00:00:00Z')",
                   (json.dumps({"text": "Drop the coworker mug."}),))
    mid = store.create(d.conn, store.dept_id(d.conn, "research"), "mission", {"mission": "m"})
    store.update(d.conn, mid, attempts=1)
    events.enqueue(d.conn, "batch_finished", {"mission_id": mid})
    d.run_once()
    assert f"review round 1 of {cfg.agents.max_review_rounds}" in Lead.prompts[0]
    assert "Nothing skipped." in Lead.prompts[0]
    assert "Drop the coworker mug." in Lead.prompts[0]     # newer owner word reaches the lead mid-mission
    assert f"at most {cfg.agents.max_new_tasks_per_wake} new tasks per wake" in Lead.prompts[0]


def test_lead_is_told_which_tasks_code_skipped_last_wake(cfg):
    from agentco.agents import context as cx
    from agentco.agents import lead
    from agentco.bootstrap import open_db
    from agentco.tasks import store
    conn = open_db(cfg)
    mid = store.create(conn, store.dept_id(conn, "research"), "mission", {"mission": "m"})
    cx.log(conn, cx.agent_id(conn, "research", "lead"), None, f"batch_finished #{mid}", "r",
           {"notes": ["skipped design_file task with invalid input: product"]})
    assert "skipped design_file" in lead._last_notes(conn, mid)
    assert lead._last_notes(conn, mid + 1) == "Nothing skipped."


def test_a_lead_sees_only_task_types_its_team_can_run(cfg):
    from agentco.tasks.catalog import catalog_for_prompt
    shop = catalog_for_prompt(cfg.roles_for("shop"))
    assert "- design_file:" in shop and "- web_search:" not in shop


def test_ceo_sees_what_code_refused_on_its_last_wake(cfg):
    from agentco.agents import ceo
    from agentco.agents import context as cx
    from agentco.bootstrap import open_db
    conn = open_db(cfg)
    agent = cx.agent_id(conn, "ceo", "ceo")
    cx.log(conn, agent, None, "owner_answered", "Started a Shop mission.",
           {"notes": ["skipped follow-up of #628: deeper than 1 level(s)", "mission #647 -> finance"]})
    s = ceo._recent_notes(conn, agent)
    assert "NOT DONE by code: skipped follow-up of #628" in s and "mission #647" not in s


def test_ceo_rereads_the_shop_when_the_owner_writes(cfg, monkeypatch):
    from agentco import shop_stats
    refreshed = []
    monkeypatch.setattr(shop_stats, "snapshot", lambda *a, **k: refreshed.append(1))

    class Ceo:
        def complete(self, req):
            data = {"assignments": [], "decisions": [], "note": "ok"}
            return Completion(json.dumps(data), Usage(1, 1), req.model, data=data)

    d = Dispatcher(cfg, {"ollama": Ceo()})
    events.enqueue(d.conn, "owner_direction", {"text": "I posted three listings."})
    d.run_once()
    assert refreshed == [1]


def test_lead_sees_earlier_tasks_its_mission_names(cfg):
    """#825 (2026-12-02): told to fix drafts #773 and #762 from another mission, the lead couldn't read them."""
    from agentco.agents import lead
    from agentco.bootstrap import open_db
    from agentco.tasks import store

    conn = open_db(cfg)
    dept = store.dept_id(conn, "research")
    old_m = store.create(conn, dept, "mission", {"mission": "batch 1"})
    draft = store.create(conn, dept, "listing_draft", {}, parent_id=old_m)
    store.update(conn, draft, status="done", output={"title": "Teacup Mug Gift"})
    other = store.create(conn, store.dept_id(conn, "finance"), "brainstorm", {}, parent_id=old_m)
    mid = store.create(conn, dept, "mission", {"mission": f"Fix draft #{draft} and #{other}; see mission #{old_m}."})
    s = lead._named_tasks(conn, store.get(conn, mid))
    assert "Teacup Mug Gift" in s and f"#{other}" not in s and f"#{old_m} " not in s
    store.update(conn, old_m, status="done", output={"report": "Rewrite 1: Hairstylist Mug title"})
    assert "mission #%d report: Rewrite 1: Hairstylist Mug title" % old_m in lead._named_tasks(conn, store.get(conn, mid))


def test_lead_task_json_with_a_trailing_comma_is_kept(cfg):
    import pytest
    """#914 (12-03): '{...},' (copied from a list) made code skip both listing drafts."""
    from agentco.agents import lead
    assert lead._loads_lenient('{"query": "mug"},') == {"query": "mug"}
    assert lead._loads_lenient(' {"query": "mug"}}] ') == {"query": "mug"}
    with pytest.raises(json.JSONDecodeError):
        lead._loads_lenient('{"query": "mug"} and more')


def test_mission_is_not_closed_when_its_only_new_tasks_were_invalid(cfg):
    """#914: the stuck guard closed the mission before its main step because every new task was skipped."""
    from agentco.tasks import store

    class Lead:
        def complete(self, req):
            data = {"reviews": [], "mission_complete": False, "report": "drafting", "questions_for_ceo": [],
                    "new_tasks": [{"role": "scout", "type": "web_search", "input_json": '{"query": "q"} junk', "why": "w"}]}
            return Completion(json.dumps(data), Usage(1, 1), req.model, data=data)

    d = Dispatcher(cfg, {"ollama": Lead()})
    mid = store.create(d.conn, store.dept_id(d.conn, "research"), "mission", {"mission": "m"})
    store.update(d.conn, mid, attempts=1)
    ev = events.enqueue(d.conn, "batch_finished", {"mission_id": mid})
    d._run(events.claim(d.conn, 1)[0])
    assert store.get(d.conn, mid).status != "done"
    assert d.conn.execute("SELECT COUNT(*) n FROM events WHERE type='batch_finished' AND id>? AND status='pending'",
                          (ev,)).fetchone()["n"] == 1
