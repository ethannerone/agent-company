"""Worker model ladder: local -> haiku -> sonnet, escalating only on objective failure.

Per attempt at a tier:
  1. call the model with the task type's JSON schema
  2. the output must parse and validate against the output model     (schema failure)
  3. every task-type check must pass (incl. the citation check)      (check failure)
  4. consensus task types draw a second sample that must agree        (disagreement)
A provider error (network, refusal, truncation) is retried once at the same tier.
Any failure moves the task up one tier with the failure reason as feedback. After
sonnet fails the task is 'exhausted' and goes back to the lead.

Code-only task types (runner) skip the ladder. A prepare step (e.g. fetching the
page) runs once before the first model call; if it raises CannotRun the task is
exhausted immediately, since no model can fix it.

If a paid tier is over budget, the task is tried once on the local model and marked
drafted_by_local; if that fails too, the task is parked.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from pydantic import BaseModel, ValidationError

from . import prompts
from .agents import context as cx
from .budget import BudgetParked
from .config import WORKER_LADDER
from .tasks import store
from .tasks.catalog import CATALOG, CannotRun, TaskType
from .tools import sources

TRANSIENT_RETRIES = 1


@dataclass
class Result:
    status: str                 # done | exhausted | parked
    tier: str | None
    output: dict | None
    reason: str | None = None
    drafted_by_local: bool = False


@dataclass
class Job:
    ctx: object
    task: store.Task
    tt: TaskType
    inp: BaseModel
    system: str
    extra: str = ""
    env: dict = field(default_factory=dict)

    def messages(self, feedback: str | None) -> list[dict]:
        content = "Task input (JSON):\n" + json.dumps(self.inp.model_dump(), indent=2)
        if self.extra:
            content += "\n\n" + self.extra
        if feedback:
            content += f"\n\nA previous attempt at this task failed review: {feedback}\nFix that problem."
        return [{"role": "user", "content": content}]

    def check_env(self) -> dict:
        # Recomputed per attempt: other tasks of the mission may have fetched pages meanwhile.
        return {**self.env, "sources": sources.known_sources(self.ctx.conn, self.task.parent_id)}


def worker_system(tt: TaskType, persona: dict | None) -> str:
    who = ""
    if persona and persona.get("name"):
        who = f"\n\nYou are {persona['name']}, the {persona.get('title') or 'worker'}. {persona.get('personality') or ''}"
    return f"{prompts.charter('worker')}{who}\n\n## This task: {tt.name}\n{tt.instructions}"


def _persona(conn, agent_id: int | None) -> dict | None:
    if agent_id is None:
        return None
    r = conn.execute("SELECT name, title, personality FROM agents WHERE id=?", (agent_id,)).fetchone()
    return dict(r) if r else None


def _sample(job: Job, tier: str, feedback: str | None) -> tuple[BaseModel | None, str | None]:
    """One validated sample, retrying provider errors once. Returns (output, failure_reason)."""
    ctx, tid, tt = job.ctx, job.task.id, job.tt
    reason = None
    for _ in range(1 + TRANSIENT_RETRIES):
        try:
            comp, cost = ctx.complete(tier, job.system, job.messages(feedback), line=tt.line, task_id=tid,
                                      schema=tt.schema, max_tokens=ctx.cfg.agents.worker_max_tokens)
        except BudgetParked:
            raise
        except (json.JSONDecodeError, ValueError) as e:  # unparseable output is a schema failure, not transient
            store.record_attempt(ctx.conn, tid, tier, ctx.cfg.model_for(tier), False, f"schema: {e}", 0)
            return None, f"output was not valid JSON ({e})"
        except Exception as e:
            reason = f"provider error: {type(e).__name__}: {e}"
            store.record_attempt(ctx.conn, tid, tier, ctx.cfg.model_for(tier), False, reason, 0)
            continue
        try:
            out = tt.output_model.model_validate(comp.data if comp.data is not None else json.loads(comp.text))
        except (ValidationError, json.JSONDecodeError) as e:
            reason = f"output did not match the schema: {str(e)[:500]}"
            store.record_attempt(ctx.conn, tid, tier, comp.model, False, reason, cost)
            return None, reason
        env = job.check_env()
        for check in tt.checks:
            if (why := check(job.inp, out, env)) is not None:
                reason = f"check {check.__name__.lstrip('_')} failed: {why}"
                store.record_attempt(ctx.conn, tid, tier, comp.model, False, reason, cost)
                return None, reason
        store.record_attempt(ctx.conn, tid, tier, comp.model, True, None, cost)
        return out, None
    return None, reason


def _attempt(job: Job, tier: str, feedback: str | None) -> tuple[BaseModel | None, str | None]:
    out, reason = _sample(job, tier, feedback)
    if out is None or job.tt.consensus is None:
        return out, reason
    second, reason = _sample(job, tier, feedback)
    if second is None:
        return None, reason
    if not job.tt.consensus(out, second):
        return None, "two samples disagreed materially"
    return out, None


def run_task(ctx, task_id: int, start_tier: str | None = None, feedback: str | None = None) -> Result:
    task = store.get(ctx.conn, task_id)
    tt = CATALOG.get(task.type)
    if tt is None:
        store.update(ctx.conn, task_id, status="exhausted", progress_note=f"unknown task type {task.type!r}")
        return Result("exhausted", None, None, f"unknown task type {task.type!r}")
    try:
        inp = tt.input_model.model_validate(task.input)
    except ValidationError as e:
        store.update(ctx.conn, task_id, status="exhausted", progress_note=f"invalid input: {str(e)[:300]}")
        return Result("exhausted", None, None, f"invalid input: {e}")

    store.update(ctx.conn, task_id, status="running", attempts=task.attempts + 1)
    if task.agent_id:
        cx.set_status(ctx.conn, task.agent_id, "working", task_id)
    try:
        return _run(ctx, task, tt, inp, start_tier, feedback)
    finally:
        if task.agent_id:
            cx.set_status(ctx.conn, task.agent_id, "idle")


def _exhaust(ctx, task_id: int, reason: str, tier: str | None = None) -> Result:
    store.update(ctx.conn, task_id, status="exhausted", progress_note=reason[:500])
    return Result("exhausted", tier, None, reason)


def _run(ctx, task: store.Task, tt: TaskType, inp: BaseModel, start_tier: str | None, feedback: str | None) -> Result:
    tid = task.id
    if tt.runner is not None:  # code-only task: no model, no ladder
        try:
            data = tt.output_model.model_validate(tt.runner(ctx, tid, inp)).model_dump()
        except CannotRun as e:
            return _exhaust(ctx, tid, f"cannot run: {e}")
        except BudgetParked as parked:
            store.update(ctx.conn, tid, status="parked", progress_note=f"parked: {parked.reason}")
            raise
        store.update(ctx.conn, tid, status="done", tier=None, output=data, progress_note="done (code)")
        return Result("done", None, data)

    job = Job(ctx, task, tt, inp, worker_system(tt, _persona(ctx.conn, task.agent_id)))
    if tt.lists_citable:  # tell the worker exactly which URLs pass the citation check
        # The mission's own pages first, then the company's newest: the list is capped, so order matters.
        own = sources.mission_sources(ctx.conn, task.parent_id).values()
        rest = sorted(sources.known_sources(ctx.conn, task.parent_id).values(),
                      key=lambda p: p["fetched_at"] or "", reverse=True)
        seen = {}
        for p in [*own, *rest]:
            seen.setdefault(p["url"], p)
        listing = "\n".join(f"- {p['url']}  ({(p['title'] or '').strip()[:80]})" for p in list(seen.values())[:60])
        job.extra = ("Pages the team has fetched. Only these URLs may be cited; anything else (search snippets, "
                     f"pages never fetched) must be marked [TBD: no evidence]:\n{listing or '(none yet)'}")
    if tt.prepare is not None:
        try:
            job.extra, job.env = tt.prepare(ctx, tid, inp)
        except CannotRun as e:
            return _exhaust(ctx, tid, f"cannot run: {e}")

    if start_tier is None:  # live mode doesn't start real work on the local model
        start_tier = max(tt.start_tier, ctx.cfg.start_floor(), key=WORKER_LADDER.index)
    idx = WORKER_LADDER.index(start_tier)
    local_failed = False
    tier = start_tier
    while idx < len(WORKER_LADDER):
        tier = WORKER_LADDER[idx]
        store.update(ctx.conn, tid, tier=tier, progress_note=f"attempting on {tier}")
        try:
            out, reason = _attempt(job, tier, feedback)
        except BudgetParked as parked:
            if tier != "local" and not local_failed:
                store.update(ctx.conn, tid, progress_note=f"{tier} over budget; drafting on local model")
                out, reason = _attempt(job, "local", feedback)
                if out is not None:
                    data = {**_finish(job, out.model_dump()), "drafted_by_local": True}
                    store.update(ctx.conn, tid, status="done", tier="local", output=data,
                                 progress_note="drafted by local model (budget cap)")
                    return Result("done", "local", data, drafted_by_local=True)
            store.update(ctx.conn, tid, status="parked", progress_note=f"parked: {parked.reason}")
            raise
        if out is not None:
            data = _finish(job, out.model_dump())
            store.update(ctx.conn, tid, status="done", tier=tier, output=data, progress_note=f"done on {tier}")
            return Result("done", tier, data)
        if tier == "local":
            local_failed = True
        feedback = reason
        idx += 1
        if idx < len(WORKER_LADDER):
            store.update(ctx.conn, tid, status="escalated", progress_note=f"{tier} failed: {reason}")
    return _exhaust(ctx, tid, f"all tiers failed; last: {feedback}", tier)


def _finish(job: Job, data: dict) -> dict:
    return job.tt.finish(job.inp, data, job.env) if job.tt.finish else data


def next_tier(tier: str | None) -> str | None:
    """Tier above `tier` on the worker ladder, or None at the top."""
    if tier is None:
        return WORKER_LADDER[0]
    i = WORKER_LADDER.index(tier)
    return WORKER_LADDER[i + 1] if i + 1 < len(WORKER_LADDER) else None
