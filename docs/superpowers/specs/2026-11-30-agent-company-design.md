# Agent Company — Design

Date: 2026-11-30
Status: approved by owner 2026-11-30

## 1. Intent

The owner wants a self-running "company" of AI agents whose first job is finding ways to make the owner money. A CEO agent and department leads plan and decide; cheaper worker agents do the bulk work. The owner acts as the board: reads reports, answers decision questions, approves anything that spends money or touches the outside world.

The company is shown as a top-down pixel-art office building. Each department is a room with agents at desks, so the owner can see at a glance who is working, who is waiting on them, and what each department has produced.

Why it matters: the owner has ~10 hours/week (mostly weekends). The company should do the searching, vetting, and grunt work so those hours go to decisions and the few tasks only a human can do.

## 2. Goals

1. **Event-driven org.** CEO and department leads (Opus) wake only on events or schedules, never loop continuously.
2. **Cost-tiered workers.** Bulk work runs on the cheapest model that succeeds; escalation is automatic and objective.
3. **Hard budget.** Total Claude API + search spend ≤ $100/month, enforced before each call.
4. **Reports.** Each department writes a report on its cadence (daily default, configurable). CEO writes a daily company report and a morning brief.
5. **Decision queue.** CEO surfaces questions only the owner can answer, each morning. Owner answers; answers flow back as events that wake the CEO.
6. **Obsidian memory.** A new, dedicated vault holds reports, research notes, decisions, and department knowledge as readable markdown.
7. **Pixel-art office UI.** Layout A (single floor plan), pixel-art sim style. Click a room to see its work.
8. **First mission: broad money-making research.** Ranked shortlist of opportunities with evidence.
9. **Two modes on one machine.** Build mode (all tiers on local Ollama, zero cost) for development and tests; live mode (real model ladder) for production. Both run on the dedicated M1 Mac (16GB).

## 3. Non-goals (v1)

- No continuous/"thinking" loops for Opus agents.
- No autonomous spending, publishing, account creation, emailing, or contacting people. All gated by owner approval.
- No Development department building real products yet. The room exists; it gets tasks only after the owner approves a plan, and only on the M1.
- No multi-company floors yet. Data model leaves room for it (see §10).
- No remote/internet access to the UI. Local network only.

## 4. Anti-goals (failure even if it "works")

- **Runaway cost.** Any path where spend can exceed the cap. Pre-call budget checks are mandatory.
- **Fabricated research.** Agents inventing stats, sources, revenue figures, or "progress." Every factual claim in a report needs a source URL; unknowns are marked `[TBD: no evidence]`.
- **Acting without approval.** Any external side effect without an approved decision.
- **Anything from the owner's employer.** It has no part in this. No employer vaults, files, skills, branding, or client info are read or used, and the employer's existing vaults must never be touched by the system.
- **Software IP created on the work laptop.** Development work that produces product code happens only on the M1.
- **A pretty office with nothing behind it.** UI status must reflect real task state, not animation for its own sake.

## 5. Constraints

- **Budget:** $100/month total paid API (Claude + search). Suggested starting split (configurable): CEO $25, department leads $40, worker escalations $20, search $10, reserve $5.
- **Hardware (production):** M1 Mac, 16GB RAM. Must run headless-ish, plugged in, prevented from sleeping (`caffeinate` or power settings).
- **Build machine = production machine = the M1.** All code for this system is written on the M1 using the owner's personal Claude account. The work laptop was used only for this design conversation; no system code exists or will be written there.
- **Accounts:** Personal Anthropic account and API key only. Nothing on the owner's work accounts.
- **Owner time:** ~10 h/week, mostly weekends.
- **Starting capital:** minimal; any spend is an owner decision.

## 6. Decisions made with the owner

