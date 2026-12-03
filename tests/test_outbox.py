"""Outbox worker: delivery, retries with backoff, dead-lettering and idempotent consumers."""

from __future__ import annotations

import sqlite3

from conftest import FakeClock, ready_facts
from mhp_core.outbox import OutboxMessage, OutboxWorker, notify_when_ready
from mhp_core.plan_service import PlanService, PlanUpdate
from mhp_core.store import Database


def make_ready(service: PlanService) -> None:
    service.submit(PlanUpdate(youth_id="youth-1", actor="youth-1", expected_version=0,
                              idempotency_key="idem-0001", facts=tuple(ready_facts())))


def worker(db: Database, clock: FakeClock, handler=notify_when_ready, **kw) -> OutboxWorker:
    return OutboxWorker(db, "notifications", {"pathway.changed": handler}, clock=clock, **kw)


def test_ready_pathway_queues_one_notification(service: PlanService, db: Database, clock: FakeClock) -> None:
    make_ready(service)
    stats = worker(db, clock).run_once()
    assert stats.processed == 1
    assert db.count("outbox", "status = 'done'") == 1
    row = db.conn.execute("SELECT template FROM notification").fetchone()
    assert row["template"] == "pathway_ready"  # template name only, no plan details


def test_redelivered_message_does_not_duplicate_the_notification(service: PlanService, db: Database,
                                                                 clock: FakeClock) -> None:
    make_ready(service)
    w = worker(db, clock)
    w.run_once()
    # Simulate at-least-once delivery: the same message comes round again.
    db.conn.execute("UPDATE outbox SET status = 'pending'")
    w.run_once()
    assert db.count("notification") == 1
    assert db.count("consumer_receipt") == 1


def test_failed_handler_retries_with_backoff_then_succeeds(service: PlanService, db: Database,
                                                           clock: FakeClock) -> None:
    make_ready(service)
    calls = {"n": 0}

    def flaky(conn: sqlite3.Connection, msg: OutboxMessage) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("messaging vendor timed out")
        notify_when_ready(conn, msg)

    w = worker(db, clock, handler=flaky)
    assert w.run_once().retried == 1
    assert db.count("notification") == 0  # the failed attempt left nothing behind

    assert w.run_once().processed == 0  # backoff: not due yet
    clock.advance(seconds=2)
    assert w.run_once().processed == 1
    assert db.count("notification") == 1


def test_message_is_dead_lettered_after_max_attempts(service: PlanService, db: Database,
                                                     clock: FakeClock) -> None:
    make_ready(service)

    def broken(conn: sqlite3.Connection, msg: OutboxMessage) -> None:
        raise ValueError("bad template")

    w = worker(db, clock, handler=broken, max_attempts=3)
    for _ in range(3):
        w.run_once()
        clock.advance(minutes=10)
    row = db.conn.execute("SELECT status, attempts, last_error FROM outbox").fetchone()
    assert (row["status"], row["attempts"]) == ("dead", 3)
    assert "bad template" in row["last_error"]
    assert w.run_once().processed == 0


def test_unknown_topic_is_retried_not_dropped(service: PlanService, db: Database, clock: FakeClock) -> None:
    make_ready(service)
    w = OutboxWorker(db, "search-index", {}, clock=clock)
    assert w.run_once().retried == 1
    assert db.count("outbox", "status = 'pending'") == 1
