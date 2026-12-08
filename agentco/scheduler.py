"""Turns cron schedules into events. Idempotent: each fire time enqueues at most once.

Only the most recent fire time is considered, and only if it is within
`catchup_hours`, so a Mac that slept overnight runs this morning's brief once
instead of replaying every missed run.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from croniter import croniter

from . import events
from .config import Config
from .db import utcnow


@dataclass
class Job:
    name: str
    cron: str
    event: str
    payload: dict


def jobs(cfg: Config) -> list[Job]:
    out = [Job(s.name, s.cron, s.event, s.payload) for s in cfg.schedules]
    for d in cfg.departments:
        if d.report_cron:
            out.append(Job(f"dept_report:{d.key}", d.report_cron, "dept_report", {"department": d.key}))
    return out


def last_fire(cron: str, now: datetime, tz) -> datetime:
    """Most recent fire time <= now, evaluated in the company timezone."""
    return croniter(cron, now.astimezone(tz)).get_prev(datetime)


def tick(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None) -> list[int]:
    """Enqueue any due scheduled events. Returns new event ids."""
    now = now or utcnow()
    window = timedelta(hours=cfg.dispatcher.catchup_hours)
    new = []
    for job in jobs(cfg):
        fire = last_fire(job.cron, now, cfg.tz)
        if now - fire > window:
            continue
        payload = {**job.payload, "scheduled_for": fire.isoformat()}
        eid = events.enqueue(conn, job.event, payload, due_at=fire, dedupe_key=f"sched:{job.name}:{fire.isoformat()}")
        if eid:
            new.append(eid)
    return new
