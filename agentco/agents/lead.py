"""Department lead (Opus tier, reasoning only).

Events handled:
  mission_assigned {mission_id}            -> plan worker tasks
  task_run {task_id, tier?, feedback?}     -> run one worker task on the ladder
  batch_finished {mission_id}              -> review results; accept/reject, add tasks, or close
"""
from __future__ import annotations

import json
import re

from pydantic import BaseModel, Field, ValidationError

from .. import decisions, events, ladder, prompts, research_notes, vault
from ..schemas import strict_schema
from ..tasks import store
from ..tasks.catalog import CATALOG, catalog_for_prompt
from . import context as cx

SETTLED = ("done", "exhausted", "parked", "failed")


class NewTask(BaseModel):
    role: str = Field(description="Key of the team member who does it (must do this task type).")
    type: str = Field(description="One of the task catalog names.")
    input_json: str = Field(description="The task input as a JSON object string, with the catalog's input fields.")
    why: str


class Review(BaseModel):
    task_id: int
    accept: bool
    reason: str = Field(description="For a rejection: the specific, fixable problem.")


class LeadOutput(BaseModel):
    reviews: list[Review]
    new_tasks: list[NewTask]
    mission_complete: bool
    report: str = Field(description="If complete: the mission report. Otherwise: a one-line progress note.")
    questions_for_ceo: list[str] = Field(description="Only what you truly can't decide yourself (money, a change of "
                                                     "scope, an owner matter). Delivered with your mission report.")


SCHEMA = strict_schema(LeadOutput)


def _system(cfg, dept: str) -> str:
    lead = cfg.department(dept).lead if cfg.department(dept) else None
    who = f"\n\nYou are {lead.name}, the {dept.title()} Lead. {lead.personality}" if lead else ""
    return (f"{prompts.department_charter(dept)}{who}\n\n## Task catalog\n"
            f"{catalog_for_prompt(cfg.roles_for(dept))}")


# ---- worker side ------------------------------------------------------------------

def on_task_run(ctx, ev: events.Event) -> None:
    task_id = ev.payload["task_id"]
    task = store.get(ctx.conn, task_id)
    if task.status in ("done", "exhausted") and not ev.payload.get("tier"):
        return  # duplicate delivery
    ladder.run_task(ctx, task_id, start_tier=ev.payload.get("tier"), feedback=ev.payload.get("feedback"))
    after_worker(ctx, task_id)


def after_worker(ctx, task_id: int) -> None:
    """When every task under a mission has settled, wake the lead once for review."""
    task = store.get(ctx.conn, task_id)
    if task.parent_id is None:
        return
    kids = store.children(ctx.conn, task.parent_id)
    if any(k.status not in SETTLED for k in kids):
        return
    stamp = sum(k.attempts for k in kids)
    events.enqueue(ctx.conn, "batch_finished", {"mission_id": task.parent_id},
                   dedupe_key=f"batch:{task.parent_id}:{len(kids)}:{stamp}")


# ---- lead wakes -------------------------------------------------------------------

def on_mission_assigned(ctx, ev: events.Event) -> None:
    _wake(ctx, ev, ev.payload["mission_id"], "plan")


def on_batch_finished(ctx, ev: events.Event) -> None:
    _wake(ctx, ev, ev.payload["mission_id"], "review")


def _named_tasks(conn, mission, limit: int = 6, chars: int = 1500) -> str:
    """Results of earlier worker tasks (or reports of earlier missions) the mission text names as #id. Mission #825 was told to fix drafts
    #773 and #762, but a lead only saw its own mission's tasks, so it closed with nothing done."""
    ids = [int(n) for n in re.findall(r"#(\d+)", mission.input.get("mission", ""))]
    out = []
    for tid in dict.fromkeys(ids):
        r = conn.execute("SELECT id, type, status, output_json FROM tasks WHERE id=? AND department_id=? AND id != ? "
                         "AND (parent_id IS NULL OR parent_id != ?)",
                         (tid, mission.department_id, mission.id, mission.id)).fetchone()
        if r and r["type"] == "mission":
            # #941 (12-03) was told to include #859's rewrites "as they stand" but couldn't see #859's report.
            report = json.loads(r["output_json"] or "{}").get("report", "")
            if report:
                out.append(f"- mission #{r['id']} report: {cx.clip(report, chars * 2)}")
        elif r:
            out.append(f"- task #{r['id']} {r['type']} [{r['status']}]: {cx.clip(r['output_json'] or '', chars)}")
        if len(out) >= limit:
            break
    return "\n".join(out) or "None."


