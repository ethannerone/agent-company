"""Stay awake only while there's work or a job is coming up soon."""
from datetime import datetime, timezone

from agentco import power
from agentco.tasks import store

NY_7_45PM = datetime(2026, 12, 1, 0, 45, tzinfo=timezone.utc)   # 19:45 New York
NY_1AM = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)       # 01:00 New York


def test_awake_for_the_evening_gap_then_sleeps_overnight(conn, cfg):
    cfg.schedules = [s for s in cfg.schedules] + [type(cfg.schedules[0])(name="ceo_standup", cron="0 9,14,22 * * *",
                                                                          event="ceo_standup")]
    want, why = power.want_awake(conn, cfg, NY_7_45PM)       # 22:00 stand-up is 2h15m away
    assert want and "22:00" in why
    want, why = power.want_awake(conn, cfg, NY_1AM)          # next job is the 06:30 brief: 5.5h away
    assert not want and why == "idle"


def test_awake_while_work_is_in_progress(conn, cfg):
    store.create(conn, store.dept_id(conn, "research"), "mission", {"mission": "m"})
    assert power.want_awake(conn, cfg, NY_1AM) == (True, "missions in progress")


def test_awake_holds_and_releases_one_caffeinate():
    started = []

    class Proc:
        def __init__(self, args):
            started.append(args)
            self.alive = True

        def poll(self):
            return None if self.alive else 0

        def terminate(self):
            self.alive = False

        def wait(self, timeout=None):
            return 0

    a = power.Awake(popen=Proc)
    a.update(True, "work")
    a.update(True, "more work")
    assert len(started) == 1 and started[0][:4] == [power.CAFFEINATE, "-i", "-s", "-w"]
    a.update(False, "idle")
    assert not a.holding
