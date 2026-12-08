"""M5: office API. Every status the UI shows must match the DB."""
import json

import pytest
from fastapi.testclient import TestClient

from agentco import budget, decisions, events, vault
from agentco.api import state
from agentco.api.app import create_app
from agentco.bootstrap import open_db
from agentco.tasks import store


@pytest.fixture
def client(cfg, monkeypatch):
    monkeypatch.delenv("UI_TOKEN", raising=False)
    return TestClient(create_app(cfg))


@pytest.fixture
def db(cfg):
    c = open_db(cfg)
    yield c
    c.close()


def _agent(snap, **kw):
    return next(a for a in snap["agents"] if all(a[k] == v for k, v in kw.items()))


def test_snapshot_statuses_match_db(client, cfg, db):
    dept = store.dept_id(db, "research")
    tid = store.create(db, dept, "fetch_summarize", {"url": "https://www.example.com/a"}, tier="haiku",
                       agent_id=store.role_agent_id(db, "reader"))
    store.update(db, tid, status="running")
    reader = store.role_agent_id(db, "reader")
    db.execute("UPDATE agents SET status='working', current_task_id=? WHERE id=?", (tid, reader))

    snap = client.get("/api/state").json()
    a = _agent(snap, role_key="reader")
    assert a["status"] == "working" and a["bubble"] == "fetch_summarize: example.com (haiku)"
    assert _agent(snap, department="development", role="lead")["status"] == "asleep"  # dormant department
    research = next(d for d in snap["departments"] if d["key"] == "research")
    assert research["open_tasks"] == 1 and research["headcount"] == 6

    store.update(db, tid, status="escalated", tier="sonnet")
    snap = client.get("/api/state").json()
    assert _agent(snap, role_key="reader")["status"] == "escalated"
    assert _agent(snap, role_key="reader")["bubble"] == "escalated to sonnet"

    decisions.create(db, cfg, question="Go?", options=["y"])
    db.execute("UPDATE agents SET status='waiting_owner' WHERE role='ceo'")
    snap = client.get("/api/state").json()
    ceo = _agent(snap, role="ceo")
    assert ceo["status"] == "waiting_owner" and ceo["bubble"] == "1 decision for you"
    assert snap["decisions"][0]["question"] == "Go?" and snap["mode"] == "build"


def test_fingerprint_changes_with_db(db):
    fp = state.fingerprint(db)
    assert state.fingerprint(db) == fp
    db.execute("UPDATE agents SET status='working' WHERE role='ceo'")
    assert state.fingerprint(db) != fp


def test_rooms(client, db):
    dept = store.dept_id(db, "research")
    mid = store.create(db, dept, "mission", {"mission": "Find side hustles"})
    store.create(db, dept, "brainstorm", {"topic": "side hustles"}, parent_id=mid, agent_id=store.role_agent_id(db, "scout"))
    r = client.get("/api/rooms/research").json()
    assert r["kind"] == "department" and r["budget"]["lead_line"]["cap_usd"] == 25
    labels = [t["label"] for t in r["tasks"]]
    assert "Find side hustles" in labels and "brainstorm: side hustles" in labels
    assert next(t for t in r["tasks"] if t["type"] == "brainstorm")["agent"] == "Pip"
    assert client.get("/api/rooms/ceo").json()["kind"] == "ceo"
    assert client.get("/api/rooms/boardroom").json()["kind"] == "boardroom"
    assert client.get("/api/rooms/nope").status_code == 404


def test_answer_decision_from_ui(client, cfg, db):
    did = decisions.create(db, cfg, question="Pursue it?", options=["yes", "no"])
    assert client.post(f"/api/decisions/{did}/answer", json={"text": " "}).status_code == 400
    assert client.post(f"/api/decisions/{did}/answer", json={"text": "1"}).json() == {"ok": True}
    assert client.post(f"/api/decisions/{did}/answer", json={"text": "1"}).status_code == 409
    assert db.execute("SELECT 1 FROM events WHERE type='owner_answered'").fetchone()
    row = decisions.get(db, did)
    assert row["answer"] == "1" and vault.read(cfg, row["vault_path"])[0]["answered_via"] == "ui"


def test_kill_switch_and_todos(client, db):
    assert client.post("/api/kill", json={"on": True}).json() == {"kill_switch": True}
    assert budget.kill_switch_on(db) and client.get("/api/state").json()["budget"]["kill_switch"]
    client.post("/api/kill", json={"on": False})
    assert not budget.kill_switch_on(db)
    tid = decisions.add_todo(db, "Open an Etsy shop")
    assert client.post(f"/api/todos/{tid}/done").json() == {"ok": True}
    assert client.post(f"/api/todos/{tid}/done").status_code == 409