| Topic | Decision |
|---|---|
| Orchestrator | Build our own lean orchestrator (not Paperclip / CrewAI / etc.), borrowing proven patterns. |
| Wake model | Opus agents wake only on events/callbacks or scheduled report times. A plain-code dispatcher is the only always-running piece. |
| Model ladder | Haiku 5.5 is the default worker. Escalate to Sonnet 5.5 on objective failure. Opus 5.5 for CEO and leads, reasoning only. Ollama is optional per task type (high-volume, low-stakes jobs) and is the stand-in for every tier in build mode. |
| Memory | New dedicated Obsidian vault for this company. |
| UI layout | Layout A: single floor plan, rooms per department, CEO office, Boardroom. Future companies get separate floors. |
| UI style | Pixel-art sim: characters at desks, speech bubbles, characters walk to lead/CEO on escalation. |
| Mission | Wide-open first research round, nothing ruled out in advance. Owner has seen AI art on print-on-demand (Etsy mugs) as one example. |
| Capital | Low-capital preferred; bigger asks discussed per opportunity. |
| Morning brief | Yes. |
| Software IP | Everything — this system and any products — is developed only on the M1 under personal accounts. |

### Calls made by the designer (owner may override)

| Topic | Call |
|---|---|
| Meaning of approval in v1 | Approving an opportunity produces an owner to-do list or a new research mission. The system takes **no external actions** in v1 (no posting, accounts, emails, listings). Acting on approvals is v2. |
| Budget exhausted | Morning brief + decision queue get a **reserved budget slice** (e.g. $8 of the CEO's $25) so they never go silent. Other work over cap falls back to local Ollama; anything produced that way is labeled "drafted by local model". If even the reserve is gone, a plain-code brief lists open decisions and task status. |
| Morning brief delivery | By ~7am: CEO office in UI, vault note, phone push with link. |

### Resolved at plan time (2026-11-30)

- **Paid tuning before go-live: yes, $10–15** of the first month's $100. Original question: Build mode runs everything on Ollama, which behaves differently from Haiku/Sonnet/Opus (tool calling, JSON reliability, caching, Batch API). Proposed: allow ~$10–15 of the first month's $100 for a live tuning phase. If the owner declines, plan a cautious ramp instead: lower initial cap, Research only, owner manually checks the first reports.

## 7. Architecture

```
            ┌──────────────── M1 Mac (launchd services) ────────────────┐
            │                                                           │
 Owner ◀──▶ │  Web UI (pixel office)  ◀── WebSocket/SSE ──  API server   │
 (browser,  │                                                ▲          │
  phone)    │                                                │          │
            │  Dispatcher (always on, no LLM) ── SQLite (tasks, events, │
            │     │  clock + event queue           budgets, agents)     │
            │     ├─▶ wakes Opus agents (CEO, leads)                    │
            │     ├─▶ runs workers (Haiku/Sonnet/Ollama)                │
            │     └─▶ budget gate before every paid call                │
            │                                                           │
            │  Obsidian vault (markdown) ◀── reports, notes, decisions  │
            └───────────────────────────────────────────────────────────┘
                    │ Anthropic API   │ Search API   │ Ollama (local)
```

### 7.1 Dispatcher (always on, no model cost)
- Long-running process under launchd (`KeepAlive`, `RunAtLoad`).
- Owns the event queue and schedule. Polls SQLite (or is notified) for new events; fires scheduled events (report times, morning brief).
- For each event, decides which agent wakes, assembles its context from SQLite + vault, runs it, records results.
- Enforces concurrency (e.g. max N workers in flight; one Ollama job at a time on the M1).
- Survives crashes: all state is in SQLite; on restart it resumes pending tasks. Tasks in flight at crash are retried once.

### 7.2 Events that wake an Opus agent
- Scheduled: department report time; CEO daily report; CEO morning brief.
- Worker batch finished (lead reviews results).
- Worker escalation exhausted (Sonnet also failed) → lead decides.
- Owner answered a decision → CEO.
- Lead requests CEO input / cross-department handoff → CEO.
- Budget threshold crossed (e.g. 75%, 100% of a department cap) → CEO.
- New mission/direction from owner → CEO.

Each wake is a fresh session: context is built from current task list, recent summaries, relevant vault notes, and the agent's standing charter. No ever-growing chat history.

### 7.3 Agents and roles
- **CEO (Opus):** sets priorities, assigns missions to leads, synthesizes department reports into the daily company report, writes the morning brief, owns the decision queue, reacts to owner answers.
- **Department lead (Opus):** breaks missions into worker tasks, reviews worker output, decides escalations, writes the department report, raises decisions/questions to the CEO.
- **Workers (Haiku default):** do one bounded task each (search, fetch+summarize page, extract data, score an idea, draft text). Return structured output.

### 7.4 Model ladder and escalation
Per-task-type config chooses the starting tier: `ollama | haiku | sonnet`. Escalation goes up one tier when any objective check fails:
1. Output fails schema validation / invalid JSON.
2. Tool call errors or task-specific check fails (e.g. a cited URL doesn't appear in fetched sources).
3. For tasks marked `consensus`, two samples disagree materially.
4. Lead rejects the output on review (lead gives a reason; retry goes up a tier).

Max one retry per tier; after Sonnet fails, the task goes to the lead as an exhausted escalation. Opus never does worker tasks.

Model IDs (live mode): `claude-opus-5-5`, `claude-sonnet-5-5`, `claude-haiku-5-5`. Build mode maps all three to configured Ollama models.

### 7.5 Budget enforcement
- Every paid call (LLM or search) goes through one gate: estimate cost from token counts → check department and global monthly remaining → allow or park.
- Parked tasks appear in the decision queue ("Research hit its cap; raise it by $X or wait until next month?").
- Actual cost recorded from API usage after each call; ledger in SQLite.
- Per-run caps: max tokens and max tool turns per agent wake.
- Global kill switch (config flag + UI button) halts all paid calls.
- Owner also sets a spend limit in the Anthropic Console as a backstop.
- Cost levers used by default: prompt caching of stable charters/system prompts, Batch API for non-urgent report generation, workers pre-summarize so Opus sees summaries not raw pages.

### 7.6 Research tooling
- Web search via a paid search API (Brave preferred for cost) with optional self-hosted SearXNG fallback. Search calls count against the search budget.
- Page fetching done by our own code; text extracted and summarized by workers so raw pages never reach Opus.
- Every research note stores source URLs and fetch dates.

### 7.7 Integrity rules (all agents)
- No claim without a source; unknowns marked `[TBD: no evidence]`.
- Reports distinguish "found evidence" from "agent opinion."
- Lead review checks that citations exist in the fetched-source set.
- Hard rules in every charter: no spam, no ToS violations, no fake reviews, no impersonation, no external action without approved decision.
- Research flags possible conflicts with the owner's day job (moonlighting/IP). The owner supplies any relevant constraints; agents never look at employer material.

## 8. Reports, brief, and decision queue

- **Department report:** cadence per department (default daily, configurable). Sections: what was done, findings with sources, what's next, blockers, spend this period.
- **CEO daily report:** synthesis across departments, priorities for tomorrow, spend vs budget.
- **Morning brief (by ~7am, configurable):** short. Top items, decisions needed, anything urgent. Shown in the CEO office, written to the vault, and pushed to the owner's phone as a notification with a link (push channel left to builder; ntfy-style free service is fine).
- **Decision queue:** each decision has: question, context, options, CEO recommendation, cost/risk, deadline (optional). Owner answers in the UI (or by editing the decision note in the vault). Answer → event → CEO wakes and acts. Unanswered decisions carry over and are re-surfaced in the next brief.
- Reports are kept as history (dated notes), never overwritten.

## 9. Obsidian vault

New vault, e.g. `~/AgentCo-Vault` (name/location left to builder; must be outside any employer folder). Suggested structure:

```
00 Inbox/            owner drops ideas or directions here (picked up as events)
01 Briefs/           YYYY-MM-DD morning brief
02 Reports/CEO/      daily company reports
02 Reports/<Dept>/   department reports
03 Decisions/        one note per decision; status: open/answered/closed
04 Research/         one note per opportunity, sources, scores
05 Departments/      charters, playbooks, standing knowledge
06 Ledger/           monthly spend summaries (generated)
```

SQLite is the source of truth for live state (tasks, events, budgets, agent status). The vault is the source of truth for knowledge and human-readable outputs. The system writes markdown with frontmatter so notes are queryable.

## 10. Office UI

- **Served locally** by the API server on the M1; viewable from any browser on the home network.
- **Layout A:** one floor = one company. Rooms: CEO Office, Boardroom (reports + decision queue), and one room per department (v1: Research, Development, Finance). Room size reflects activity/headcount.
- **Pixel-art sim:** each agent is a character at a desk. Speech bubble shows the current task in a few words. States: working, waiting-on-owner, escalated, idle/asleep. Escalation animates the character walking to the lead's or CEO's office.
- **Click a room:** panel with current tasks (owner agent, model tier, status, age), latest report + history, department budget used/remaining.
- **CEO Office:** morning brief, daily report, decision queue with answer controls.
- **Global bar:** total spend this month vs $100, kill switch, mode indicator (build/live).
- **Live updates** via WebSocket or SSE; no manual refresh.
- **Floors:** data model includes `company_id`/`floor` so a second company can be added later as another floor reached by an elevator. Not built in v1.
- **Art:** free-license pixel office tileset or simple custom sprites. Status must be legible over art (status dots/badges in addition to animation).

## 11. Departments at launch

| Department | Lead | v1 role |
|---|---|---|
| CEO | Opus | Priorities, synthesis, brief, decisions |
| Research | Opus | Active. First mission: broad money-making opportunity scan |
| Finance | Opus (rare wakes) | Budget ledger, spend reports, cost/revenue models for shortlisted opportunities. Most ledger work is plain code. |
| Development | Opus (dormant) | Room exists. No tasks until owner approves a plan, and only on the M1. |

New departments (e.g. Marketing, Operations) are added by config: charter + report cadence + budget share + room.

### First mission (Research)
Wide-open scan for money-making opportunities suited to low capital and ~10 h/week owner time. Each opportunity scored on: startup cost, owner hours/week, time to first dollar, realistic monthly income range, risk, automation potential (how much the company can run itself), and evidence strength. Output: ranked shortlist with sourced evidence; CEO brings the top few to the owner as decisions. Nothing is ruled out before this first round.

## 12. Modes and deployment

- **Build mode** (M1): all model tiers mapped to local Ollama; search can be stubbed or limited; no paid calls. Used to test the full event → agent → report → UI loop. Note: on 16GB, build-mode Ollama models are 7–9B class, so build-mode output quality is a plumbing test, not a quality test.
- **Live mode** (M1): real model ladder with owner's personal Anthropic API key; budget gate active.
- One config file selects mode, model mapping, budgets, cadences, vault path, departments.
- Deployment on M1: launchd LaunchAgents for dispatcher and API server, Ollama app with `OLLAMA_CONTEXT_LENGTH` ≥ 16k and keep-alive set; sleep prevented. Secrets in a local `.env`, never committed.
- M1 local models: 7–9B class (e.g. a current Qwen 8B); exact tags chosen at deploy.

## 13. Left to the builder

- Language/framework choices for dispatcher, API server, and UI (suggested: Python + SQLite + Anthropic Python SDK for backend; a 2D game library such as Phaser for the pixel office).
- Exact SQLite schema, event types beyond §7.2, task-type catalog.
- Prompt/charter wording for each role.
- Push notification channel for the morning brief.
- Search provider wiring and fallback.
- Tileset/sprite sourcing.
- Vault folder name and location (outside employer folders).
- Test strategy (build mode should allow end-to-end tests with no paid calls).