def _owner_now(conn) -> str:
    from .ceo import _owner_guidance
    return _owner_guidance(conn, 5) or "None."


def _shop_now(conn, cfg) -> str:
    from .ceo import _shop
    return _shop(conn, cfg)


def _last_notes(conn, mission_id: int) -> str:
    """Skipped or corrected tasks from the lead's previous wake. Without this the lead believes a task it
    asked for is running when code dropped it (#602/#603: design_file skipped three rounds running)."""
    row = conn.execute("SELECT detail_json FROM agent_log WHERE trigger LIKE ? ORDER BY id DESC LIMIT 1",
                       (f"% #{mission_id}",)).fetchone()
    notes = json.loads(row["detail_json"] or "{}").get("notes", []) if row else []
    return "\n".join(f"- {cx.clip(n, 400)}" for n in notes) or "Nothing skipped."


MAX_DESIGN_IMAGES = 6


def _with_designs(conn, cfg, mission_id: int, user: str):
    """The lead's message plus a preview image of each design waiting for its verdict, so it judges how the
    design looks, not just its SVG code. Only when the lead model can see images (Anthropic)."""
    if not cfg.model_for(cfg.agents.lead_tier).startswith("anthropic/"):
        return user
    import base64

    from ..tools import design
    blocks = [{"type": "text", "text": user}]
    rows = conn.execute("SELECT * FROM tasks WHERE parent_id=? AND type='design_file' ORDER BY id DESC",
                        (mission_id,)).fetchall()
    for r in [r for r in rows if cx.awaiting_review(r)][:MAX_DESIGN_IMAGES]:
        out, inp = json.loads(r["output_json"] or "{}"), json.loads(r["input_json"] or "{}")
        try:
            colour = (inp.get("mug_colors") or [None])[0]
            png = design.preview(out["svg"], inp["product"], on=design.MUG_COLORS.get(colour))
        except Exception:
            continue
        bg = " (transparent background: only the ink prints)" if design.SPECS[inp["product"]].transparent else ""
        if colour in design.MUG_COLORS:
            bg = f" (shown on the {colour} mug; also offered in {', '.join(inp['mug_colors'][1:]) or 'no other colour'})"
        blocks.append({"type": "text", "text": f"Preview of task #{r['id']}, {inp['product']}{bg}:"})
        blocks.append({"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                   "data": base64.b64encode(png).decode()}})
    return blocks if len(blocks) > 1 else user


def _wake(ctx, ev: events.Event, mission_id: int, mode: str) -> None:
    conn, cfg = ctx.conn, ctx.cfg
    mission = store.get(conn, mission_id)
    if mission.status in SETTLED:
        return
    dept = store.dept_key(conn, mission.department_id)
    agent = cx.agent_id(conn, dept, "lead")
    rounds = mission.attempts  # number of lead wakes on this mission so far
    force_close = mode == "review" and rounds >= cfg.agents.max_review_rounds
    store.update(conn, mission_id, status="running", attempts=rounds + 1)

    if mode == "plan":
        todo = ("Plan this mission: create the worker tasks needed to start. Leave reviews empty. "
                "Set mission_complete=false unless the mission needs no work at all.")
    elif force_close:
        todo = ("This mission has had its maximum review rounds. Do not create new tasks. Review every finished "
                "task (status done) by id as usual, including results that just came in, then set "
                "mission_complete=true and write the best report the accepted evidence supports, listing what "
                "remains unknown.")
    else:
        todo = ("Review every finished task (status done) by id: accept or reject with a specific reason. "
                "Decide what to do about exhausted tasks. Then either add tasks or, if the mission is answered "
                "as well as the evidence allows, set mission_complete=true and write the report.")

    if not force_close:
        # #679 and #709 lost 15 and 7 planned tasks to this cap without the lead ever being told it existed.
        todo += (f" You can add at most {cfg.agents.max_new_tasks_per_wake} new tasks per wake; code drops the rest, "
                 "so list the most important first and plan the remaining work for later rounds.")
    if mode == "review" and not force_close:
        todo += (f" This is review round {rounds} of {cfg.agents.max_review_rounds}; after the last one the mission "
                 "closes with what has been accepted, so run steps in parallel where you can.")
    user = cx.assemble([
        ("Mission", f"#{mission_id}: {mission.input.get('mission', '')}"),
        ("What to do now", todo),
        ("What code did with your last instructions (fix anything skipped)", _last_notes(conn, mission_id)),
        # The mission text was written when it started; the owner may have decided things since (dropped a
        # design, posted listings). Newer owner word wins over the mission text.
        ("The owner's latest direction (newer than the mission text; it wins where they differ)", _owner_now(conn)),
        *([("Our Etsy shop (live)", _shop_now(conn, cfg))] if dept == "shop" else []),
        ("Earlier tasks and missions the mission names (their results, for reuse)", _named_tasks(conn, mission)),
        ("Tasks so far", cx.mission_tasks(conn, mission_id, cfg.agents.context_chars - 8000)),
        ("Sites that refuse fetches", cx.refusing_sites(conn)),
        ("Budget", cx.budget_line(conn, cfg)),
    ], cfg.agents.context_chars)

    cx.set_status(conn, agent, "working", mission_id)
    try:
        comp, cost = ctx.complete(cfg.agents.lead_tier, _system(cfg, dept),
                                  [{"role": "user", "content": _with_designs(conn, cfg, mission_id, user)}],
                                  line=f"lead.{dept}", task_id=mission_id, schema=SCHEMA,
                                  max_tokens=cfg.agents.max_tokens_per_wake)
        out = LeadOutput.model_validate(comp.data if comp.data is not None else json.loads(comp.text))
    finally:
        cx.set_status(conn, agent, "idle")

    notes = _apply(ctx, mission, dept, out, allow_new=not force_close)
    if out.questions_for_ceo:
        # Held until the mission report: one CEO wake per mission instead of one per question.
        m = store.get(conn, mission_id)
        qs = m.input.get("questions_for_ceo", []) + [q for q in out.questions_for_ceo if q.strip()]
        store.update(conn, mission_id, input_json=json.dumps({**m.input, "questions_for_ceo": qs[-8:]}, sort_keys=True))
    if force_close and not out.mission_complete:
        out.mission_complete = True
        notes.append("closed after max review rounds")
    if out.mission_complete:
        _close(ctx, mission_id, out.report)
    elif not _has_open_work(conn, mission_id) and any("invalid input" in n for n in notes):
        # #914 (12-03): both listing_draft tasks had a stray "}," after the JSON, were skipped, and the stuck guard
        # closed the mission before its main step. Give the lead another round (bounded by max_review_rounds) to
        # fix them; it sees the skip notes in "What code did with your last instructions".
        events.enqueue(conn, "batch_finished", {"mission_id": mission_id})
        store.update(conn, mission_id, progress_note=cx.clip(out.report, 500))
    elif not _has_open_work(conn, mission_id):
        # Stuck guard: nothing running and the lead added nothing -> close rather than loop.
        _close(ctx, mission_id, out.report or "Closed: lead produced no further work.")
        notes.append("closed: no further work produced")
    else:
        store.update(conn, mission_id, progress_note=cx.clip(out.report, 500))

    cx.log(conn, agent, ev.id, f"{ev.type} #{mission_id}",
           cx.clip(out.report, 300) if out.mission_complete else f"{mode}: {cx.clip(out.report, 200)}",
           {"reviews": [r.model_dump() for r in out.reviews], "new_tasks": [t.model_dump() for t in out.new_tasks],
            "notes": notes}, comp.model, cost)


def _apply(ctx, mission: store.Task, dept: str, out: LeadOutput, allow_new: bool) -> list[str]:
    conn, cfg = ctx.conn, ctx.cfg
    notes: list[str] = []
    kids = {k.id: k for k in store.children(conn, mission.id)}

    for r in out.reviews:
        k = kids.get(r.task_id)
        if k is None or k.status != "done":
            notes.append(f"ignored review of task {r.task_id} (not a finished task of this mission)")
            continue
        if r.accept:
            store.update(conn, k.id, progress_note=f"accepted by lead: {cx.clip(r.reason, 200)}")
            continue
        nt = ladder.next_tier(k.tier)
        if nt is None:
            store.update(conn, k.id, status="exhausted", progress_note=f"rejected at top tier: {r.reason}")
            notes.append(f"task {k.id} rejected at top tier -> exhausted")
            continue
        store.update(conn, k.id, status="pending", progress_note=f"rejected by lead: {r.reason}")
        events.enqueue(conn, "task_run", {"task_id": k.id, "tier": nt, "feedback": r.reason})

    if not allow_new:
        return notes
    for t in out.new_tasks[: cfg.agents.max_new_tasks_per_wake]:
        tt = CATALOG.get(t.type)
        if tt is None:
            notes.append(f"skipped unknown task type {t.type!r}")
            continue
        try:
            inp = tt.input_model.model_validate(_loads_lenient(t.input_json)).model_dump()
        except (json.JSONDecodeError, ValidationError) as e:
            notes.append(f"skipped {t.type} task with invalid input: {cx.clip(str(e), 200)}")
            continue
        if store.exists_sibling(conn, mission.id, t.type, inp):
            notes.append(f"skipped duplicate {t.type} task")
            continue
        role = _pick_role(cfg, dept, t.role, t.type, notes)
        if role is None:
            continue
        tid = store.create(conn, mission.department_id, t.type, inp, parent_id=mission.id,
                           agent_id=store.role_agent_id(conn, role))
        events.enqueue(conn, "task_run", {"task_id": tid})
    if len(out.new_tasks) > cfg.agents.max_new_tasks_per_wake:
        notes.append(f"dropped {len(out.new_tasks) - cfg.agents.max_new_tasks_per_wake} task(s) over the per-wake cap")
    return notes


def _pick_role(cfg, dept: str, asked: str, task_type: str, notes: list[str]) -> str | None:
    """The role the lead named, if it belongs to this department and does this task type; otherwise the
    first team member who does it. None if nobody in the department does this type."""
    team = cfg.roles_for(dept)
    if not team:
        return None if cfg.roles else "__none__"  # no roster configured: unassigned tasks allowed
    by_key = {r.key: r for r in team}
    r = by_key.get(asked.strip().lower())
    if r and task_type in r.task_types:
        return r.key
    fallback = next((r for r in team if task_type in r.task_types), None)
    if fallback is None:
        notes.append(f"skipped {task_type} task: nobody in {dept} does that task type")
        return None
    notes.append(f"{task_type} task assigned to {fallback.key} (lead named {asked!r})")
    return fallback.key


def _loads_lenient(text: str) -> dict:
    """A task's input JSON. Leads sometimes leave a list's trailing "}," or "]" after the object (#914); that
    tail is dropped. Anything else after the object is still an error."""
    obj, end = json.JSONDecoder().raw_decode(text.strip())
    if text.strip()[end:].strip(" \n\t,}]"):
        raise json.JSONDecodeError("Extra data", text, end)
    return obj


def _has_open_work(conn, mission_id: int) -> bool:
    return any(k.status not in SETTLED for k in store.children(conn, mission_id))


def _close(ctx, mission_id: int, report: str) -> None:
    did = close_without_lead(ctx.conn, ctx.cfg, mission_id, report, note="mission complete")
    notifier = (getattr(ctx, "tools", None) or {}).get("notify")
    if did and notifier is not None:
        row = decisions.get(ctx.conn, did)
        notifier.send("Designs ready for your review", row["question"] + ".",
                      click=ctx.cfg.notify.click_url or vault.obsidian_uri(ctx.cfg, row["vault_path"]), tags="art")


def accepted_designs(conn, mission_id: int) -> list:
    """The design files a mission's lead accepted, minus ones it called superseded, and only the newest per product
    and text: leads often accept a redo next to the original (#757/#771, #793/#805), and the owner should review,
    and Printify should get, one file per design."""
    from ..tools import design
    rows = [r for r in conn.execute("SELECT * FROM tasks WHERE parent_id=? AND type='design_file' AND status='done' "
                                    "ORDER BY id", (mission_id,))
            if (r["progress_note"] or "").startswith("accepted by lead")
            and "superseded" not in r["progress_note"].lower()]
    newest = {}
    for r in rows:
        inp = json.loads(r["input_json"] or "{}")
        newest[(inp.get("product"), " ".join(design.words(inp.get("text", ""))) or r["id"])] = r
    keep = {r["id"] for r in newest.values()}
    return [r for r in rows if r["id"] in keep]


def design_review(conn, cfg, mission_id: int) -> int | None:
    """One owner decision per mission listing the designs its lead accepted, with the images embedded in the
    vault note. The owner approves or asks for changes; the answer goes to the CEO like any decision."""
    if conn.execute("SELECT 1 FROM decisions WHERE kind='design_review' AND json_extract(payload_json, "
                    "'$.mission_id')=?", (mission_id,)).fetchone():
        return None   # a retry of the close: already raised
    rows = accepted_designs(conn, mission_id)
    if not rows:
        return None
    parts = []
    for r in rows:
        inp, out = json.loads(r["input_json"]), json.loads(r["output_json"] or "{}")
        parts.append(f"### Design task #{r['id']} ({inp.get('product')})\nText: {inp.get('text') or '(none)'}\n"
                     f"Concept: {cx.clip(inp.get('concept', ''), 300)}\n"
                     + (f"![[{out['png_path']}]]\nFiles: {vault.wikilink(out['png_path'], 'print PNG')}, "
                        f"{vault.wikilink(out['svg_path'], 'SVG master')}" if out.get("png_path") else ""))
    n = len(rows)
    return decisions.create(
        conn, cfg, kind="design_review", raised_by="shop lead", payload={"mission_id": mission_id},
        question=f"Review {n} design(s) from mission #{mission_id}",
        context="The lead accepted these designs. Nothing is listed or uploaded until you approve.\n\n"
                + "\n\n".join(parts),
        options=["Approve all", "Approve some, reject others (say which task numbers)",
                 "Changes needed (say which design and what to change)"],
        blocking="Listing drafts and uploads for these designs")


POST_STEPS = """## How to post (about 20 min setup, then about 5 min per mug)
**One-time setup**
1. Etsy: open your seller shop if you don't have one (Etsy.com > Sell on Etsy). Finish its setup so the shop is active: Printify can't publish to a shop that isn't.
2. Etsy: Shop Manager > Settings > Production partners > Add a new partner. Name it e.g. "A print shop", say it prints your designs on mugs, and give its location. Use Etsy.com, not the app.
3. Printify: create a free account at printify.com. Store menu (top left) > Manage my stores > Connect > Etsy, sign in to Etsy and click Grant access.

**For each mug below**
1. Printify: Catalog > search "11oz" > the white ceramic mug > choose a print provider (US, good rating) > Start designing.
2. Upload the PNG from this note. It is already the full wrap size (2700x1100), so it should fill the print area: check the preview and mockups, and that no text sits under the handle.
3. Set the retail price ($22.95 is the working price for these mugs until Finance confirms margins), then Publish to your Etsy store.
4. Etsy: open the new listing (Shop Manager > Listings). Paste the title, tags and description from this note. Under "Who made it?" pick "Another company or person" and choose your production partner. Make sure nothing says handmade. Save.
5. Optional, 2 min: search the phrase at tmsearch.uspto.gov. The company's IP check passed it but can't search trademark databases.

Later edits made in Printify need "Publish changes". Each Etsy listing costs $0.20 to post."""


def launch_pack(conn, cfg, decision) -> str | None:
    """After the owner answers a design review: a vault note with each approved design's print file and its
    accepted listing text, plus the posting steps. Plain code. Approval = '1'/'approve...' (all), or the design
    task numbers the owner names; 'changes' with no numbers approves nothing."""
    rows = approved_designs(conn, decision)
    if not rows:
        return None
    return _write_pack(conn, cfg, decision, rows)


def approved_designs(conn, decision) -> list:
    """The design tasks the owner approved in a design_review answer: '1'/'approve...' = all the lead accepted
    (minus superseded ones); named task numbers = those; 'changes' with no numbers = none."""
    import re
    mid = json.loads(decision["payload_json"] or "{}").get("mission_id")
    answer = (decision["answer"] or "").lower()
    dropped = {r["task_id"] for r in conn.execute("SELECT task_id FROM design_flags WHERE status='dropped'")}
    rows = [r for r in accepted_designs(conn, mid) if r["id"] not in dropped]
    named = {int(n) for n in re.findall(r"\d+", answer)} & {r["id"] for r in rows}
    if named:
        return [r for r in rows if r["id"] in named]
    if answer.strip() == "1" or (re.search(r"\b(approve|approved|yes|all|good|ok|great)\b", answer)
                                 and not re.search(r"\b(change|changes|reject|no)\b", answer)):
        return rows
    return []


def concept_name(concept: str) -> str:
    """The name a concept starts with ("Burgundy Row of Hearts: ..."), lower-case, or '' if it has none."""
    m = re.match(r"\s*([^:.\n]{8,80})[:.]", concept or "")
    return m.group(1).strip().lower() if m and len(m.group(1).split()) >= 2 else ""


def _matches(listing_input_json: str, text: str, design_id: int | None, concept: str = "") -> bool:
    """A listing belongs to a design if it carries the design's exact text, or (art with no words, owner
    2026-12-03) names the design task as #id, or (12-05) its concept starts with the design concept's name:
    designs and listings queued in the same round can't know each other's ids (#1474's four coloured mugs)."""
    from ..tools import design
    key = " ".join(design.words(text))
    if key and key in " ".join(design.words(listing_input_json)):
        return True
    if design_id is not None and re.search(rf"#{design_id}(?!\d)", listing_input_json) is not None:
        return True
    name = "" if key else concept_name(concept)
    if not name:
        return False
    try:
        listing_concept = str(json.loads(listing_input_json).get("concept", ""))
    except (ValueError, AttributeError):
        return False
    other = concept_name(listing_concept)
    short, long_ = sorted((name, other), key=len)
    return bool(short) and long_.startswith(short)   # "Snowflake Constellation" ~ "... Constellation on Forest Green"


def listing_for(conn, text: str, design_id: int | None = None, concept: str = "") -> dict | None:
    """The newest accepted listing draft for a design (by its exact text, #id or concept name), as its output dict."""
    for x in conn.execute("SELECT * FROM tasks WHERE type='listing_draft' AND status='done' ORDER BY id DESC"):
        if (x["progress_note"] or "").startswith("accepted by lead") and _matches(x["input_json"], text, design_id, concept):
            return json.loads(x["output_json"])
    return None


def _write_pack(conn, cfg, decision, rows) -> str:
    from ..tools import design, printify
    mid = json.loads(decision["payload_json"] or "{}").get("mission_id")
    listings = [r for r in conn.execute("SELECT * FROM tasks WHERE type='listing_draft' AND status='done' ORDER BY id DESC")
                if (r["progress_note"] or "").startswith("accepted by lead")]
    parts = []
    for r in rows:
        inp, out = json.loads(r["input_json"]), json.loads(r["output_json"] or "{}")
        key = " ".join(design.words(inp.get("text", "")))
        sec = (f"## {inp.get('text') or inp.get('concept', '')[:60]}\n![[{out['png_path']}]]\n"
               f"Print file: {vault.wikilink(out['png_path'], 'PNG')} · Master: {vault.wikilink(out['svg_path'], 'SVG')}"
               f" · {out.get('print_size', '')} · design task #{r['id']}\n")
        if bg := design.background(out.get("svg", "")):
            sec += f"Background colour: **{bg}** (RGB {design.rgb(bg)}). Match the mug colour to this for a seamless look.\n"
        if inp.get("mug_colors"):
            sec += f"Coloured mug in: **{', '.join(inp['mug_colors'])}** (enable these colour variants).\n"
        lst = next((x for x in listings if _matches(x["input_json"], inp.get("text", ""), r["id"],
                                                         inp.get("concept", ""))), None)
        if lst:
            lo = json.loads(lst["output_json"])
            sec += (f"\n**Title**\n```\n{lo['title']}\n```\n**Tags**\n```\n{', '.join(lo['tags'])}\n```\n"
                    f"**Description**\n```\n{lo['description']}\n```\nListing draft task #{lst['id']}\n")
        else:
            sec += "\n*No accepted listing draft yet: the Shop drafts one next.*\n"
        parts.append(sec)
    body = (f"# Launch pack: {len(rows)} design(s) from mission #{mid}\n\nApproved by the owner (decision {decision['id']}). "
            "Nothing has been posted: the owner posts.\n\n"
            + ("Each PNG is also being uploaded to your Printify media library (named `<task> <text>.png`). Mugs "
               "with listing text also get a **draft product** in Printify (design placed, title, tags, description "
               "and intro price filled in, background matched). Drafts are never published by the company: open "
               "My Products in Printify, choose Printify's mockup photos as the listing images, adjust anything, and click Publish yourself.\n\n"
               if printify.configured() else "")
            + POST_STEPS + "\n\n---\n\n" + "\n---\n\n".join(parts))
    path, _ = vault.write_once(conn, cfg, "launch_pack", str(decision["id"]), f"{vault.REPORTS}/Shop",
                               f"Launch pack - decision {decision['id']}", {"type": "launch_pack", "mission": mid,
                               "decision": decision["id"], "status": "ready to post"}, body)
    return path


def close_without_lead(conn, cfg, mission_id: int, report: str, note: str = "closed by code") -> int | None:
    """Close a mission: research notes to the vault first (idempotent, so a retry is safe), then the
    status change and the report to the CEO. Returns the design-review decision id, if one was raised."""
    research_notes.write_for_mission(conn, cfg, mission_id)
    did = design_review(conn, cfg, mission_id)
    store.update(conn, mission_id, status="done", output={"report": report}, progress_note=note)
    events.enqueue(conn, "mission_report", {"mission_id": mission_id}, dedupe_key=f"mission_report:{mission_id}")
    return did
