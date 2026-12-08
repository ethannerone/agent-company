"""Build-mode tests against the real local model. Run with: pytest -m ollama (slow)."""
import json
import threading

import pytest

from agentco import events, ladder
from agentco.bootstrap import open_db
from agentco.dispatcher import Context, Dispatcher, build_providers, build_tools
from agentco.tasks import store

pytestmark = pytest.mark.ollama


def test_worker_task_on_local_model(cfg):
    conn = open_db(cfg)
    ctx = Context(cfg, conn, build_providers(cfg), threading.Lock(), build_tools(cfg, offline=True))
    tid = store.create(conn, store.dept_id(conn, "research"), "brainstorm",
                       {"topic": "low-capital weekend side businesses", "count": 4})
    r = ladder.run_task(ctx, tid)
    assert r.status == "done", r.reason
    assert len(r.output["ideas"]) >= 4


def test_fetch_summarize_on_local_model(cfg):
    conn = open_db(cfg)
    ctx = Context(cfg, conn, build_providers(cfg), threading.Lock(), build_tools(cfg, offline=True))
    tid = store.create(conn, store.dept_id(conn, "research"), "fetch_summarize",
                       {"url": "https://fixtures.agentco.test/pod-economics", "focus": "costs"})
    r = ladder.run_task(ctx, tid)
    assert r.status == "done", r.reason  # quotes really appear on the page, or it would have escalated


def test_full_loop_on_local_model(cfg):
    d = Dispatcher(cfg, build_providers(cfg), tools=build_tools(cfg, offline=True))
    events.enqueue(d.conn, "owner_direction",
                   {"text": "Brainstorm a few low-capital side businesses I could run on weekends. Keep it small: "
                            "one research mission with at most two worker tasks."})
    for _ in range(60):
        if not d.run_once():
            break
    rows = d.conn.execute("SELECT type, status, last_error FROM events").fetchall()
    failed = [dict(r) for r in rows if r["status"] == "failed"]
    assert not failed, failed
    m = d.conn.execute("SELECT * FROM tasks WHERE type='mission'").fetchone()
    assert m is not None and m["status"] == "done"
    print("\nREPORT:", json.loads(m["output_json"])["report"])
