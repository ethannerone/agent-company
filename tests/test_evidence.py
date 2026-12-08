"""Owner evidence on to-dos: notes + screenshots go to the vault, wake the CEO, and stay in its context."""
import base64
import json

import pytest
from fastapi.testclient import TestClient

from agentco import budget, decisions, events, vault
from agentco.agents.ceo import _owner_guidance
from agentco.api import state
from agentco.api.app import create_app
from agentco.dispatcher import Dispatcher
from agentco.providers.base import Completion, CompletionRequest, Usage

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


def test_evidence_saves_files_and_note_finishes_todo_and_wakes_ceo(conn, cfg):
    tid = decisions.add_todo(conn, "Browse Etsy for planners", title="Browse Etsy")
    eid = decisions.add_evidence(conn, cfg, tid, "Popular now: planners at $0.91-$6.60", [("image/png", PNG)])
    todo = decisions.get_todo(conn, tid)
    assert todo["status"] == "done"
    e = decisions.evidence_for(conn, tid)[0]
    files = json.loads(e["files_json"])
    assert len(files) == 1 and vault._abs(cfg, files[0]["path"]).read_bytes() == PNG
    fm, body = vault.read(cfg, e["note_path"])
    assert fm["source"] == "owner-reported" and "$0.91-$6.60" in body and "![[" in body
    ev = conn.execute("SELECT payload_json FROM events WHERE type='owner_evidence'").fetchone()
    assert json.loads(ev["payload_json"]) == {"todo_id": tid, "evidence_id": eid}
    # A finished to-do still takes more evidence (the owner forgot something).
    decisions.add_evidence(conn, cfg, tid, "one more note")
    assert len(decisions.evidence_for(conn, tid)) == 2


@pytest.mark.parametrize("text,images,msg", [
    ("", [], "nothing to add"),
    ("x", [("application/pdf", b"%PDF")], "unsupported"),
    ("x", [("image/png", b"0" * 5_000_001)], "limit is 5 MB"),
    ("x", [("image/png", b"")], "empty"),
])
def test_evidence_rejects_bad_input(conn, cfg, text, images, msg):
    tid = decisions.add_todo(conn, "t")
    with pytest.raises(decisions.EvidenceError, match=msg):
        decisions.add_evidence(conn, cfg, tid, text, images)
    assert decisions.get_todo(conn, tid)["status"] == "open"


def test_ceo_sees_screenshots_and_its_digest_is_kept(live_cfg):
    seen = []

    class Ceo:
        def complete(self, req):
            seen.append(req.messages[0]["content"])
            data = {"assignments": [{"department": "research", "mission": "Price printables using owner data"}],
                    "decisions": [], "note": "used owner evidence",
                    "evidence_digest": "Digital planner, 4.7 stars (6.5k), $0.91 (60% off), Popular now"}
            return Completion(json.dumps(data), Usage(10, 10), req.model, data=data)

    d = Dispatcher(live_cfg, {"anthropic": Ceo()})
    d.handlers = {"owner_evidence": d.handlers["owner_evidence"]}
    tid = decisions.add_todo(d.conn, "Browse Etsy")
    decisions.add_evidence(d.conn, live_cfg, tid, "planners sell cheap", [("image/png", PNG)])
    d.run_once()
    content = seen[0]
    assert isinstance(content, list) and content[0]["type"] == "text"
    assert "owner-reported (to-do #" in content[0]["text"] and "planners sell cheap" in content[0]["text"]
    assert content[1]["type"] == "image" and base64.b64decode(content[1]["source"]["data"]) == PNG
    e = decisions.evidence_for(d.conn, tid)[0]
    assert e["digest"].startswith("Digital planner")
    assert "Digital planner, 4.7 stars" in _owner_guidance(d.conn)
    assert d.conn.execute("SELECT COUNT(*) n FROM tasks WHERE type='mission'").fetchone()["n"] == 1


def test_estimate_counts_an_image_as_tokens_not_base64(live_cfg):
    big = base64.b64encode(b"0" * 3_000_000).decode()
    img = [{"type": "text", "text": "hi"}, {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": big}}]
    req = CompletionRequest("anthropic/claude-opus-5-5", "s", [{"role": "user", "content": img}], max_tokens=100)
    plain = CompletionRequest("anthropic/claude-opus-5-5", "s", [{"role": "user", "content": "hi"}], max_tokens=100)
    est, base = budget.estimate_llm_micro(live_cfg, req), budget.estimate_llm_micro(live_cfg, plain)
    assert base < est < base + 50_000  # an image is ~1.6k tokens (well under $0.05), not 4M characters


def test_api_evidence_endpoint_and_desk(cfg, monkeypatch):
    monkeypatch.delenv("UI_TOKEN", raising=False)
    client = TestClient(create_app(cfg))
    from agentco.bootstrap import open_db
    db = open_db(cfg)
    tid = decisions.add_todo(db, "Browse Etsy")
    fp = state.fingerprint(db)
    url = "data:image/png;base64," + base64.b64encode(PNG).decode()
    r = client.post(f"/api/todos/{tid}/evidence", json={"text": "found it", "images": [url]})
    assert r.status_code == 200 and r.json()["ok"]
    assert state.fingerprint(db) != fp
    desk = client.get("/api/rooms/owner").json()
    done = next(t for t in desk["done"] if t["id"] == tid)
    assert done["evidence"][0]["screenshots"] == 1 and done["evidence"][0]["read"] is False
    assert client.post(f"/api/todos/{tid}/evidence", json={"text": ""}).status_code == 400
    assert client.post(f"/api/todos/{tid}/evidence", json={"images": ["nope"]}).status_code == 400
    db.close()
