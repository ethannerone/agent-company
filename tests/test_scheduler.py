from datetime import datetime
from zoneinfo import ZoneInfo

from agentco import scheduler

NY = ZoneInfo("America/New_York")


def _types(conn):
    return sorted(r["type"] for r in conn.execute("SELECT type FROM events"))


def test_fires_once_per_slot(conn, cfg):
    t = datetime(2026, 12, 2, 6, 31, tzinfo=NY)  # just after the 06:30 brief
    first = scheduler.tick(conn, cfg, t)
    again = scheduler.tick(conn, cfg, t.replace(minute=45))
    assert again == []
    assert "morning_brief" in _types(conn)
    assert len(first) == len(_types(conn))


def test_no_backfill_beyond_catchup_window(conn, cfg):
    # 13:00: brief (06:30) is 6.5h old -> skipped; yesterday's 19:30 CEO report also skipped.
    scheduler.tick(conn, cfg, datetime(2026, 12, 2, 13, 0, tzinfo=NY))
    assert _types(conn) == []


def test_department_reports_follow_their_cron(conn, cfg):
    # Sunday 18:05: research and shop (daily) and finance (weekly, Sunday) all due; development is dormant.
    scheduler.tick(conn, cfg, datetime(2026, 12, 6, 18, 5, tzinfo=NY))
    depts = sorted(r["d"] for r in conn.execute(
        "SELECT json_extract(payload_json, '$.department') d FROM events WHERE type='dept_report'"))
    assert depts == ["finance", "research", "shop"]
