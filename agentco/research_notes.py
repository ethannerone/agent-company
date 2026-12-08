"""One vault note per scored opportunity in `04 Research/`, written when a mission closes.

Everything here is assembled by code from task outputs: the scores and evidence come from
the `score_opportunity` task, each cited URL is marked by whether the mission really
fetched it, and fact-check verdicts for those URLs are attached.
"""
from __future__ import annotations

import sqlite3

from . import vault
from .config import Config
from .tasks import store
from .tools import sources

TBD = "[TBD: no evidence]"


def write_for_mission(conn: sqlite3.Connection, cfg: Config, mission_id: int) -> list[str]:
    mission = store.get(conn, mission_id)
    kids = store.children(conn, mission_id)
    scored = [k for k in kids if k.type == "score_opportunity" and k.status == "done" and k.output]
    if not scored:
        return []
    fetched = sources.known_sources(conn, mission_id)
    verdicts = [v for k in kids if k.type == "verify_claims" and k.status == "done" and k.output
                for v in k.output.get("verdicts", [])]
    dept = store.dept_key(conn, mission.department_id)
    paths = []
    for k in scored:
        path, _ = vault.write_once(conn, cfg, "opportunity", str(k.id), vault.RESEARCH,
                                   k.output.get("name") or f"Opportunity {k.id}",
                                   *_note(k.output, mission, dept, fetched, verdicts, cfg))
        paths.append(path)
    return paths


def _note(o: dict, mission: store.Task, dept: str, fetched: dict, verdicts: list[dict], cfg: Config) -> tuple[dict, str]:
    from .db import utcnow

    fm = {
        "type": "opportunity",
        "name": o.get("name", ""),
        "status": "candidate",
        "scored": utcnow().astimezone(cfg.tz).strftime("%Y-%m-%d"),
        "department": dept,
        "mission": mission.id,
        "startup_cost_usd": o.get("startup_cost_usd", TBD),
        "owner_hours_per_week": o.get("owner_hours_per_week", TBD),
        "time_to_first_dollar": o.get("time_to_first_dollar", TBD),
        "monthly_income_range_usd": o.get("monthly_income_range_usd", TBD),
        "risk": o.get("risk", ""),
        "automation_potential": o.get("automation_potential", ""),
        "evidence_strength": o.get("evidence_strength", ""),
        "drafted_by_local": bool(o.get("drafted_by_local")),
    }
    cited = []
    ev_lines = []
    for item in o.get("evidence", []):
        urls = sources.urls_in(item)
        if not urls:
            ev_lines.append(f"- {item}")
            continue
        ok = all(u in fetched for u in urls)
        cited += [u for u in urls if u in fetched]
        ev_lines.append(f"- {item}" + ("" if ok else "  **(unverified: the team never fetched this source)**"))
    checks = [v for v in verdicts if sources.norm_url(v.get("url", "")) in set(cited)]
    rows = [("Startup cost (USD)", "startup_cost_usd"), ("Owner hours / week", "owner_hours_per_week"),
            ("Time to first dollar", "time_to_first_dollar"), ("Monthly income (USD)", "monthly_income_range_usd"),
            ("Risk", "risk"), ("Automation potential", "automation_potential"), ("Evidence strength", "evidence_strength")]
    table = "| Measure | Value |\n|---|---|\n" + "\n".join(f"| {label} | {fm[key] or TBD} |" for label, key in rows)
    parts = [f"# {fm['name'] or 'Opportunity'}"]
    if fm["drafted_by_local"]:
        parts.append("> Drafted by the local model (budget cap). Treat as a rough draft.")
    parts += [f"From mission #{mission.id}: {mission.input.get('mission', '')}", "## Scores", table,
              "## Evidence (found)", "\n".join(ev_lines) or f"- {TBD}",
              "## Agent opinion (not evidence)", o.get("opinion", "") or "(none)"]
    if checks:
        parts += ["## Fact-check", "\n".join(
            f"- **{v.get('verdict', '?')}**: {v.get('claim', '')} ({v.get('url', '')})"
            + (f"\n  > {v['quote']}" if v.get("quote") else "") for v in checks)]
    if cited:
        seen = dict.fromkeys(cited)
        parts += ["## Sources", "\n".join(f"- [{fetched[u]['title'] or u}]({u})" for u in seen)]
    return fm, "\n\n".join(parts)
