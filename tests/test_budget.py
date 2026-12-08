import threading

import pytest

from agentco import budget
from agentco.budget import MICRO, BudgetParked, PaidCallInBuildMode
from agentco.db import connect
from agentco.providers.base import CompletionRequest, Usage
from agentco.providers.fake import FakeProvider

HAIKU = "anthropic/claude-haiku-5-5"
OPUS = "anthropic/claude-opus-5-5"


def _req(model=HAIKU, max_tokens=1000):
    return CompletionRequest(model=model, system="s", messages=[{"role": "user", "content": "hi"}], max_tokens=max_tokens)


def _reserve(conn, cfg, line, usd):
    return budget.gate(conn, cfg, line=line, kind="llm", model=OPUS, estimate_micro=round(usd * MICRO))


def test_cost_math(live_cfg):
    u = Usage(input_tokens=1_000_000, output_tokens=1_000_000)
    assert budget.llm_cost_micro(live_cfg, OPUS, u) == 24 * MICRO
    assert budget.llm_cost_micro(live_cfg, OPUS, u, batch=True) == 12 * MICRO
    assert budget.llm_cost_micro(live_cfg, "ollama/qwen3:8b", u) == 0
    cached = Usage(cache_read_tokens=1_000_000)
    assert budget.llm_cost_micro(live_cfg, OPUS, cached) == round(0.4 * MICRO)


def test_unknown_paid_model_fails_closed(live_cfg):
    with pytest.raises(KeyError, match="no pricing"):
        budget.llm_cost_micro(live_cfg, "anthropic/mystery", Usage(input_tokens=1))


def test_estimate_is_pessimistic(live_cfg):
    req = _req(max_tokens=2000)
    est = budget.estimate_llm_micro(live_cfg, req)
    actual = budget.llm_cost_micro(live_cfg, HAIKU, Usage(input_tokens=5, output_tokens=2000))
    assert est >= actual


def test_build_mode_free_calls_pass_and_paid_calls_are_a_bug(conn, cfg):
    out, cost = budget.gated_complete(conn, cfg, FakeProvider("x"), _req("ollama/qwen3:8b"), line="workers")
    assert cost == 0 and out.text == "x"
    assert conn.execute("SELECT COUNT(*) n FROM ledger").fetchone()["n"] == 0
    with pytest.raises(PaidCallInBuildMode):
        budget.gated_complete(conn, cfg, FakeProvider("x"), _req(HAIKU), line="workers")


def test_settles_actual_cost(live_conn, live_cfg):
    p = FakeProvider("x", usage=Usage(input_tokens=1000, output_tokens=100))
    _, cost = budget.gated_complete(live_conn, live_cfg, p, _req(), line="workers")
    row = live_conn.execute("SELECT cost_micro, reserved, input_tokens FROM ledger").fetchone()
    assert (row["cost_micro"], row["reserved"], row["input_tokens"]) == (cost, 0, 1000)


def test_failed_call_releases_reservation(live_conn, live_cfg):
    with pytest.raises(RuntimeError):
        budget.gated_complete(live_conn, live_cfg, FakeProvider(RuntimeError("api down")), _req(), line="workers")
    assert budget.spent_micro(live_conn, budget.month_key(live_cfg)) == 0


def test_line_cap_parks(live_conn, live_cfg):
    _reserve(live_conn, live_cfg, "lead.shop", 9.5)                   # cap $10
    with pytest.raises(BudgetParked, match="lead.shop cap"):
        _reserve(live_conn, live_cfg, "lead.shop", 1)
    budget.set_line_cap(live_conn, live_cfg, "lead.shop", 15)          # owner raises it
    _reserve(live_conn, live_cfg, "lead.shop", 1)


def test_global_cap_parks_even_with_line_room(live_conn, live_cfg):
    budget.set_line_cap(live_conn, live_cfg, "workers", 200)
    _reserve(live_conn, live_cfg, "workers", 99.5)
    with pytest.raises(BudgetParked, match="monthly cap"):
        _reserve(live_conn, live_cfg, "workers", 1)


def test_brief_reserve_spills_into_ceo_but_not_reverse(live_conn, live_cfg):
    _reserve(live_conn, live_cfg, "ceo", 17)                  # CEO line exhausted
    with pytest.raises(BudgetParked):
        _reserve(live_conn, live_cfg, "ceo", 0.5)             # CEO can't touch the brief reserve
    r = _reserve(live_conn, live_cfg, "brief", 8)             # brief uses its own reserve
    assert r.line == "brief"
    live_conn.execute("DELETE FROM ledger WHERE line='ceo'")
    r = _reserve(live_conn, live_cfg, "brief", 1)             # brief exhausted -> spills into ceo
    assert r.line == "ceo"


