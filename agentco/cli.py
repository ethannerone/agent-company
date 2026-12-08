"""Owner/dev helpers.

  python -m agentco.cli enqueue ping '{"text": "hello"}'
  python -m agentco.cli budget
  python -m agentco.cli kill on|off
  python -m agentco.cli events [--limit 20]
  python -m agentco.cli direct "Find low-capital ways to make money"   # owner -> CEO
  python -m agentco.cli missions                                       # missions + their tasks
  python -m agentco.cli log [--limit 20]                               # what agents decided
  python -m agentco.cli decisions                                      # open decisions
  python -m agentco.cli answer 3 "yes, go ahead"                       # answer decision #3 (or use the vault note)
  python -m agentco.cli todos | done 2                                 # owner to-dos
  python -m agentco.cli evidence 12 "what I found" --file shot.png    # send notes/screenshots for to-do #12
  python -m agentco.cli report research|ceo|brief                      # run a report now (dispatcher picks it up)
  python -m agentco.cli scan                                           # check the vault inbox + decision notes now
  python -m agentco.cli ceiling 15 | off                               # cap total monthly spend below $100 (tuning)
  python -m agentco.cli usage [--month 2026-12]                        # spend by model/line/task type, estimate vs actual
  python -m agentco.cli etsy-test "funny cat mug"                      # one live Etsy API search (free): raw fields + summary
"""
from __future__ import annotations

import argparse
import json

