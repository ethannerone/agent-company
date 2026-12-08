"""Model calls for reports: run now, or (live mode, non-urgent) through the Batch API at 50% off.

`generate()` runs one call for a registered *purpose* (dept_report, ceo_report, brief) and hands
the parsed result to that purpose's finisher, which writes the note. Batched calls reserve
their budget at submit time (the gate still runs first), and a `batch_poll` event checks back
until the result arrives; then the reservation is settled at the batch price. A failed,
refused or expired batch is re-run directly.

Fallbacks, in order: over budget -> local model draft (free, labeled) -> plain-code output
(finisher gets data=None). A paid result that fails validation also goes to plain code
rather than paying for a retry.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from pydantic import BaseModel, ValidationError

from . import budget, events
from .db import iso, utcnow
from .providers.base import Completion, CompletionRequest, split_model
from .schemas import parse_json, strict_schema

log = logging.getLogger("agentco.deferred")

# finisher(ctx, state, data | None, meta) -> None
Finisher = Callable[..., None]
PURPOSES: dict[str, tuple[type[BaseModel], Finisher]] = {}


def register(purpose: str, output_model: type[BaseModel], finisher: Finisher) -> None:
    PURPOSES[purpose] = (output_model, finisher)


@dataclass
class Call:
    tier: str
    system: str
    user: str
    line: str
    max_tokens: int
    task_id: int | None = None


def _request(cfg, call: Call, output_model: type[BaseModel], model: str | None = None, batch: bool = False):
    return CompletionRequest(model=model or cfg.model_for(call.tier), system=call.system,
                             messages=[{"role": "user", "content": call.user}], max_tokens=call.max_tokens,
                             schema=strict_schema(output_model), batch=batch)


def _parse(output_model: type[BaseModel], comp: Completion) -> tuple[BaseModel | None, str]:
    try:
        raw = comp.data if comp.data is not None else parse_json(comp.text)
        return output_model.model_validate(raw), ""
    except (ValidationError, ValueError) as e:
        return None, f"invalid model output: {str(e)[:300]}"


def _can_batch(ctx, call: Call) -> bool:
    if ctx.cfg.mode != "live" or not ctx.cfg.reports.batch:
        return False
    vendor, _ = split_model(ctx.cfg.model_for(call.tier))
    return hasattr(ctx.providers.get(vendor), "submit_batch")


def generate(ctx, purpose: str, call: Call, state: dict, *, batch: bool = False, never_raise: bool = False) -> str:
    """Returns 'done' or 'submitted'. With never_raise, provider errors fall back to plain code."""
    output_model, finish = PURPOSES[purpose]
    try:
        if batch and _can_batch(ctx, call):
            _submit(ctx, purpose, call, state)
            return "submitted"
        comp, cost = ctx.complete(call.tier, call.system, [{"role": "user", "content": call.user}], line=call.line,
                                  task_id=call.task_id, schema=strict_schema(output_model), max_tokens=call.max_tokens)
    except budget.BudgetParked as p:
        return _local_or_plain(ctx, purpose, call, state, f"over budget ({p.reason})")
    except Exception as e:
        if not never_raise:
            raise
        log.exception("%s: model call failed; writing plain-code version", purpose)
        finish(ctx, state, None, {"fallback_reason": f"model call failed ({type(e).__name__})"})
        return "done"
    data, err = _parse(output_model, comp)
    meta = {"model": comp.model, "cost_micro": cost}
    if data is None:
        meta["fallback_reason"] = err
    finish(ctx, state, data, meta)
    return "done"


def _local_or_plain(ctx, purpose: str, call: Call, state: dict, reason: str) -> str:
    output_model, finish = PURPOSES[purpose]
    if split_model(ctx.cfg.model_for(call.tier))[0] != "ollama":
        try:
            comp, _ = ctx.complete("local", call.system, [{"role": "user", "content": call.user}], line=call.line,
                                   task_id=call.task_id, schema=strict_schema(output_model), max_tokens=call.max_tokens)
            data, err = _parse(output_model, comp)
            if data is not None:
                finish(ctx, state, data, {"model": comp.model, "cost_micro": 0, "drafted_by_local": True,
                                          "fallback_reason": reason})
                return "done"
            reason = f"{reason}; local draft unusable"
        except Exception as e:  # Ollama down, etc.
            reason = f"{reason}; local model unavailable ({type(e).__name__})"
    finish(ctx, state, None, {"fallback_reason": reason})
    return "done"


# ---- Batch API ----------------------------------------------------------------------

def _submit(ctx, purpose: str, call: Call, state: dict) -> int:
    conn, cfg = ctx.conn, ctx.cfg
    output_model, _ = PURPOSES[purpose]
    model = cfg.model_for(call.tier)
    provider = ctx.providers[split_model(model)[0]]
    req = _request(cfg, call, output_model, model, batch=True)
    est = budget.estimate_llm_micro(cfg, req)  # full price: conservative until the batch settles
    res = budget.gate(conn, cfg, line=call.line, kind="llm", model=model, estimate_micro=est, task_id=call.task_id)
    row = conn.execute(
        "INSERT INTO batches(purpose, state_json, request_json, line, reservation_id, estimate_micro) VALUES (?,?,?,?,?,?)",
        (purpose, json.dumps(state), json.dumps({**asdict(call), "model": model}), res.line, res.id, est),
    ).lastrowid
    try:
        pbid = provider.submit_batch(req, f"agentco-{row}")
    except BaseException as e:
        budget.release(conn, res)
        conn.execute("UPDATE batches SET status='failed', last_error=?, finished_at=? WHERE id=?",
                     (f"submit failed: {e}"[:500], iso(utcnow()), row))
        budget.park_if_out_of_credit(conn, call.line, est, e)
        raise
    conn.execute("UPDATE batches SET status='submitted', provider_batch_id=? WHERE id=?", (pbid, row))
    _schedule_poll(ctx, row, 0)
    log.info("%s submitted as batch %s (row %s)", purpose, pbid, row)
    return row


def _schedule_poll(ctx, row: int, n: int) -> None:
    due = utcnow() + timedelta(seconds=ctx.cfg.reports.batch_poll_seconds)
    events.enqueue(ctx.conn, "batch_poll", {"batch": row}, due_at=due, dedupe_key=f"batch_poll:{row}:{n}")


def on_batch_poll(ctx, ev: events.Event) -> None:
    conn, cfg = ctx.conn, ctx.cfg
    row = conn.execute("SELECT * FROM batches WHERE id=?", (ev.payload["batch"],)).fetchone()
    if row is None or row["status"] in ("done", "failed"):
        return
    spec = json.loads(row["request_json"])
    model = spec.pop("model")
    call = Call(**spec)
    state = json.loads(row["state_json"])
    output_model, finish = PURPOSES[row["purpose"]]
    req = _request(cfg, call, output_model, model, batch=True)
    provider = ctx.providers.get(split_model(model)[0])
    if row["provider_batch_id"] and hasattr(provider, "poll_batch"):
        status, comp, detail = provider.poll_batch(row["provider_batch_id"], req)
    else:
        status, comp, detail = "missing", None, "batch was never submitted"

    if status == "processing":
        age = utcnow() - datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
        if age < timedelta(hours=cfg.reports.batch_max_hours):
            conn.execute("UPDATE batches SET polls=polls+1 WHERE id=?", (row["id"],))
            _schedule_poll(ctx, row["id"], row["polls"] + 1)
            return
        status, detail = "timeout", f"no result after {cfg.reports.batch_max_hours}h"

    res = budget.Reservation(row["reservation_id"], row["line"], row["estimate_micro"])
    if status == "succeeded":
        served = comp.model if comp.model and "/" in comp.model else model
        cost = budget.llm_cost_micro(cfg, served, comp.usage, batch=True, unknown_as_max=True)
        budget.settle(conn, cfg, res, cost, comp.usage)
        conn.execute("UPDATE batches SET status='done', finished_at=? WHERE id=?", (iso(utcnow()), row["id"]))
        data, err = _parse(output_model, comp)
        meta = {"model": comp.model, "cost_micro": cost, "batched": True}
        if data is None:
            meta["fallback_reason"] = err
        finish(ctx, state, data, meta)
        return

    # Failed: an unusable (refused/truncated) result was billed, so keep the estimate as its cost.
    if status == "unusable":
        budget.settle(conn, cfg, res, row["estimate_micro"])
    else:
        budget.release(conn, res)
    conn.execute("UPDATE batches SET status='failed', last_error=?, finished_at=? WHERE id=?",
                 (f"{status}: {detail}"[:500], iso(utcnow()), row["id"]))
    log.warning("batch row %s %s (%s); running the call directly", row["id"], status, detail)
    generate(ctx, row["purpose"], call, state, batch=False)


def recover(conn) -> int:
    """At startup: a batch stuck in 'submitting' (crash mid-submit) has no poll coming. Release it."""
    rows = conn.execute("SELECT * FROM batches WHERE status='submitting'").fetchall()
    for r in rows:
        budget.release(conn, budget.Reservation(r["reservation_id"], r["line"], r["estimate_micro"]))
        conn.execute("UPDATE batches SET status='failed', last_error='interrupted while submitting' WHERE id=?", (r["id"],))
    return len(rows)
