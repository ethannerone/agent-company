# Agent Company — Implementation Plan

Date: 2026-11-30
Spec: `docs/superpowers/specs/2026-11-30-agent-company-design.md` (approved 2026-11-30)
Status: draft for owner review

## 0. Owner answers recorded

- Design approved as written, including the three "calls made by the designer".
- Paid tuning before go-live: **allowed, $10–15** from the first month's $100 (milestone M6).

## 1. Stack choices (builder's calls)

| Area | Choice | Why |
|---|---|---|
| Language | Python ≥ 3.12 (3.12.6 is already on the M1) | Matches the spec. No need to wait on a 3.13 install. |
| Packaging | `venv` + `pyproject.toml`, `pip install -e '.[dev]'` | No extra tools to install. |
| DB | stdlib `sqlite3`, WAL mode, hand-written SQL migrations in `agentco/migrations/` | Small schema. No ORM needed. |
| Config | `config.yaml` (gitignored) from `config.example.yaml`. Secrets come from `.env`. | One file selects mode, models, budgets, cadences, vault path and departments. |
| Validation | `pydantic` v2 | Worker output schemas, config, API models. |
| Claude | `anthropic` Python SDK | Caching, Batch API and usage reporting. |
| Ollama | Native `/api/chat` over `httpx`, using `format` = JSON schema and `tools` | No OpenAI SDK dependency. Structured output works on 8B models. |
| Search | Brave Search API. Build mode uses a fixture-backed stub. | Cheapest per the research notes. Add the SearXNG fallback later if needed. |
| Page fetch | `httpx` + `trafilatura` for text extraction | Raw HTML never reaches a model. |
| API server | FastAPI + uvicorn, SSE for live updates | SSE is enough for one-way updates. Answers go through plain POST. |
| UI | Static HTML/JS served by FastAPI, with Phaser 3 vendored as one file under `web/vendor/` | **No Node build step**, so Node isn't needed on the M1. |
| Push | ntfy.sh topic (random, unguessable name in `.env`) | Free and needs no account. |
| Tests | `pytest`. A `FakeProvider` gives deterministic scripted model replies. `@pytest.mark.ollama` marks tests that need a running Ollama. | CI-style tests make no network calls. Build-mode end-to-end tests use Ollama. |
| Services | launchd LaunchAgents (`deploy/*.plist`) for the dispatcher and API, plus `caffeinate` | As in the spec. |

## 2. Repository layout (target)

```
agentco/
  config.py          load + validate config.yaml/.env; mode = build|live
  db.py              connection, migrations runner
  migrations/        001_init.sql, ...
  events.py          event types, enqueue/claim/complete
  dispatcher.py      main loop: schedule → events → handlers; concurrency; crash recovery
  scheduler.py       cron-like report/brief times → scheduled events
  budget.py          estimate, gate (allow/park), ledger, kill switch, reserve slice
  providers/         base.py (interface), anthropic_.py, ollama.py, fake.py
  ladder.py          tier selection, objective checks, escalation
  agents/            ceo.py, lead.py, worker.py, context.py (fresh-session context builder)
  prompts/           charters/*.md, task_types/*.md
  tasks/             catalog.py (task-type registry: start tier, schema, checks, consensus)
  tools/             search.py (brave, stub), fetch.py
  vault.py           write notes w/ frontmatter, inbox watcher, decision-note sync
  notify.py          ntfy push
  api/               app.py, routes, sse.py
web/                 index.html, office.js, panels.js, assets/, vendor/phaser.min.js
deploy/              com.agentco.dispatcher.plist, com.agentco.api.plist, install.sh
tests/
scripts/             dev helpers (seed, run-once, cost report)
```

## 3. Core data model (first migration)

- `companies(id, name)`, `departments(id, company_id, name, charter_path, report_cron, budget_cents, room)`
- `agents(id, department_id, role[ceo|lead|worker], name, status[idle|working|waiting_owner|escalated|asleep], current_task_id)`
- `events(id, type, payload_json, due_at, status[pending|claimed|done|failed], attempts, created_at)`
- `tasks(id, department_id, parent_id, type, input_json, output_json, tier, status[pending|running|done|escalated|exhausted|parked|failed], attempts, progress_note, created_at, updated_at)`
- `task_attempts(id, task_id, tier, model, ok, failure_reason, usage_json, cost_cents)`
- `ledger(id, at, department_id, kind[llm|search], model, input_tokens, output_tokens, cached_tokens, cost_cents, task_id)`
- `budgets(month, department_id, cap_cents)`, plus a `settings` table (kill switch, mode)
- `decisions(id, question, context, options_json, recommendation, cost_risk, deadline, status[open|answered|closed], answer, vault_path)`
- `reports(id, kind[dept|ceo|brief], department_id, period, vault_path, drafted_by_local)`
- `sources(id, url, fetched_at, title, text_hash)` and `task_sources(task_id, source_id)` for citation checks

