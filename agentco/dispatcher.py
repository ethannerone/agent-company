"""The always-on dispatcher. Plain code, no model calls of its own.

Each tick: fire due schedules -> claim due events (up to free slots) -> run each
event's handler in a worker thread. All state lives in SQLite, so a restart picks
up where it left off (`events.recover`).

Run:  python -m agentco.dispatcher [--config config.yaml] [--once] [--fake]
"""
from __future__ import annotations

import argparse
import logging
import signal
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime

from . import budget, deferred, events, scheduler, vault, watcher
from .bootstrap import open_db
from .config import Config, load
from .db import connect
from .providers.base import Completion, CompletionRequest, Provider, split_model

log = logging.getLogger("agentco.dispatcher")


@dataclass
class Context:
    """What a handler gets: config, its own DB connection, and model access."""
    cfg: Config
    conn: object
    providers: dict[str, Provider]
    ollama_lock: threading.Lock
    tools: dict = field(default_factory=dict)   # "search", "fetch"

    def complete(
        self,
        tier: str,
        system: str,
        messages: list[dict],
        *,
        line: str,
        task_id: int | None = None,
        **kw,
    ) -> tuple[Completion, int]:
        """Call the model for `tier` in the current mode, through the budget gate."""
        model = self.cfg.model_for(tier)
        vendor, _ = split_model(model)
        provider = self.providers.get(vendor)
        if provider is None:
            raise RuntimeError(f"no provider registered for {vendor!r}")
        req = CompletionRequest(model=model, system=system, messages=messages, **kw)
        if vendor == "ollama":
            with self.ollama_lock:  # 16GB M1: one local model job at a time
                return budget.gated_complete(self.conn, self.cfg, provider, req, line=line, task_id=task_id)
        return budget.gated_complete(self.conn, self.cfg, provider, req, line=line, task_id=task_id)


Handler = Callable[[Context, events.Event], None]

def _ping(ctx: Context, ev: events.Event) -> None:
    """Smoke test: one cheap worker-tier call through the gate."""
    out, cost = ctx.complete("haiku", "Reply with one word.", [{"role": "user", "content": ev.payload.get("text", "ping")}],
                             line="workers", max_tokens=16)
    log.info("ping -> %r (%s, cost $%.6f)", out.text, out.model, cost / budget.MICRO)


def default_handlers() -> dict[str, Handler]:
    from . import decisions, deferred, reports
    from .agents import ceo, lead

    h: dict[str, Handler] = {}
    h["dept_report"] = reports.on_dept_report
    h["ceo_daily_report"] = reports.on_ceo_daily_report
    h["morning_brief"] = reports.on_morning_brief
    h["budget_parked"] = decisions.on_budget_parked
    h["batch_poll"] = deferred.on_batch_poll
    h["ping"] = _ping
    from .printify_uploads import on_printify_upload
    h["printify_upload"] = on_printify_upload
    h["mission_assigned"] = lead.on_mission_assigned
    h["task_run"] = lead.on_task_run
    h["batch_finished"] = lead.on_batch_finished
    for t in ceo.CEO_EVENTS:
        h[t] = ceo.on_event
    h["mission_report"] = ceo.queue_report
    return h


