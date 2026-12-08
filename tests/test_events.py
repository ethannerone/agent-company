import threading
from datetime import timedelta

from agentco import events
from agentco.db import connect, utcnow


def test_claim_respects_due_time_and_order(conn):
    now = utcnow()
    later = events.enqueue(conn, "b", due_at=now + timedelta(hours=1))
    first = events.enqueue(conn, "a", due_at=now - timedelta(minutes=1))
    claimed = events.claim(conn, 10, now)
    assert [e.id for e in claimed] == [first]
    assert events.claim(conn, 10, now) == []
    assert [e.id for e in events.claim(conn, 10, now + timedelta(hours=2))] == [later]


def test_dedupe_key(conn):
    assert events.enqueue(conn, "x", dedupe_key="k") is not None
    assert events.enqueue(conn, "x", dedupe_key="k") is None


def test_concurrent_claims_never_double_claim(cfg, conn):
    for i in range(200):
        events.enqueue(conn, "x", {"i": i})
    got: list[int] = []
    lock = threading.Lock()

    def worker():
        c = connect(cfg.db_path)
        while batch := events.claim(c, 3):
            with lock:
                got.extend(e.id for e in batch)
        c.close()

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(got) == 200 and len(set(got)) == 200


def test_fail_retries_once_then_fails(conn):
    eid = events.enqueue(conn, "x")
    events.claim(conn, 1)
    assert events.fail(conn, eid, "boom") == "pending"
    events.claim(conn, 1)
    assert events.fail(conn, eid, "boom again") == "failed"
    assert events.claim(conn, 1) == []


def test_recover_after_crash(conn):
    a = events.enqueue(conn, "a")
    b = events.enqueue(conn, "b")
    events.claim(conn, 2)               # both claimed (attempt 1), then "crash"
    assert events.recover(conn) == 2
    claimed = events.claim(conn, 2)     # retried (attempt 2), crash again
    assert {e.id for e in claimed} == {a, b}
    events.recover(conn)
    statuses = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM events")}
    assert statuses == {a: "failed", b: "failed"}