Every row is scoped to a `company_id`, directly or through its department, to leave room for future floors.

## 4. Milestones

Each milestone ends with a demo the owner can run and a green `pytest`. Rough sizes assume ~10 h/week.

### M1 — Skeleton, dispatcher, SQLite, budget gate (≈1 weekend)
1. `pyproject.toml`, package skeleton, `config.example.yaml`, `.env.example`, update `CLAUDE.md` with the commands.
2. `db.py` + `001_init.sql`, with the migration runner applied on startup.
3. `events.py`: enqueue, atomic claim (`UPDATE … WHERE status='pending' RETURNING`), complete, fail with retry-once.
4. `dispatcher.py`: loop with a poll interval, handler registry by event type, max-concurrency semaphore, a separate Ollama lock (1 job at a time), and recovery of claimed-but-unfinished events on startup.
5. `scheduler.py`: emits scheduled events from per-department cron strings, idempotent per period.
6. `budget.py`: price table per model (from config), `estimate()`, `gate()` → allow/park, `record()` from real usage, global and per-department monthly caps, the reserved brief slice, the kill switch, and threshold events (75% / 100%).
7. `providers/fake.py` + `providers/base.py` interface: `complete(messages, system, tools, schema, max_tokens) → (output, usage)`.

**Done when:** tests cover event claim races, crash recovery, scheduler idempotency, and the budget gate (allows under cap, parks over cap, reserve usable only by brief/decisions, kill switch blocks everything). `python -m agentco.dispatcher --once` processes a seeded event using the fake provider.

### M2 — Build-mode agents on Ollama (≈1–2 weekends)
1. `providers/ollama.py` with JSON-schema `format` and tool calls. `providers/anthropic_.py` written now but only exercised by the fake/recorded tests until M6.
2. `tasks/catalog.py`: task types `web_search`, `fetch_summarize`, `extract`, `score_opportunity`, `draft_text`, each with a start tier, a pydantic output schema, checks, and a consensus flag.
3. `ladder.py`: run the task → validate the schema → run the checks → on failure retry one tier up (at most one retry per tier) → after Sonnet fails, mark the task exhausted and emit an event to the lead. In build mode all tiers map to Ollama models from config.
4. `agents/context.py`: builds a fresh context (charter + task list + recent summaries + relevant vault notes) with a token budget.
5. `agents/lead.py` and `agents/ceo.py`: Opus-tier "reasoning only" agents that return structured actions (create tasks, accept/reject worker output with a reason, raise a decision, write a report). They never do worker tasks.
6. Per-wake caps: max tokens and max tool turns. A stuck detector flags repeated identical actions or missing progress notes.

**Done when:** a `@pytest.mark.ollama` test runs mission → lead plans → workers run → lead reviews → done, all on local Ollama. A unit test checks that every escalation path (schema, check, consensus, lead reject) moves up exactly one tier.

### M3 — Research mission end to end (≈1–2 weekends)
0. **Team roster (decided with the owner on 2026-11-30):** named worker roles per department, defined in config by us, not created by the agents. Each role has a charter, allowed task types, a start tier and a sprite. Leads assign tasks to roles. A new role can only come from a CEO decision the owner approves. The owner approves the draft roster before it's built.
1. `tools/search.py` (Brave + stub with fixtures) and `tools/fetch.py` (fetch, extract, store in `sources`, cap text length).
2. Research charter and the first-mission prompt, using the spec's scoring dimensions: startup cost, owner hours/week, time to first dollar, monthly income range, risk, automation potential and evidence strength.
3. Citation check: every URL cited in worker or lead output must exist in the task's fetched sources, or it fails the check. Unknown values must be `[TBD: no evidence]`.
4. Output: a ranked shortlist stored as tasks plus a structured result.

**Done when:** in build mode with stub search, the mission produces a ranked shortlist whose every claim cites a fetched source. A test injects a fabricated URL and confirms it is rejected.

