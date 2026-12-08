"""Keep the Mac awake only while the company has something to do.

The dispatcher calls `Awake.update()` every tick. While work is in progress (claimed or due events,
open missions, batches waiting on results) or the next scheduled job is less than
`power.stay_awake_gap_hours` away, it holds a `caffeinate -i -s` assertion. Otherwise it lets go and
macOS may sleep. A daily `pmset repeat wakeorpoweron` (set once by the owner) wakes the Mac for the
morning brief; schedules missed while asleep still run on wake if within `catchup_hours`.
"""
from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import subprocess
from datetime import datetime, timedelta

from croniter import croniter

from . import scheduler
from .config import Config
from .db import iso, utcnow

log = logging.getLogger("agentco.power")
CAFFEINATE = "/usr/bin/caffeinate"


def want_awake(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None) -> tuple[bool, str]:
    now = now or utcnow()
    if not cfg.power.sleep_when_idle:
        return True, "always on (power.sleep_when_idle is off)"
    soon = iso(now + timedelta(minutes=10))
    if conn.execute("SELECT 1 FROM events WHERE status='claimed' OR (status='pending' AND due_at <= ?) LIMIT 1",
                    (soon,)).fetchone():
        return True, "events to process"
    if conn.execute("SELECT 1 FROM tasks WHERE type='mission' AND status IN ('pending','running','escalated') "
                    "LIMIT 1").fetchone():
        return True, "missions in progress"
    if conn.execute("SELECT 1 FROM batches WHERE status IN ('submitting','submitted') LIMIT 1").fetchone():
        return True, "waiting on a batch result"
    gap = timedelta(hours=cfg.power.stay_awake_gap_hours)
    nxt = min((croniter(j.cron, now.astimezone(cfg.tz)).get_next(datetime) for j in scheduler.jobs(cfg)),
              default=None)
    if nxt is not None and nxt - now <= gap:
        return True, f"next scheduled job at {nxt.astimezone(cfg.tz):%H:%M}"
    return False, "idle"


class Awake:
    """Holds (or releases) one caffeinate process tied to the dispatcher's lifetime (-w <pid>)."""

    def __init__(self, popen=subprocess.Popen):
        self._popen = popen
        self.proc = None
        self.reason = ""

    @property
    def holding(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def update(self, want: bool, reason: str) -> None:
        if want and not self.holding:
            if not (os.path.exists(CAFFEINATE) or shutil.which("caffeinate")):
                return  # not macOS: nothing to do
            self.proc = self._popen([CAFFEINATE, "-i", "-s", "-w", str(os.getpid())])
            log.info("staying awake: %s", reason)
        elif not want and self.holding:
            self.release()
            log.info("company idle: the Mac may sleep")
        self.reason = reason

    def release(self) -> None:
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.proc = None