def test_kill_switch_blocks_paid_only(live_conn, live_cfg):
    budget.set_kill_switch(live_conn, True)
    with pytest.raises(BudgetParked, match="kill switch"):
        _reserve(live_conn, live_cfg, "workers", 0.01)
    free = budget.gate(live_conn, live_cfg, line="workers", kind="llm", model="ollama/qwen3:8b", estimate_micro=0)
    assert free.id is None


def test_thresholds_fire_once(live_conn, live_cfg):
    r = _reserve(live_conn, live_cfg, "search", 8)            # 80% of $10
    budget.settle(live_conn, live_cfg, r, 8 * MICRO)
    r = _reserve(live_conn, live_cfg, "search", 0.5)
    budget.settle(live_conn, live_cfg, r, round(0.5 * MICRO))
    rows = live_conn.execute("SELECT json_extract(payload_json,'$.threshold') t FROM events WHERE type='budget_threshold'").fetchall()
    assert [r["t"] for r in rows] == [0.75]
    r = _reserve(live_conn, live_cfg, "search", 1.5)
    budget.settle(live_conn, live_cfg, r, round(1.5 * MICRO))
    rows = live_conn.execute("SELECT json_extract(payload_json,'$.threshold') t FROM events WHERE type='budget_threshold'").fetchall()
    assert sorted(r["t"] for r in rows) == [0.75, 1.0]


def test_parallel_reservations_never_overshoot(live_conn, live_cfg):
    parked = []

    def worker():
        c = connect(live_cfg.db_path)
        for _ in range(10):
            try:
                budget.gate(c, live_cfg, line="search", kind="search", model=None, estimate_micro=MICRO)
            except BudgetParked:
                parked.append(1)
        c.close()

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert budget.spent_micro(live_conn, budget.month_key(live_cfg), "search") == 10 * MICRO
    assert len(parked) == 50


def test_spend_ceiling_caps_total_below_monthly_cap(live_cfg, live_conn):
    from agentco import budget as b
    b.set_ceiling(live_conn, 1.0)
    b.gate(live_conn, live_cfg, line="workers", kind="llm", model="anthropic/claude-haiku-5-5", estimate_micro=900_000)
    import pytest as _pt
    with _pt.raises(b.BudgetParked, match="monthly cap"):
        b.gate(live_conn, live_cfg, line="workers", kind="llm", model="anthropic/claude-haiku-5-5", estimate_micro=200_000)
    b.set_ceiling(live_conn, None)
    b.gate(live_conn, live_cfg, line="workers", kind="llm", model="anthropic/claude-haiku-5-5", estimate_micro=200_000)
    row = live_conn.execute("SELECT estimate_micro FROM ledger ORDER BY id LIMIT 1").fetchone()
    assert row["estimate_micro"] == 900_000 and b.summary(live_conn, live_cfg)["ceiling_usd"] is None


def _frozen(monkeypatch, y, m, d):
    from datetime import datetime, timezone
    from agentco import budget as b
    monkeypatch.setattr(b, "utcnow", lambda: datetime(y, m, d, 17, 0, tzinfo=timezone.utc))


def test_daily_pace_spreads_the_month(live_cfg, live_conn, monkeypatch):
    from agentco import budget as b
    live_cfg.budget.pace = True
    _frozen(monkeypatch, 2026, 12, 1)                     # day 1 of 31, one day of slack -> 2/31 of $100
    assert b.pace_allowance_micro(live_conn, live_cfg) == round(100 * b.MICRO * 2 / 31)
    b.gate(live_conn, live_cfg, line="workers", kind="llm", model="anthropic/claude-haiku-5-5", estimate_micro=6_000_000)
    import pytest as _pt
    with _pt.raises(b.BudgetParked, match="daily pace"):
        b.gate(live_conn, live_cfg, line="lead.research", kind="llm", model="anthropic/claude-opus-5-5",
               estimate_micro=1_000_000)
    # the morning brief is never paced
    b.gate(live_conn, live_cfg, line="brief", kind="llm", model="anthropic/claude-opus-5-5", estimate_micro=1_000_000)
    _frozen(monkeypatch, 2026, 12, 2)                     # next day: more room
    b.gate(live_conn, live_cfg, line="lead.research", kind="llm", model="anthropic/claude-opus-5-5",
           estimate_micro=1_000_000)


def test_pace_parks_resume_the_next_day_only(live_cfg, live_conn):
    from datetime import datetime, timezone
    from agentco import decisions, events
    c = live_conn
    paced = events.enqueue(c, "mission_assigned", {"mission_id": 1})
    killed = events.enqueue(c, "mission_assigned", {"mission_id": 2})
    events.enqueue(c, "budget_parked", {"event_id": paced, "line": "lead.research", "reason": "daily pace: ..."})
    events.enqueue(c, "budget_parked", {"event_id": killed, "line": "lead.research", "reason": "kill switch is on"})
    day1 = datetime(2026, 12, 1, 17, tzinfo=timezone.utc)
    assert decisions.new_day(c, live_cfg, day1) == 1          # only the pace park
    assert decisions.new_day(c, live_cfg, day1) == 0          # once per day
    assert decisions.resume_parked(c) == 1                    # the kill-switch park, when the switch is lifted
    assert decisions.resume_parked(c) == 0
    assert decisions.open_rows(c) == []                       # no owner decision for pacing


