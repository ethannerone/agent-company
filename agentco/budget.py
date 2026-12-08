"""The budget gate. Every paid call (LLM or search) goes through here.

Flow: gate() checks the kill switch and the line + global monthly balance, then
*reserves* the estimated cost as a ledger row in the same transaction, so parallel
calls can't jointly overshoot a cap. After the call, settle() replaces the estimate
with the real cost (or release() drops it if the call failed).

All amounts are integer micro-dollars.
"""
from __future__ import annotations

import calendar
import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime

from . import events
from .config import Config
from .db import get_setting, set_setting, utcnow
from .providers.base import Completion, CompletionRequest, Provider, Usage, split_model

MICRO = 1_000_000
CHARS_PER_TOKEN = 3.0  # conservative: real English text is closer to 4


class BudgetParked(Exception):
    """The call would exceed a cap. The task should be parked and surfaced as a decision."""

    def __init__(self, line: str, needed_micro: int, reason: str):
        super().__init__(reason)
        self.line, self.needed_micro, self.reason = line, needed_micro, reason


class PaidCallInBuildMode(RuntimeError):
    """A paid model was requested in build mode. Always a bug: build mode must cost $0."""


@dataclass
class Reservation:
    id: int | None          # ledger row id; None for free calls
    line: str               # line actually charged (may be a spill line)
    estimate_micro: int


def month_key(cfg: Config, now: datetime | None = None) -> str:
    return (now or utcnow()).astimezone(cfg.tz).strftime("%Y-%m")


def is_paid(model: str) -> bool:
    return split_model(model)[0] != "ollama"


def _price(cfg: Config, model: str, unknown_as_max: bool = False) -> dict:
    p = cfg.pricing.get(model)
    if p is None:
        if unknown_as_max:  # already billed (e.g. served by a refusal fallback): charge the worst case
            rates = [v for v in cfg.pricing.values() if isinstance(v, dict) and "input" in v]
            return {"input": max(r["input"] for r in rates), "output": max(r["output"] for r in rates)}
        raise KeyError(f"no pricing configured for paid model {model}; refusing to call it")
    return p


def llm_cost_micro(cfg: Config, model: str, usage: Usage, batch: bool = False, unknown_as_max: bool = False) -> int:
    if not is_paid(model):
        return 0
    p = _price(cfg, model, unknown_as_max)
    usd = (
        usage.input_tokens * p["input"]
        + usage.cache_read_tokens * p["input"] * cfg.pricing.get("cache_read_multiplier", 0.1)
        + usage.cache_write_tokens * p["input"] * cfg.pricing.get("cache_write_multiplier", 1.25)
        + usage.output_tokens * p["output"]
    ) / 1_000_000
    if batch:
        usd *= cfg.pricing.get("batch_multiplier", 0.5)
    return math.ceil(usd * MICRO)


IMAGE_TOKENS = 1600  # the API scales large images down to about this many input tokens


def _content_chars(content) -> int:
    """Characters of message content; an image block counts as its token cost, not its base64 length."""
    if isinstance(content, str):
        return len(content)
    n = 0
    for b in content or []:
        if isinstance(b, dict) and b.get("type") == "image":
            n += IMAGE_TOKENS * CHARS_PER_TOKEN
        elif isinstance(b, dict) and "text" in b:
            n += len(b["text"])
        else:
            n += len(str(b))
    return n


def estimate_llm_micro(cfg: Config, req: CompletionRequest) -> int:
    """Pessimistic pre-call estimate: uncached input, full max_tokens output, plus margin."""
    if not is_paid(req.model):
        return 0
    chars = len(req.system) + sum(_content_chars(m.get("content", "")) for m in req.messages)
    chars += len(json.dumps(req.tools)) + len(json.dumps(req.schema or {}))
    usage = Usage(input_tokens=math.ceil(chars / CHARS_PER_TOKEN), output_tokens=req.max_tokens)
    return math.ceil(llm_cost_micro(cfg, req.model, usage, batch=False) * cfg.budget.estimate_margin)


def search_cost_micro(cfg: Config, queries: int = 1) -> int:
    return math.ceil(queries * cfg.pricing.get("search_per_query", 0.0) * MICRO)


# ---- balances ---------------------------------------------------------------------

def line_cap_micro(conn: sqlite3.Connection, cfg: Config, line: str, month: str) -> int:
    row = conn.execute("SELECT cap_micro FROM budget_overrides WHERE month=? AND line=?", (month, line)).fetchone()
    if row:
        return row["cap_micro"]
    if line not in cfg.budget.lines:
        raise KeyError(f"unknown budget line {line!r}")
    return round(cfg.budget.lines[line] * MICRO)


def spent_micro(conn: sqlite3.Connection, month: str, line: str | None = None) -> int:
    """Settled + reserved spend for the month (optionally one line)."""
    q, args = "SELECT COALESCE(SUM(cost_micro),0) s FROM ledger WHERE month=?", [month]
    if line:
        q += " AND line=?"
        args.append(line)
    return conn.execute(q, args).fetchone()["s"]


