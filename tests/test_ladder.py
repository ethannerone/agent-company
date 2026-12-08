"""Escalation paths. Live-mode config so each tier is distinguishable by vendor/model:
local -> ollama fake, haiku/sonnet -> anthropic fake (routed by model name)."""
import threading

import pytest

from agentco import budget, ladder
from agentco.bootstrap import open_db
from agentco.budget import BudgetParked
from agentco.dispatcher import Context
from agentco.tasks import store
from agentco.tasks.catalog import CATALOG, TBD

GOOD_IDEAS = {"ideas": [{"name": f"idea {i}", "description": "d", "why_it_might_work": "w"} for i in range(3)]}
SHORT_IDEAS = {"ideas": GOOD_IDEAS["ideas"][:1]}


class TierFake:
    """Fake provider whose reply depends on the tier (model) being called."""

    def __init__(self, by_model: dict):
        self.by_model = {k: list(v) if isinstance(v, list) else [v] for k, v in by_model.items()}
        self.calls: list[str] = []

    def complete(self, req):
        from agentco.providers.base import Completion, Usage
        self.calls.append(req.model)
        queue = self.by_model[req.model]
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(reply, Exception):
            raise reply
        return Completion(str(reply), Usage(100, 50), req.model, data=reply if isinstance(reply, dict) else None)


LOCAL, HAIKU, SONNET = "ollama/qwen3:8b", "anthropic/claude-haiku-5-5", "anthropic/claude-sonnet-5-5"


@pytest.fixture
def make(live_cfg):
    conn = open_db(live_cfg)

    def _make(by_model, task_type="brainstorm", inp=None):
        fake = TierFake(by_model)
        ctx = Context(live_cfg, conn, {"ollama": fake, "anthropic": fake}, threading.Lock())
        tid = store.create(conn, store.dept_id(conn, "research"), task_type, inp or {"topic": "t", "count": 3})
        return ctx, fake, tid

    yield _make
    conn.close()


def test_success_at_start_tier(make):
    ctx, fake, tid = make({HAIKU: GOOD_IDEAS})
    r = ladder.run_task(ctx, tid)
    assert (r.status, r.tier) == ("done", "haiku") and fake.calls == [HAIKU]
    assert store.get(ctx.conn, tid).output["ideas"][0]["name"] == "idea 0"


def test_check_failure_escalates_one_tier(make):
    ctx, fake, tid = make({HAIKU: SHORT_IDEAS, SONNET: GOOD_IDEAS})
    r = ladder.run_task(ctx, tid)
    assert (r.status, r.tier) == ("done", "sonnet") and fake.calls == [HAIKU, SONNET]
    attempts = ctx.conn.execute("SELECT tier, ok, failure_reason FROM task_attempts ORDER BY id").fetchall()
    assert [a["tier"] for a in attempts] == ["haiku", "sonnet"] and "asked for 3" in attempts[0]["failure_reason"]


def test_schema_failure_escalates_with_feedback(make):
    ctx, fake, tid = make({HAIKU: {"wrong": 1}, SONNET: GOOD_IDEAS})
    assert ladder.run_task(ctx, tid).tier == "sonnet"


def test_all_tiers_fail_is_exhausted(make):
    ctx, fake, tid = make({LOCAL: {"x": 1}, HAIKU: {"x": 1}, SONNET: {"x": 1}})
    r = ladder.run_task(ctx, tid, start_tier="local")
    assert r.status == "exhausted" and fake.calls == [LOCAL, HAIKU, SONNET]
    assert store.get(ctx.conn, tid).status == "exhausted"


def test_transient_error_retries_same_tier_once(make):
    ctx, fake, tid = make({HAIKU: [RuntimeError("503"), GOOD_IDEAS]})
    assert ladder.run_task(ctx, tid).tier == "haiku" and fake.calls == [HAIKU, HAIKU]


def test_consensus_disagreement_escalates(make):
    base = {"name": "n", "startup_cost_usd": TBD, "owner_hours_per_week": TBD, "time_to_first_dollar": TBD,
            "monthly_income_range_usd": TBD, "automation_potential": "low", "evidence_strength": "none",
            "evidence": [TBD], "opinion": "o"}
    lo, hi = {**base, "risk": "low"}, {**base, "risk": "high"}
    tt = CATALOG["score_opportunity"]
    old = tt.consensus
    tt.consensus = lambda a, b: a.risk == b.risk
    try:
        ctx, fake, tid = make({HAIKU: [lo, hi], SONNET: lo}, "score_opportunity", {"opportunity": "x"})
        r = ladder.run_task(ctx, tid)
    finally:
        tt.consensus = old
    assert r.tier == "sonnet" and fake.calls == [HAIKU, HAIKU, SONNET, SONNET]


def test_unsourced_claim_fails_check(make):
    bad = {"name": "n", "startup_cost_usd": "$50", "owner_hours_per_week": "5", "time_to_first_dollar": "1 week",
           "monthly_income_range_usd": "$500-$2000", "risk": "low", "automation_potential": "high",
           "evidence_strength": "strong", "evidence": ["Sellers make $2k/month"], "opinion": "o"}
    ctx, fake, tid = make({HAIKU: bad, SONNET: bad}, "score_opportunity", {"opportunity": "x"})
    r = ladder.run_task(ctx, tid)
    assert r.status == "exhausted" and "neither a source URL" in r.reason


def test_over_budget_falls_back_to_local_draft(make):
    ctx, fake, tid = make({LOCAL: GOOD_IDEAS, HAIKU: GOOD_IDEAS})
    budget.set_kill_switch(ctx.conn, True)
    r = ladder.run_task(ctx, tid)
    assert r.drafted_by_local and r.tier == "local" and fake.calls == [LOCAL]
    assert store.get(ctx.conn, tid).output["drafted_by_local"] is True


def test_over_budget_and_local_fails_parks(make):
    ctx, fake, tid = make({LOCAL: {"x": 1}, HAIKU: GOOD_IDEAS})
    budget.set_kill_switch(ctx.conn, True)
    with pytest.raises(BudgetParked):
        ladder.run_task(ctx, tid)
    assert store.get(ctx.conn, tid).status == "parked"


def test_next_tier():
    assert [ladder.next_tier(t) for t in (None, "local", "haiku", "sonnet")] == ["local", "haiku", "sonnet", None]


def test_live_mode_starts_local_tasks_on_haiku(make):
    ctx, fake, tid = make({HAIKU: {"summary": "s", "key_points": []}}, "summarize", {"text": "hello"})
    assert ladder.run_task(ctx, tid).tier == "haiku" and fake.calls == [HAIKU]


def test_build_mode_starts_local_tasks_locally(cfg):
    conn = open_db(cfg)
    fake = TierFake({LOCAL: {"summary": "s", "key_points": []}})
    ctx = Context(cfg, conn, {"ollama": fake}, threading.Lock())
    tid = store.create(conn, store.dept_id(conn, "research"), "summarize", {"text": "hello"})
    assert ladder.run_task(ctx, tid).tier == "local"