def test_month_scoped_ceiling_does_not_carry_over(live_cfg, live_conn, monkeypatch):
    from agentco import budget as b
    _frozen(monkeypatch, 2026, 11, 30)
    b.set_ceiling(live_conn, 10.5, "2026-11")
    assert b.monthly_cap_micro(live_conn, live_cfg) == 10_500_000
    _frozen(monkeypatch, 2026, 12, 1)
    assert b.monthly_cap_micro(live_conn, live_cfg) == 100 * b.MICRO
    b.set_ceiling(live_conn, 20)                      # a standing ceiling still applies to any month
    assert b.monthly_cap_micro(live_conn, live_cfg) == 20 * b.MICRO


def test_month_start_resumes_last_months_cap_parks_but_not_kill_switch(live_cfg, live_conn):
    from datetime import datetime, timezone
    from agentco import decisions, events
    c = live_conn
    capped = events.enqueue(c, "batch_finished", {"mission_id": 341})
    killed = events.enqueue(c, "batch_finished", {"mission_id": 342})
    events.enqueue(c, "budget_parked", {"event_id": capped, "line": "lead.research", "reason": "monthly cap reached"})
    events.enqueue(c, "budget_parked", {"event_id": killed, "line": "lead.research", "reason": "kill switch is on"})
    assert decisions.new_day(c, live_cfg, datetime(2026, 11, 30, 23, tzinfo=timezone.utc)) == 0   # same month
    assert decisions.new_day(c, live_cfg, datetime(2026, 12, 1, 12, tzinfo=timezone.utc)) == 1    # new month
    resumed = [r["payload_json"] for r in c.execute("SELECT payload_json FROM events WHERE type='batch_finished' "
                                                    "AND id > ?", (killed,))]
    assert resumed == ['{"mission_id": 341}']


def test_startup_settles_holds_left_by_interrupted_calls_but_keeps_live_batches(live_conn, live_cfg):
    orphan = budget.gate(live_conn, live_cfg, line="workers", kind="llm", model=HAIKU, estimate_micro=5000)
    batch = budget.gate(live_conn, live_cfg, line="ceo", kind="llm", model=OPUS, estimate_micro=7000)
    live_conn.execute("INSERT INTO batches(purpose, state_json, request_json, line, reservation_id, estimate_micro, "
                      "status) VALUES ('brief','{}','{}','ceo',?,7000,'submitted')", (batch.id,))
    assert budget.settle_orphans(live_conn) == 1
    rows = {r["id"]: (r["reserved"], r["cost_micro"]) for r in live_conn.execute("SELECT * FROM ledger")}
    assert rows[orphan.id] == (0, 5000) and rows[batch.id] == (1, 7000)
    assert budget.spent_micro(live_conn, budget.month_key(live_cfg)) == 12000


def test_out_of_credit_turns_kill_switch_on_and_parks(live_conn, live_cfg):
    """12-04: 'credit balance is too low' 400s would fail lead wakes twice and close missions; park instead."""
    class Broke:
        def complete(self, req):
            raise RuntimeError("Error code: 400 - Your credit balance is too low to access the Anthropic API.")
    with pytest.raises(BudgetParked, match="kill switch"):
        budget.gated_complete(live_conn, live_cfg, Broke(), _req(), line="workers")
    assert budget.kill_switch_on(live_conn)
    assert live_conn.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == 0   # reservation released
    budget.set_kill_switch(live_conn, False)
    class Other:
        def complete(self, req):
            raise RuntimeError("Error code: 500 - overloaded")
    with pytest.raises(RuntimeError, match="overloaded"):
        budget.gated_complete(live_conn, live_cfg, Other(), _req(), line="workers")
    assert not budget.kill_switch_on(live_conn)


def test_parked_standups_resume_as_one(live_cfg, live_conn):
    """12-07: each night re-ran every parked stand-up, so they piled up (3, then 6) behind the pace limit."""
    from agentco import decisions, events
    c = live_conn
    for i in range(3):
        ev = events.enqueue(c, "ceo_standup", {"slot": i})
        events.enqueue(c, "budget_parked", {"event_id": ev, "line": "ceo", "reason": "daily pace: ..."})
    ev = events.enqueue(c, "owner_answered", {"decision_id": 1})
    events.enqueue(c, "budget_parked", {"event_id": ev, "line": "ceo", "reason": "daily pace: ..."})
    last = c.execute("SELECT MAX(id) FROM events").fetchone()[0]
    assert decisions.resume_parked(c) == 2
    assert c.execute("SELECT COUNT(*) FROM events WHERE type='ceo_standup' AND id>?", (last,)).fetchone()[0] == 1
