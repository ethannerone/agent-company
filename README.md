# Agent Company

A self-running company of AI agents (a CEO, department leads and workers) that researches ways for its owner to make money, shown as a pixel-art office. Personal project with no relation to any employer.

The agents only research and recommend. They take no external actions. Paid API spend is capped at $100/month by a gate that runs before every call.

## What's interesting here

- **Event-driven multi-agent system.** A plain-Python dispatcher (no LLM) owns a SQLite event queue and wakes a CEO agent (Opus), department leads (Sonnet) and bounded workers. Agents return structured JSON that code validates and applies; they never touch the DB.
- **Hard budget gate.** Every model and search call reserves its estimated cost in one `BEGIN IMMEDIATE` transaction before it runs, then settles the actual cost. Monthly cap, per-department lines, daily pacing, a kill switch, and a local-model fallback when paid tiers are over budget.
- **Model ladder.** Worker tasks start on the cheapest tier that can do them and escalate (local → Haiku → Sonnet) only on objective failure: schema errors, code checks, consensus disagreement, or lead rejection.
- **No fabricated research.** A citation counts only if the system really fetched that page and the quoted text appears in it; otherwise the claim is marked `[TBD: no evidence]`.
- **Live pixel-art office UI** (Phaser, SSE) that shows every agent's real task state, plus an Obsidian vault for reports, decisions and the owner's inbox.
- **Prompt caching, the Batch API for nightly reports**, and 190+ offline tests (`pytest`, no network, no models).

It ran 24/7 on a 16GB M1 Mac under launchd, researching small online-business ideas and producing print-on-demand designs for human review.

**Try it without any API keys:** `python scripts/demo.py --port 8001` plays a scripted day in a throwaway DB and vault. Open `http://localhost:8001/` to watch the office.

## Where things are

| Path | What |
|---|---|
| `docs/superpowers/specs/2026-11-30-agent-company-design.md` | The design. Read this first. |
| `docs/superpowers/plans/2026-11-30-implementation-plan.md` | Milestones M1–M6 and the decisions made along the way. |
| `CLAUDE.md` | Conventions for working on the code. |
| `~/AgentCo-Vault` | The Obsidian vault: briefs, reports, decisions, research notes, and your inbox. |

## Setup (once)

```bash
python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]'
cp config.example.yaml config.yaml      # mode: build (local only) or live (real models)
cp .env.example .env                    # ANTHROPIC_API_KEY, BRAVE_API_KEY, NTFY_TOPIC, UI_TOKEN
ollama pull qwen3:8b                    # local model: build-mode tests and the over-budget fallback
```

## Running it

```bash
deploy/install.sh        # dispatcher + office UI as launchd agents (start at login, restart on crash)
deploy/uninstall.sh      # stop and remove them (data stays)
```

Logs are in `~/Library/Logs/agentco/`. The office is at `http://<this-mac>.local:8000/`. If you set `UI_TOKEN`, open `/?token=<UI_TOKEN>` once per device.

Keep the Mac plugged in with the lid open. The dispatcher keeps it awake only while the company has work, including a 10pm night shift, and lets it sleep after that. To wake it for the morning brief, run this once: `sudo pmset repeat wakeorpoweron MTWRFSU 06:20:00`.

## Day to day

- **Give direction:** drop a note in the vault's `00 Inbox/`, or run `.venv/bin/python -m agentco.cli direct "…"`.
- **Morning brief:** arrives by about 7am as a push, in the CEO Office, and in `01 Briefs/`.
- **Decisions:** answer them in the CEO Office, by filling in `answer:` in the note in `03 Decisions/`, or with `cli answer <id> "…"`.
- **Spend:** shown in the office's top bar. `cli usage` gives detail. `cli kill on` stops all paid calls.

```bash
.venv/bin/python -m agentco.cli missions | log | decisions | todos | budget | usage | events
.venv/bin/python scripts/demo.py        # a scripted day in a throwaway DB/vault (no models): watch the office
.venv/bin/pytest                        # tests (no network, no models)
```