def set_line_cap(conn: sqlite3.Connection, cfg: Config, line: str, usd: float, month: str | None = None) -> None:
    """Owner override, e.g. after answering 'raise Research by $5?'."""
    month = month or month_key(cfg)
    conn.execute(
        "INSERT INTO budget_overrides(month, line, cap_micro) VALUES (?,?,?) "
        "ON CONFLICT(month, line) DO UPDATE SET cap_micro=excluded.cap_micro",
        (month, line, round(usd * MICRO)),
    )


def ceiling_usd(conn: sqlite3.Connection, month: str | None = None) -> float | None:
    """Owner-set ceiling on total monthly spend below the configured cap (e.g. during tuning, or to match
    the API account's remaining credit). A ceiling set for one month wins over a standing one."""
    for key in ([f"spend_ceiling_usd:{month}"] if month else []) + ["spend_ceiling_usd"]:
        v = get_setting(conn, key)
        if v not in (None, "", "off"):
            return float(v)
        if v == "off" and key != "spend_ceiling_usd":
            return None
    return None


def set_ceiling(conn: sqlite3.Connection, usd: float | None, month: str | None = None) -> None:
    key = f"spend_ceiling_usd:{month}" if month else "spend_ceiling_usd"
    set_setting(conn, key, "off" if usd is None else str(usd))


def monthly_cap_micro(conn: sqlite3.Connection, cfg: Config) -> int:
    cap = cfg.budget.monthly_cap_usd
    c = ceiling_usd(conn, month_key(cfg))
    return round(min(cap, c) * MICRO) if c is not None else round(cap * MICRO)


def pace_allowance_micro(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None) -> int:
    """How much of the month's cap may be spent by now: day N of D allows (N + buffer) / D of the cap."""
    local = (now or utcnow()).astimezone(cfg.tz)
    days = calendar.monthrange(local.year, local.month)[1]
    frac = min(1.0, (local.day + cfg.budget.pace_buffer_days) / days)
    return round(monthly_cap_micro(conn, cfg) * frac)


def room_micro(conn: sqlite3.Connection, cfg: Config) -> int:
    """What may still be spent now: the daily pace allowance (or the month's cap, if pacing is off) minus spend."""
    limit = pace_allowance_micro(conn, cfg) if cfg.budget.pace else monthly_cap_micro(conn, cfg)
    return max(0, limit - spent_micro(conn, month_key(cfg)))


def kill_switch_on(conn: sqlite3.Connection) -> bool:
    return get_setting(conn, "kill_switch", "off") == "on"


def set_kill_switch(conn: sqlite3.Connection, on: bool) -> None:
    set_setting(conn, "kill_switch", "on" if on else "off")


# ---- gate -------------------------------------------------------------------------