from . import budget, decisions, events, vault, watcher
from .bootstrap import open_db
from .config import load


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Agent Company helpers")
    ap.add_argument("--config", default="config.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("enqueue")
    e.add_argument("type")
    e.add_argument("payload", nargs="?", default="{}")
    sub.add_parser("budget")
    k = sub.add_parser("kill")
    k.add_argument("state", choices=["on", "off"])
    ls = sub.add_parser("events")
    ls.add_argument("--limit", type=int, default=20)
    d = sub.add_parser("direct")
    d.add_argument("text")
    sub.add_parser("missions")
    lg = sub.add_parser("log")
    lg.add_argument("--limit", type=int, default=20)
    sub.add_parser("decisions")
    an = sub.add_parser("answer")
    an.add_argument("id", type=int)
    an.add_argument("text")
    sub.add_parser("todos")
    dn = sub.add_parser("done")
    dn.add_argument("id", type=int)
    ev = sub.add_parser("evidence")
    ev.add_argument("id", type=int)
    ev.add_argument("text", nargs="?", default="")
    ev.add_argument("--file", action="append", default=[], help="a screenshot (repeatable)")
    rp = sub.add_parser("report")
    rp.add_argument("which", help="a department key, 'ceo', or 'brief'")
    sub.add_parser("scan")
    ce = sub.add_parser("ceiling")
    ce.add_argument("usd", help="dollars, or 'off'")
    ce.add_argument("--this-month", action="store_true", help="apply only to the current month")
    et = sub.add_parser("etsy-test")
    et.add_argument("keywords")
    us = sub.add_parser("usage")
    us.add_argument("--month")
    args = ap.parse_args(argv)

    cfg = load(args.config)
    conn = open_db(cfg)
    if args.cmd == "enqueue":
        print(f"event {events.enqueue(conn, args.type, json.loads(args.payload))} queued")
    elif args.cmd == "budget":
        print(json.dumps(budget.summary(conn, cfg), indent=2))
    elif args.cmd == "kill":
        budget.set_kill_switch(conn, args.state == "on")
        print(f"kill switch {args.state}")
        if args.state == "off":
            print(f"resumed {decisions.resume_parked(conn)} parked item(s)")
    elif args.cmd == "events":
        for r in conn.execute("SELECT id, type, status, attempts, due_at, last_error FROM events ORDER BY id DESC LIMIT ?",
                              (args.limit,)):
            print(f"{r['id']:>5} {r['type']:<20} {r['status']:<8} try={r['attempts']} due={r['due_at']} {r['last_error'] or ''}")
    elif args.cmd == "direct":
        print(f"event {events.enqueue(conn, 'owner_direction', {'text': args.text})} queued for the CEO")
    elif args.cmd == "missions":
        for m in conn.execute("SELECT t.*, d.key dept FROM tasks t JOIN departments d ON d.id=t.department_id "
                              "WHERE t.type='mission' ORDER BY t.id"):
            print(f"mission #{m['id']} [{m['dept']}, {m['status']}] {json.loads(m['input_json'])['mission']}")
            for k in conn.execute("SELECT * FROM tasks WHERE parent_id=? ORDER BY id", (m["id"],)):
                print(f"   task #{k['id']} {k['type']:<18} {k['status']:<9} tier={k['tier']}  {k['progress_note'] or ''}")
            if m["output_json"]:
                print("   REPORT:", json.loads(m["output_json"]).get("report", "")[:2000])
    elif args.cmd == "log":
        for r in conn.execute("SELECT l.*, a.name FROM agent_log l JOIN agents a ON a.id=l.agent_id "
                              "ORDER BY l.id DESC LIMIT ?", (args.limit,)):
            print(f"{r['created_at'][:19]} {r['name']:<18} {r['trigger']:<24} ${r['cost_micro'] / 1e6:.4f}  {r['summary']}")
    elif args.cmd == "decisions":
        for r in decisions.open_rows(conn):
            print(f"#{r['id']} [{r['kind']}] {r['question']}")
            for i, o in enumerate(decisions.options(r), 1):
                print(f"     {i}. {o}")
            print(f"     recommended: {r['recommendation']}   note: {r['vault_path']}")
    elif args.cmd == "answer":
        ok = decisions.answer(conn, cfg, args.id, args.text, via="cli")
        print(f"decision #{args.id} answered" if ok else f"decision #{args.id} is not open")
    elif args.cmd == "todos":
        for t in decisions.open_todos(conn):
            print(f"#{t['id']} {t['text']}")
    elif args.cmd == "evidence":
        import mimetypes
        from pathlib import Path
        imgs = [(mimetypes.guess_type(f)[0] or "", Path(f).expanduser().read_bytes()) for f in args.file]
        try:
            eid = decisions.add_evidence(conn, cfg, args.id, args.text, imgs, via="cli")
            print(f"evidence #{eid} added to to-do #{args.id}; the CEO will read it")
        except decisions.EvidenceError as e:
            print(f"error: {e}")
    elif args.cmd == "done":
        print("done" if decisions.finish_todo(conn, args.id) else f"no open to-do #{args.id}")
    elif args.cmd == "report":
        if args.which == "brief":
            eid = events.enqueue(conn, "morning_brief", {})
        elif args.which == "ceo":
            eid = events.enqueue(conn, "ceo_daily_report", {})
        else:
            eid = events.enqueue(conn, "dept_report", {"department": args.which})
        print(f"event {eid} queued")
    elif args.cmd == "ceiling":
        month = budget.month_key(cfg) if args.this_month else None
        budget.set_ceiling(conn, None if args.usd == "off" else float(args.usd), month)
        print(f"spend ceiling{' for ' + month if month else ''}: {args.usd}" + ("" if args.usd == "off" else " USD"))
        print(f"resumed {decisions.resume_parked(conn)} parked item(s) (they park again if still over)")
    elif args.cmd == "etsy-test":
        from .tools import etsy
        client = etsy.EtsyClient()
        listings, raw = client.search(args.keywords, limit=5)
        print("raw fields of the first listing:", sorted(raw[0].keys()) if raw else "(no results)")
        for x in listings:
            print(f"- {x.title[:70]} | {x.price} {x.currency} | favorites={x.favorites} | {x.url}")
        if listings and listings[0].shop_id:
            print("shop:", client.shop(listings[0].shop_id))
        print("summary:", etsy.summarize(listings))
    elif args.cmd == "usage":
        print_usage(conn, cfg, args.month)
    elif args.cmd == "scan":
        vault.ensure(cfg)
        print(watcher.scan(conn, cfg))


def print_usage(conn, cfg, month: str | None) -> None:
    month = month or budget.month_key(cfg)
    m = budget.MICRO
    tot = conn.execute("SELECT COUNT(*) n, COALESCE(SUM(cost_micro),0) c FROM ledger WHERE month=?", (month,)).fetchone()
    ceiling = budget.ceiling_usd(conn, month)
    print(f"{month}: {tot['n']} paid calls, ${tot['c'] / m:.4f} of ${cfg.budget.monthly_cap_usd:.0f}"
          + (f" (ceiling ${ceiling:.2f})" if ceiling is not None else ""))
    print("\nBy model                            calls     input    output  cache_rd  cache_wr      cost  est/actual")
    for r in conn.execute("""SELECT model, COUNT(*) n, SUM(input_tokens) i, SUM(output_tokens) o, SUM(cache_read_tokens) cr,
                                    SUM(cache_write_tokens) cw, SUM(cost_micro) c, SUM(estimate_micro) e
                             FROM ledger WHERE month=? AND reserved=0 GROUP BY model ORDER BY c DESC""", (month,)):
        ratio = f"{r['e'] / r['c']:.1f}x" if r["c"] and r["e"] else "-"
        print(f"{(r['model'] or 'search'):<34}{r['n']:>7}{r['i']:>10}{r['o']:>10}{r['cr']:>10}{r['cw']:>10}"
              f"{'$' + format(r['c'] / m, '.4f'):>10}{ratio:>12}")
    print("\nBy line")
    for r in conn.execute("SELECT line, COUNT(*) n, SUM(cost_micro) c FROM ledger WHERE month=? GROUP BY line ORDER BY c DESC",
                          (month,)):
        print(f"  {r['line']:<20}{r['n']:>6} calls  ${r['c'] / m:.4f}")
    print("\nWorker cost per task type (settled tasks)")
    for r in conn.execute("""SELECT t.type, COUNT(DISTINCT t.id) n, SUM(l.cost_micro) c FROM ledger l JOIN tasks t ON t.id=l.task_id
                             WHERE l.month=? AND t.type!='mission' GROUP BY t.type ORDER BY c DESC""", (month,)):
        print(f"  {r['type']:<20}{r['n']:>5} tasks  ${r['c'] / m:.4f} total  ${r['c'] / m / r['n']:.5f}/task")
    reserved = conn.execute("SELECT COUNT(*) n FROM ledger WHERE month=? AND reserved=1", (month,)).fetchone()["n"]
    if reserved:
        print(f"\n{reserved} call(s) still reserved (in flight or in a batch)")


if __name__ == "__main__":
    main()