@dataclass
class Dispatcher:
    cfg: Config
    providers: dict[str, Provider]
    handlers: dict[str, Handler] = field(default_factory=default_handlers)
    tools: dict | None = None

    def __post_init__(self):
        self.conn = open_db(self.cfg)
        self.ollama_lock = threading.Lock()
        if self.tools is None:
            self.tools = build_tools(self.cfg)
        self._stop = threading.Event()
        self._inflight: set[Future] = set()
        self._last_scan = 0.0
        self._last_power = 0.0
        self.awake = None  # power.Awake, created by run_forever (not used by run_once/tests)
        vault.ensure(self.cfg)

    def _power(self) -> None:
        """Every ~30s: hold the no-sleep assertion only while there's work or a job coming up soon."""
        from . import power
        t = time.monotonic()
        if self.awake is None or t - self._last_power < 30:
            return
        self._last_power = t
        try:
            self.awake.update(*power.want_awake(self.conn, self.cfg))
        except Exception:
            log.exception("power check failed")

    def _new_day(self, now: datetime | None = None) -> None:
        from . import decisions
        if n := decisions.new_day(self.conn, self.cfg, now):
            log.info("new day: resumed %d budget-parked item(s) (daily pace, or last month's cap on day 1)", n)

    def scan_vault(self, now: datetime | None = None, force: bool = False) -> None:
        """Inbox notes -> owner directions; answered decision notes -> owner_answered. Throttled."""
        t = time.monotonic()
        if not force and t - self._last_scan < self.cfg.vault.scan_seconds:
            return
        self._last_scan = t
        try:
            watcher.scan(self.conn, self.cfg, now)
        except Exception:
            log.exception("vault scan failed")

    # -- running one event ------------------------------------------------------------

    def _run(self, ev: events.Event) -> str:
        conn = connect(self.cfg.db_path)  # one connection per worker thread
        try:
            handler = self.handlers.get(ev.type)
            if handler is None:
                status = events.fail(conn, ev.id, f"no handler for event type {ev.type!r}")
                log.error("event %s: no handler for %s -> %s", ev.id, ev.type, status)
                return status
            try:
                handler(Context(self.cfg, conn, self.providers, self.ollama_lock, self.tools), ev)
            except budget.BudgetParked as e:
                # Not a failure: the work waits for budget. M4 turns this into a decision.
                events.complete(conn, ev.id)
                events.enqueue(conn, "budget_parked", {"event_id": ev.id, "event_type": ev.type,
                                                       "line": e.line, "reason": e.reason})
                log.warning("event %s parked: %s", ev.id, e.reason)
                return "parked"
            except Exception as e:
                status = events.fail(conn, ev.id, f"{type(e).__name__}: {e}")
                log.exception("event %s (%s) failed -> %s", ev.id, ev.type, status)
                if status == "failed" and ev.type in ("mission_assigned", "batch_finished"):
                    self._close_stuck_mission(conn, ev, e)
                return status
            events.complete(conn, ev.id)
            return "done"
        finally:
            conn.close()

    def _close_stuck_mission(self, conn, ev: events.Event, err: Exception) -> None:
        """A lead wake failed for good: close its mission in code, or it holds an open-mission slot forever."""
        from .agents import lead
        from .tasks import store
        try:
            m = store.get(conn, ev.payload["mission_id"])
            if m.status not in lead.SETTLED:
                lead.close_without_lead(conn, self.cfg, m.id,
                                        f"Closed by code: the lead's {ev.type} wake failed twice "
                                        f"({type(err).__name__}). Accepted work so far is in the task list.",
                                        note="closed: lead wake failed")
                log.warning("mission %s closed after its lead wake failed twice", m.id)
        except Exception:
            log.exception("could not close mission for failed event %s", ev.id)

    # -- loop -------------------------------------------------------------------------

    def run_once(self, now: datetime | None = None) -> dict[int, str]:
        """One synchronous pass: schedules, then every due event. For tests and --once."""
        scheduler.tick(self.conn, self.cfg, now)
        self._new_day(now)
        self.scan_vault(now, force=True)
        results = {}
        while batch := events.claim(self.conn, self.cfg.dispatcher.max_concurrency, now):
            for ev in batch:
                results[ev.id] = self._run(ev)
        return results

    def run_forever(self) -> None:
        n = events.recover(self.conn)
        if n:
            log.warning("recovered %d event(s) interrupted by a previous crash", n)
        if b := deferred.recover(self.conn):
            log.warning("released %d batch call(s) interrupted while submitting", b)
        if o := budget.settle_orphans(self.conn):
            log.warning("settled %d budget hold(s) left by interrupted calls at their estimate", o)
        log.info("dispatcher up (mode=%s)", self.cfg.mode)
        from . import power
        self.awake = power.Awake()
        with ThreadPoolExecutor(max_workers=self.cfg.dispatcher.max_concurrency) as pool:
            while not self._stop.is_set():
                try:
                    scheduler.tick(self.conn, self.cfg)
                    self._new_day()
                    self.scan_vault()
                    self._power()
                    self._inflight = {f for f in self._inflight if not f.done()}
                    free = self.cfg.dispatcher.max_concurrency - len(self._inflight)
                    for ev in events.claim(self.conn, free):
                        self._inflight.add(pool.submit(self._run, ev))
                except Exception:
                    log.exception("dispatcher tick failed")
                self._stop.wait(self.cfg.dispatcher.poll_seconds)
        if self.awake:
            self.awake.release()
        log.info("dispatcher stopped")

    def stop(self, *_):
        self._stop.set()


def build_tools(cfg: Config, offline: bool = False) -> dict:
    from .tools.web import HttpFetcher, StubFetcher, StubSearch, make_search

    from .notify import Ntfy, RecordingNotifier

    if offline:
        return {"search": StubSearch(), "fetch": StubFetcher(cfg.research), "notify": RecordingNotifier()}
    return {"search": make_search(cfg.research), "fetch": HttpFetcher(cfg.research), "notify": Ntfy(cfg.notify)}


def build_providers(cfg: Config, fake: bool = False) -> dict[str, Provider]:
    if fake:
        from .providers.fake import FakeProvider
        f = FakeProvider("pong")
        return {"ollama": f, "anthropic": f}
    from .providers.ollama import OllamaProvider

    providers: dict[str, Provider] = {"ollama": OllamaProvider(cfg.ollama)}
    if cfg.mode == "live":
        from .providers.anthropic_ import AnthropicProvider

        tier_of = {split_model(m)[1]: t for t, m in cfg.models["live"].items() if m.startswith("anthropic/")}
        providers["anthropic"] = AnthropicProvider(cfg.anthropic, tier_of)
    return providers


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--once", action="store_true", help="process due events once and exit")
    ap.add_argument("--fake", action="store_true", help="use the scripted fake provider (no models)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load(args.config)
    d = Dispatcher(cfg, build_providers(cfg, args.fake))
    if args.once:
        for eid, status in d.run_once().items():
            print(f"event {eid}: {status}")
        return
    signal.signal(signal.SIGTERM, d.stop)
    signal.signal(signal.SIGINT, d.stop)
    d.run_forever()


if __name__ == "__main__":
    main()
