"""Watch the office come alive with no models and no spending.

Runs the dispatcher with a slowed-down scripted provider against a throwaway database and
vault (in a temp folder), plus the office UI, then plays a day: owner direction -> CEO ->
Research plans tasks -> workers (one fails and walks to the lead) -> lead review ->
mission report -> CEO decision -> reports -> morning brief.

    .venv/bin/python scripts/demo.py [--port 8001] [--speed 1.0]

Open http://localhost:8001/ and watch. Ctrl+C stops it; the temp data is left for a look.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import tempfile
import threading
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentco import events  # noqa: E402
from agentco.config import Config  # noqa: E402
from agentco.db import connect  # noqa: E402
from agentco.dispatcher import Dispatcher, build_tools  # noqa: E402
from agentco.providers.base import Completion, Usage  # noqa: E402

TOPICS = ["printable planners", "local photography", "resume reviews"]


class SlowScript:
    """Scripted replies with a delay so the office shows each step."""

    def __init__(self, delay: float):
        self.delay = delay
        self.failed_once = False

    def complete(self, req):
        time.sleep(self.delay)
        system, user = req.system, req.messages[0]["content"]
        role = "ceo" if system.startswith("# Role: CEO") else "lead" if system.startswith("# Role: Department Lead") else "worker"
        if role == "ceo" and "Write the company daily report" in user:
            data = {"summary": "Research closed its first scan: three candidate side hustles to score next.",
                    "highlights": [], "priorities_tomorrow": ["Score the three ideas"], "risks": ["No sourced income data yet"]}
        elif role == "ceo" and "Write the morning brief" in user:
            data = {"headline": "First scan done: three ideas, one decision waits for you.",
                    "top_items": ["Research found 3 candidates (no evidence on income yet)"], "urgent": []}
        elif role == "ceo" and "The owner says" in user:
            data = {"assignments": [{"department": "research", "mission": "Brainstorm low-capital side hustles"}],
                    "decisions": [], "note": "Sent to Research."}
        elif role == "ceo" and "closed mission" in user:
            data = {"assignments": [], "note": "Ask the owner which to score.", "decisions": [{
                "question": "Score all three ideas next, or pick one?", "context": "Research brainstormed 3 ideas.",
                "options": ["Score all three", "Only printable planners"], "recommendation": "Score all three",
                "cost_risk": "About $0.05 of worker time"}]}
        elif role == "ceo":
            data = {"assignments": [], "decisions": [], "note": "Noted."}
        elif role == "lead" and "department report" in user:
            data = {"summary": "A first brainstorm; nothing verified yet.", "done": ["Brainstormed 3 topics"],
                    "findings": [], "next": ["Score the ideas"], "blockers": []}
        elif role == "lead" and "Plan this mission" in user:
            data = {"reviews": [], "mission_complete": False, "report": "planned", "questions_for_ceo": [],
                    "new_tasks": [{"role": "scout", "type": "brainstorm", "why": "w",
                                   "input_json": json.dumps({"topic": t, "count": 3})} for t in TOPICS]}
        elif role == "lead":
            ids = [int(x.split()[0]) for x in user.split("task #")[1:]]
            data = {"reviews": [{"task_id": i, "accept": True, "reason": "fine"} for i in ids], "new_tasks": [],
                    "mission_complete": True, "report": "Three candidate ideas. [TBD: no evidence] on income.",
                    "questions_for_ceo": ["Should we score all three?"]}
        else:
            n = 3
            if not self.failed_once and "resume" in user:
                self.failed_once, n = True, 1  # too few ideas -> check fails -> escalates (walks to the lead)
            data = {"ideas": [{"name": f"idea {i}", "description": "d", "why_it_might_work": "w"} for i in range(n)]}
        return Completion(json.dumps(data), Usage(100, 50), req.model, data=data)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8001)
    ap.add_argument("--speed", type=float, default=1.0, help="seconds per model call")
    ap.add_argument("--dir", help="data folder (default: a new temp folder)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.WARNING)

    data = Path(args.dir or tempfile.mkdtemp(prefix="agentco-demo-"))
    raw = yaml.safe_load((ROOT / "config.example.yaml").read_text())
    raw.update(db_path=str(data / "demo.db"), vault_path=str(data / "vault"))
    cfg = Config.model_validate(raw)
    print(f"demo data: {data}\noffice:    http://localhost:{args.port}/")

    import uvicorn
    from agentco.api.app import create_app
    server = uvicorn.Server(uvicorn.Config(create_app(cfg), host="127.0.0.1", port=args.port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()

    d = Dispatcher(cfg, {"ollama": SlowScript(args.speed)}, tools=build_tools(cfg, offline=True))
    threading.Thread(target=play_day, args=(cfg,), daemon=True).start()
    try:
        d.run_forever()  # main thread: the dispatcher's DB connection belongs to it
    except KeyboardInterrupt:
        d.stop()


def play_day(cfg) -> None:
    conn = connect(cfg.db_path)  # this thread's own connection
    time.sleep(4)
    events.enqueue(conn, "owner_direction", {"text": "Find low-capital ways to make money"})
    while conn.execute("SELECT COUNT(*) n FROM events WHERE status IN ('pending','claimed')").fetchone()["n"] \
            or not conn.execute("SELECT 1 FROM decisions").fetchone():
        time.sleep(1)
    for ev, payload in (("dept_report", {"department": "research"}), ("ceo_daily_report", {}), ("morning_brief", {})):
        time.sleep(3)
        eid = events.enqueue(conn, ev, payload)
        while conn.execute("SELECT status FROM events WHERE id=?", (eid,)).fetchone()["status"] in ("pending", "claimed"):
            time.sleep(1)
    print("day played; answer the decision in the CEO Office to see the CEO wake. Ctrl+C to stop.", flush=True)


if __name__ == "__main__":
    main()
