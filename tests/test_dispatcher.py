from datetime import datetime
from zoneinfo import ZoneInfo

from agentco import budget, events
from agentco.dispatcher import Dispatcher, default_handlers
from agentco.providers.fake import FakeProvider


def _status(d, eid):
    return d.conn.execute("SELECT status FROM events WHERE id=?", (eid,)).fetchone()["status"]


def test_ping_runs_through_fake_provider(cfg):
    fake = FakeProvider("pong")
    d = Dispatcher(cfg, {"ollama": fake})
    eid = events.enqueue(d.conn, "ping", {"text": "hello"})
    assert d.run_once()[eid] == "done"
    assert fake.calls[0].model == "ollama/qwen3:8b"


def test_handler_error_retries_once_then_fails(cfg):
    calls = []

    def boom(ctx, ev):
        calls.append(ev.attempts)
        raise ValueError("bad")

    d = Dispatcher(cfg, {}, handlers={"boom": boom})
    eid = events.enqueue(d.conn, "boom")
    d.run_once()
    assert calls == [1, 2] and _status(d, eid) == "failed"


def test_unknown_event_type_fails(cfg):
    d = Dispatcher(cfg, {}, handlers={})
    eid = events.enqueue(d.conn, "mystery")
    d.run_once()
    assert _status(d, eid) == "failed"


def test_parked_call_becomes_budget_parked_event(live_cfg):
    d = Dispatcher(live_cfg, {"anthropic": FakeProvider("x")})
    budget.set_kill_switch(d.conn, True)
    eid = events.enqueue(d.conn, "ping")
    d.run_once()
    assert _status(d, eid) == "done"
    parked = d.conn.execute("SELECT payload_json FROM events WHERE type='budget_parked'").fetchone()
    assert parked and "kill switch" in parked["payload_json"]


def test_scheduled_events_are_acknowledged(cfg):
    d = Dispatcher(cfg, {}, handlers=default_handlers())
    results = d.run_once(datetime(2026, 12, 2, 6, 31, tzinfo=ZoneInfo("America/New_York")))
    assert results and set(results.values()) == {"done"}