### M4 — Vault, reports, brief, decision queue, push (≈1 weekend)
1. Create the vault at `~/AgentCo-Vault` (configurable) with the spec's folder structure. `vault.py` writes dated notes with frontmatter and never overwrites existing ones.
2. Department report, CEO daily report and morning brief generators. The Batch API is used for non-urgent reports in live mode. If the budget is exhausted, a plain-code fallback brief is produced.
3. Decisions: CEO raises them → DB + note in `03 Decisions/`. An answer (via API, or by editing the note's `answer:` frontmatter) → an `owner_answered` event → the CEO wakes. Unanswered decisions carry over into the next brief.
4. `00 Inbox/` watcher: a new note → an `owner_direction` event.
5. `notify.py`: ntfy push with a link when the brief is written.
6. Opportunity notes in `04 Research/` with sources and scores.

**Done when:** a simulated day (scheduler with frozen clock) produces dept report → CEO report → morning brief → push (mocked), and answering a decision wakes the CEO.

### M5 — Office UI (≈2 weekends)
1. FastAPI endpoints: state snapshot, rooms, tasks, reports, decisions (GET + answer POST), budget, kill switch, mode. An SSE stream publishes DB change events.
2. Phaser office: layout A floor plan with the CEO Office, Boardroom, Research, Development and Finance. Agent sprites at desks, speech bubbles with the current task, status badges (working / waiting-on-owner / escalated / asleep), and a walk-to-lead animation on escalation.
3. Room click panel: tasks (owner agent, tier, status, age), latest report + history, department budget.
4. Global bar: month spend vs $100, kill switch, build/live indicator.
5. Free-license pixel tileset. Record the license in `web/assets/LICENSE.md`.

**Done when:** running the M4 simulated day shows the office update live with no refresh, and every visible status matches the DB.

### M6 — Live mode, tuning, deployment (≈1 weekend + monitoring)
1. Owner creates a personal Anthropic API key, sets a **Console spend limit of $100/month**, and gets a Brave key. Both go in `.env`.
2. Prompt caching on charters and system prompts. Record actual usage, then reconcile the ledger against the Console.
3. **Tuning phase, capped at $15** through a dedicated "tuning" budget line: run the Research mission at a small scale on the real ladder, fix prompt/schema/tool issues, and check cost-per-task against estimates.
4. launchd plists for the dispatcher and API (`KeepAlive`, `RunAtLoad`, logs to `~/Library/Logs/agentco/`), Ollama env set, sleep prevented, plus an `install.sh`.
5. Go-live with the remaining budget. The owner reviews the first two morning briefs.

**Done when:** services survive a reboot, the morning brief arrives by ~7am with a push, and month-to-date spend stays within the caps.

## 5. Owner to-dos (when each milestone reaches them)

- M1: none. Ollama is first needed in M2 (`ollama pull qwen3:8b` + the `launchctl setenv` steps in the README).
- M3: optional free Brave key for realistic build-mode testing. Stub search works otherwise.
- M4: install Obsidian and open `~/AgentCo-Vault`. Install the ntfy app and subscribe to the topic.
- M6: personal Anthropic API key + Console spend limit, and a Brave key.

## 5b. Changes decided during the build

- **2026-11-30: Ollama is for testing only.** A build-mode run showed about 15–20s per worker task and 20–90s per lead/CEO wake on the M1, with the 8B model pinning ~7GB of RAM. Haiku 5.5 costs about $0.0005 per typical summary, so local inference saves pennies in live mode at a real cost in speed and quality. Live mode starts every worker on haiku. Ollama stays for build-mode tests and the over-budget fallback, and it unloads after 10 idle minutes.
- **2026-11-30: team roster approved** (`docs/superpowers/specs/2026-11-30-team-roster.md`): named roles and personalities defined by us, not by the agents.
- **2026-11-30: M3 notes.** Fetch-and-summarize no longer asks the model for the URL and title (an 8B model kept omitting them); code fills them in. Sites that block bots without contact info (e.g. Wikipedia) are skipped unless the owner adds contact details to `research.user_agent`.
- **2026-11-30: CEO follow-up limits** were added after a build-mode run where the CEO kept chaining missions.
- **2026-11-30: M4 notes.** Batched report calls go without the server-side refusal fallback, because the Batch API rejects `fallbacks`. A refused, errored or expired batch is re-run directly, with the fallback. Budget decisions are applied by code, not the CEO: a raise re-runs the parked events, and "wait" lets missions finish. Pushes carry counts and a link only, never research content. Quiet nights get a plain brief with no model call.
- **2026-11-30: M5 notes.** The pixel art is original and drawn in code (`web/sprites.js`) instead of coming from a third-party tileset, so there's no asset license to track (recorded in `web/assets/LICENSE.md`). SSE polls a DB fingerprint every second and sends full snapshots, because the dispatcher and API are separate processes and SQLite can't notify across processes. An optional `UI_TOKEN` protects the LAN page. `scripts/demo.py` plays a scripted day for watching the UI.
- **2026-11-30: M6 tuning pass 1** ($3 ceiling, $2.05 spent: 112 paid calls, 33 searches, 31 page summaries, 6 missions). Opus lead wakes cost about $0.06 each and CEO wakes about $0.03; they were 66% and 13% of spend. Haiku page summaries cost about $0.008 and searches $0.005. Fixes: (1) Concurrent CEO wakes made two follow-ups per mission, so the limits are now re-checked in one write transaction. (2) The lead fetched Etsy and Rover pages through web.archive.org after the sites returned 403, so archive and cache hosts are now refused and the rule is in `rules.md`. Five archive copies were fetched before the fix. (3) `[TBD]` used as a quote failed the quote check and escalated 13 summaries to Sonnet, so these are now recorded as `not_on_page` gaps. (4) The Opus pre-call estimate was about 6× actual (max output 3.8k tokens vs a 12k cap), so `max_tokens_per_wake` is now 8000. (5) Work parked by the ceiling never resumed; `resume_parked` now handles it. (6) The lead skipped Analyst and Fact-checker tasks, so no opportunity notes were written; the Research charter now asks for them.
- **2026-11-30: M6 tuning pass 2** ($8 ceiling, $6.58 cumulative: 275 calls; Opus was 88% of spend at about $0.04–0.06 per wake). Driven by owner answers about Etsy printables. What worked: the archive ban held (403s recorded as `[TBD]`), the follow-up race fix held, the Analyst and Fact-checker were used, and the first opportunity note was written. Problems and fixes: (1) The owner got 13 decisions and 10 to-dos in about two hours. Root causes: the CEO prompt sent mission-limit overflow to the owner, and to-dos stacked "update to #N" entries. Now the charter says the CEO decides research matters itself; the owner is asked only about money, external actions, owner-only facts or a change of direction. `agents.max_owner_decisions_per_day` (3) is enforced in code, the CEO sees its own recent notes to carry deferred work, and the CEO can `retire_todos`. (2) 37% of page fetches failed: mostly 403s (etsy.com 22, Midjourney docs 8, Rover, Adobe help) plus 4 PDFs. PDFs are now read (`pypdf`). 403s are accepted, never worked around. That includes not using a different fetcher (e.g. Anthropic's server-side web_fetch) for a page that refused ours, which was considered and rejected. Leads now see which sites refused recently (`context.refusing_sites`). Etsy's official Open API would be the sanctioned route to listing data, but it needs an owner-created developer account (owner decision). (3) The CEO saw past mission reports cut at 1,500 chars and misstated what was verified; now 3,500 chars, and `context_chars` is 36000. (4) The CEO log now notes actions code skipped.
- **2026-11-30: owner decisions after tuning.** (1) Department leads run on Sonnet 5.5, not Opus ("we could get a lot more out of sonnet for a better price"); the CEO stays on Opus. (2) Daily budget pacing so $100 lasts the month (about $3.30/day; at roughly $0.30 per mission that is ample). (3) Lead questions ride with the mission report (22 mid-mission CEO wakes in pass 2 cost $0.80). (4) An owner "desk" that shows what each decision or to-do is holding up, blocking items first.
- **2026-11-30: cost review of go-live day.** $11.73 total: $6.58 of approved tuning, plus $5.13 in the first 5 live hours (~$1/hour). Causes: 29 micro-missions (follow-up chains refilled as each mission closed), 26 Opus CEO wakes reading one report each ($1.45), and Nov 30 pacing allowing the full month (last day). Owner-approved fixes: mission reports are reviewed at stand-ups (no per-report CEO wake); at most 6 CEO missions a day; follow-ups 1 level deep; the charter asks for substantial missions. Expected ~$1–1.50/day.

## 6. Risks and mitigations

- **8B models can't drive the lead/CEO roles well in build mode.** That's expected, since build mode is a plumbing test. The FakeProvider covers logic, and the tuning phase covers quality.
- **Cost estimates miss** (thinking tokens on Opus, context growth). The gate uses conservative estimates with a margin, the ledger records real usage, and per-wake token caps apply.
- **16GB memory pressure.** Ollama runs one job at a time, other processes stay light, and there's no Node toolchain.