def test_report_body(client, cfg, db):
    path, _ = vault.write_once(db, cfg, "brief", "d", vault.BRIEFS, "2026-12-01 Morning brief", {"type": "brief"}, "# Hi\n- a")
    rid = db.execute("INSERT INTO reports(kind, department_id, period, vault_path) VALUES ('brief', 1, '2026-12-01', ?)",
                     (path,)).lastrowid
    r = client.get(f"/api/reports/{rid}").json()
    assert r["body"].startswith("# Hi") and r["frontmatter"] == {"type": "brief"}
    assert client.get("/api/reports/999").status_code == 404


def test_stream_sends_snapshot(client):
    with client.stream("GET", "/api/stream?limit=1") as r:
        assert r.headers["content-type"].startswith("text/event-stream")
        text = "".join(r.iter_text())
    assert text.startswith("event: state\ndata: ")
    snap = json.loads(text.split("data: ", 1)[1])
    assert snap["company"] == "Agent Company" and len(snap["agents"]) >= 9


def test_static_ui_served(client):
    assert "Agent Company" in client.get("/").text
    assert client.get("/web/vendor/phaser.min.js").status_code == 200
    r = client.get("/web/office.js")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"


def test_token_gate(cfg, monkeypatch):
    monkeypatch.setenv("UI_TOKEN", "s3cret")
    c = TestClient(create_app(cfg))
    assert c.get("/api/state").status_code == 401
    assert c.get("/api/state", headers={"x-token": "s3cret"}).status_code == 200
    r = c.get("/?token=s3cret", follow_redirects=False)
    assert r.status_code == 303 and "agentco_token" in r.headers["set-cookie"]
    assert c.get("/api/state").status_code == 200  # cookie kept by the client


def test_stream_pushes_again_when_db_changes(client, cfg):
    import threading
    import time

    from agentco.db import connect

    def change():
        time.sleep(0.5)
        c = connect(cfg.db_path)
        c.execute("UPDATE agents SET status='working' WHERE role='ceo'")
        c.close()

    threading.Thread(target=change).start()
    with client.stream("GET", "/api/stream?limit=2") as r:
        chunks = [json.loads(part.split("data: ", 1)[1]) for part in "".join(r.iter_text()).split("\n\n") if "data: " in part]
    assert len(chunks) == 2
    assert chunks[0]["version"] != chunks[1]["version"]
    assert _agent(chunks[1], role="ceo")["status"] == "working"


def test_escalation_becomes_a_moment(client, db):
    dept = store.dept_id(db, "research")
    tid = store.create(db, dept, "brainstorm", {"topic": "t"}, agent_id=store.role_agent_id(db, "scout"))
    store.record_attempt(db, tid, "local", "ollama/qwen3:8b", False, "check failed", 0)
    m = client.get("/api/state").json()["moments"]
    assert m[-1]["kind"] == "escalation" and m[-1]["agent_id"] == store.role_agent_id(db, "scout")
    assert m[-1]["department"] == "research"


def test_desk_puts_blocking_items_first(client, cfg, db):
    decisions.create(db, cfg, question="Nice to know?", options=["a"])
    decisions.create(db, cfg, question="Pick an image tool?", options=["a"], blocking="Finance can't model costs.")
    decisions.add_todo(db, "Read the clause and reply a/b/c/d.", title="Check your contract", blocking="Selling waits on it.")
    decisions.add_todo(db, "Long text. With details (and more).")
    d = client.get("/api/rooms/owner").json()
    assert [x["type"] for x in d["blocking"]] == ["decision", "todo"]
    assert d["blocking"][1]["title"] == "Check your contract"
    assert [x["question"] for x in d["decisions"]] == ["Nice to know?"]
    assert d["todos"][0]["title"] == "Long text."
    assert client.get("/api/state").json()["desk"] == {"blocking": 2, "decisions": 2, "todos": 2}


def test_status_line_explains_quiet_working_and_paused(client, db):
    st = client.get("/api/state").json()["status"]
    assert st["state"] == "idle" and st["text"].startswith("Quiet. Next: ")
    store.create(db, store.dept_id(db, "research"), "mission", {"mission": "m"})
    st = client.get("/api/state").json()["status"]
    assert st["state"] == "working" and st["text"].startswith("1 mission in progress")
    budget.set_kill_switch(db, True)
    assert client.get("/api/state").json()["status"]["state"] == "paused"