def gate(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    line: str,
    kind: str,
    model: str | None,
    estimate_micro: int,
    task_id: int | None = None,
) -> Reservation:
    """Allow (and reserve) a call, or raise BudgetParked / PaidCallInBuildMode."""
    paid = kind == "search" or (model is not None and is_paid(model))
    if not paid:
        return Reservation(None, line, 0)
    if cfg.mode == "build" and kind == "llm":
        raise PaidCallInBuildMode(f"{model} requested in build mode")
    month = month_key(cfg)
    conn.execute("BEGIN IMMEDIATE")
    try:
        if kill_switch_on(conn):
            raise BudgetParked(line, estimate_micro, "kill switch is on")
        global_left = monthly_cap_micro(conn, cfg) - spent_micro(conn, month)
        if estimate_micro > global_left:
            raise BudgetParked(line, estimate_micro, f"monthly cap reached (${global_left / MICRO:.2f} left)")
        if cfg.budget.pace and line != "brief":  # the morning brief is never paced
            allowed = pace_allowance_micro(conn, cfg)
            spent = spent_micro(conn, month)
            if spent + estimate_micro > allowed:
                raise BudgetParked(line, estimate_micro, f"daily pace: ${spent / MICRO:.2f} spent of "
                                                         f"${allowed / MICRO:.2f} allowed so far this month; resumes tomorrow")
        charge = None
        for candidate in (line, cfg.budget.spill.get(line)):
            if candidate and line_cap_micro(conn, cfg, candidate, month) - spent_micro(conn, month, candidate) >= estimate_micro:
                charge = candidate
                break
        if charge is None:
            left = line_cap_micro(conn, cfg, line, month) - spent_micro(conn, month, line)
            raise BudgetParked(line, estimate_micro, f"line {line} cap reached (${left / MICRO:.2f} left)")
        cur = conn.execute(
            "INSERT INTO ledger(month, line, kind, model, cost_micro, reserved, task_id, estimate_micro) "
            "VALUES (?,?,?,?,?,1,?,?)",
            (month, charge, kind, model, estimate_micro, task_id, estimate_micro),
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return Reservation(cur.lastrowid, charge, estimate_micro)


def settle(conn: sqlite3.Connection, cfg: Config, res: Reservation, cost: int, usage: Usage | None = None) -> None:
    """Replace a reservation with the actual cost, then fire any threshold events."""
    if res.id is None:
        return
    u = usage or Usage()
    conn.execute(
        "UPDATE ledger SET cost_micro=?, reserved=0, input_tokens=?, output_tokens=?, "
        "cache_read_tokens=?, cache_write_tokens=? WHERE id=?",
        (cost, u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_write_tokens, res.id),
    )
    check_thresholds(conn, cfg, res.line)


def release(conn: sqlite3.Connection, res: Reservation) -> None:
    """The call failed before being billed: drop the reservation."""
    if res.id is not None:
        conn.execute("DELETE FROM ledger WHERE id=? AND reserved=1", (res.id,))


def settle_orphans(conn: sqlite3.Connection) -> int:
    """At startup: holds left by calls a restart interrupted mid-flight. Such a call may well have been billed,
    so its estimate (always >= the real cost) becomes its settled cost. Holds of live batches are kept."""
    return len(conn.execute(
        "UPDATE ledger SET reserved=0 WHERE reserved=1 AND id NOT IN (SELECT reservation_id FROM batches "
        "WHERE status IN ('submitting','submitted') AND reservation_id IS NOT NULL) RETURNING id").fetchall())


def check_thresholds(conn: sqlite3.Connection, cfg: Config, line: str) -> list[float]:
    """Enqueue one budget_threshold event per (month, line, threshold) crossed. Returns new crossings."""
    month = month_key(cfg)
    cap = line_cap_micro(conn, cfg, line, month)
    if cap <= 0:
        return []
    used = spent_micro(conn, month, line)
    fired = []
    for t in sorted(cfg.budget.thresholds):
        if used >= cap * t:
            cur = conn.execute(
                "INSERT INTO budget_alerts(month, line, threshold) VALUES (?,?,?) ON CONFLICT DO NOTHING",
                (month, line, t),
            )
            if cur.rowcount:
                fired.append(t)
                events.enqueue(
                    conn, "budget_threshold",
                    {"line": line, "threshold": t, "used_usd": used / MICRO, "cap_usd": cap / MICRO, "month": month},
                    dedupe_key=f"budget:{month}:{line}:{t}",
                )
    return fired


# ---- convenience wrappers ---------------------------------------------------------

OUT_OF_CREDIT = "credit balance is too low"


def park_if_out_of_credit(conn: sqlite3.Connection, line: str, estimate_micro: int, err: BaseException) -> None:
    """12-04: the Anthropic account ran out of credit and every call failed with a 400, so lead wakes would fail
    twice and close their missions. Out of credit is a budget stop, not a task failure: turn the kill switch on
    (all paid work parks, and `kill off` re-runs it once the owner tops up) and park this call."""
    if OUT_OF_CREDIT in str(err):
        set_kill_switch(conn, True)
        raise BudgetParked(line, estimate_micro, "kill switch is on: Anthropic credit balance too low; "
                                                 "top up, then turn the kill switch off") from err


def gated_complete(
    conn: sqlite3.Connection,
    cfg: Config,
    provider: Provider,
    req: CompletionRequest,
    *,
    line: str,
    task_id: int | None = None,
) -> tuple[Completion, int]:
    """Gate -> call -> settle. Returns (completion, actual cost in micro-dollars)."""
    est = estimate_llm_micro(cfg, req)
    res = gate(conn, cfg, line=line, kind="llm", model=req.model, estimate_micro=est, task_id=task_id)
    try:
        out = provider.complete(req)
    except BaseException as e:
        billed = getattr(e, "billed_usage", None)
        if billed is None:
            release(conn, res)
        else:  # a refused/truncated/unparseable response still costs money
            model = getattr(e, "billed_model", None) or req.model
            settle(conn, cfg, res, llm_cost_micro(cfg, model, billed, batch=req.batch, unknown_as_max=True), billed)
        park_if_out_of_credit(conn, line, est, e)
        raise
    served = out.model if out.model and "/" in out.model else req.model
    cost = llm_cost_micro(cfg, served, out.usage, batch=req.batch, unknown_as_max=True)
    settle(conn, cfg, res, cost, out.usage)
    return out, cost


def summary(conn: sqlite3.Connection, cfg: Config, month: str | None = None) -> dict:
    """Spend vs caps for the UI and reports."""
    month = month or month_key(cfg)
    lines = {
        line: {"spent_usd": spent_micro(conn, month, line) / MICRO, "cap_usd": line_cap_micro(conn, cfg, line, month) / MICRO}
        for line in cfg.budget.lines
    }
    return {
        "month": month,
        "spent_usd": spent_micro(conn, month) / MICRO,
        "cap_usd": cfg.budget.monthly_cap_usd,
        "kill_switch": kill_switch_on(conn),
        "ceiling_usd": ceiling_usd(conn, month),
        "pace_allowed_usd": pace_allowance_micro(conn, cfg) / MICRO if cfg.budget.pace else None,
        "mode": cfg.mode,
        "lines": lines,
    }
