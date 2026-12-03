"""Plan update: one transaction, idempotent retries, concurrency, audit and the feedback loop."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

import pytest

from conftest import FakeClock, fact, ready_facts
from mhp_core.facts import Fact
from mhp_core.pathways import Readiness
from mhp_core.plan_service import IdempotencyKeyReused, PlanService, PlanUpdate, StalePlanVersion
from mhp_core.store import Database

LATER = datetime(2027, 3, 1, 13, tzinfo=UTC)


def update(facts: list[Fact], *, version: int = 0, key: str = "idem-0001", youth: str = "youth-1") -> PlanUpdate:
    return PlanUpdate(youth_id=youth, actor=youth, expected_version=version, idempotency_key=key, facts=tuple(facts))


def tables(db: Database) -> dict[str, int]:
    names = ["fact", "pathway_event", "pathway_task", "pathway_state", "audit_event", "outbox", "idempotency"]
    return {t: db.count(t) for t in names}


def test_one_update_writes_state_event_tasks_audit_and_outbox_together(service: PlanService, db: Database) -> None:
    facts = [f for f in ready_facts() if f.key != "doc.state_id"]
    result = service.submit(update(facts))

    assert result.plan_version == 1
    [outcome] = result.pathways
    assert outcome.readiness is Readiness.UNKNOWN  # state ID missing, so the ID rule cannot be decided
    assert outcome.open_tasks == ["CONFIRM-RULE-FYI-ID"]

    event = db.conn.execute("SELECT * FROM pathway_event").fetchone()
    assert event["old_readiness"] is None and event["new_readiness"] == "unknown"
    assert event["release_id"] == "fyi-demo-2027.01"
    assert "RULE-FYI-ID@v2:unknown(doc.state_id:missing)" in json.loads(event["reason_codes"])

    task = db.conn.execute("SELECT * FROM pathway_task").fetchone()
    assert task["source_event_id"] == event["event_id"] and task["status"] == "open"

    message = json.loads(db.conn.execute("SELECT payload FROM outbox").fetchone()["payload"])
    assert message["event_id"] == event["event_id"]
    assert message["correlation_id"] == "idem-0001"

    assert db.count("audit_event", "action = 'plan.update'") == 1


def test_retry_with_same_idempotency_key_creates_nothing_new(service: PlanService, db: Database) -> None:
    first = service.submit(update(ready_facts()))
    before = tables(db)
    again = service.submit(update(ready_facts()))
    assert again.replayed is True
    assert again.model_copy(update={"replayed": False}) == first
    assert tables(db) == before


def test_idempotency_key_cannot_be_reused_for_another_youth(service: PlanService) -> None:
    service.create_plan("youth-2", "san_francisco")
    service.submit(update(ready_facts()))
    with pytest.raises(IdempotencyKeyReused):
        service.submit(update(ready_facts(), youth="youth-2"))


def test_older_plan_version_cannot_overwrite_newer(service: PlanService, db: Database) -> None:
    service.submit(update(ready_facts(), version=0, key="idem-0001"))
    before = tables(db)
    with pytest.raises(StalePlanVersion):
        service.submit(update([fact("age_band", "16-17")], version=0, key="idem-0002"))
    assert tables(db) == before


class FailingAudit:
    def write(self, conn: sqlite3.Connection, **kwargs: object) -> None:
        if kwargs["action"] == "plan.update":
            raise RuntimeError("audit store unavailable")
        conn.execute("INSERT INTO audit_event (actor, action, object_ref, result, release_id, created_at)"
                     " VALUES (?, ?, ?, ?, ?, ?)",
                     (kwargs["actor"], kwargs["action"], kwargs["object_ref"], kwargs["result"],
                      kwargs["release_id"], kwargs["at"].isoformat()))  # type: ignore[union-attr]


def test_if_the_audit_write_fails_the_action_fails(db: Database, release, clock: FakeClock) -> None:
    from conftest import FYI
    svc = PlanService(db, release, [FYI], audit=FailingAudit(), clock=clock)
    svc.create_plan("youth-1", "san_francisco")
    before = tables(db)
    with pytest.raises(RuntimeError, match="audit store unavailable"):
        svc.submit(update(ready_facts()))
    assert tables(db) == before
    assert db.conn.execute("SELECT version FROM plan").fetchone()["version"] == 0


def test_correction_withdraws_readiness_and_keeps_history(service: PlanService, db: Database,
                                                         clock: FakeClock) -> None:
    """Feedback: a corrected fact re-runs the rules. Readiness is withdrawn by a new event, not an edit."""
    r1 = service.submit(update(ready_facts(), key="idem-0001"))
    assert r1.pathways[0].readiness is Readiness.READY

    clock.advance(hours=1)
    correction = fact("doc.state_id", "expired", source="document", observed_at=LATER)
    r2 = service.submit(update([correction], version=1, key="idem-0002"))
    assert r2.pathways[0].readiness is Readiness.NOT_YET
    assert r2.pathways[0].open_tasks == ["UPLOAD-ID-DOCS"]

    events = db.conn.execute("SELECT old_readiness, new_readiness FROM pathway_event ORDER BY seq").fetchall()
    assert [(e["old_readiness"], e["new_readiness"]) for e in events] == [(None, "ready"), ("ready", "not_yet")]
    assert db.count("fact") == len(ready_facts()) + 1  # the old state ID fact is still there


def test_task_is_resolved_when_the_rules_stop_asking_for_it(service: PlanService, db: Database,
                                                          clock: FakeClock) -> None:
    """The loop: a task asks for a fact; supplying it resolves the task and moves readiness."""
    facts = [f for f in ready_facts() if f.key != "has_referral_contact"]
    facts.append(fact("has_referral_contact", False))
    r1 = service.submit(update(facts, key="idem-0001"))
    assert r1.pathways[0].open_tasks == ["FIND-REFERRAL-CONTACT"]

    clock.advance(hours=1)
    r2 = service.submit(update([fact("has_referral_contact", True, observed_at=LATER)], version=1, key="idem-0002"))
    assert r2.pathways[0].readiness is Readiness.READY
    task = db.conn.execute("SELECT status, resolved_by_event FROM pathway_task").fetchone()
    assert task["status"] == "resolved" and task["resolved_by_event"] is not None


def test_no_change_writes_no_event_and_no_outbox_message(service: PlanService, db: Database,
                                                       clock: FakeClock) -> None:
    service.submit(update(ready_facts(), key="idem-0001"))
    clock.advance(hours=1)
    same = fact("age_band", "18-20", observed_at=LATER)
    result = service.submit(update([same], version=1, key="idem-0002"))
    assert result.pathways[0].changed is False
    assert db.count("pathway_event") == 1 and db.count("outbox") == 1
    assert db.count("audit_event", "action = 'plan.update'") == 2  # every update is still audited


@pytest.mark.parametrize("table", ["pathway_event", "fact", "audit_event"])
def test_history_tables_are_append_only(service: PlanService, db: Database, table: str) -> None:
    service.submit(update(ready_facts()))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.conn.execute(f"DELETE FROM {table}")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.conn.execute(f"UPDATE {table} SET seq = seq + 100")


def test_only_one_open_copy_of_a_task(service: PlanService, db: Database) -> None:
    service.submit(update([f for f in ready_facts() if f.key != "doc.state_id"]))
    row = db.conn.execute("SELECT * FROM pathway_task").fetchone()
    with pytest.raises(sqlite3.IntegrityError):
        db.conn.execute(
            "INSERT INTO pathway_task (task_id, youth_id, pathway_id, code, title, assignee, source_rule,"
            " source_event_id, status) VALUES ('dup', ?, ?, ?, ?, ?, ?, ?, 'open')",
            (row["youth_id"], row["pathway_id"], row["code"], row["title"], row["assignee"],
             row["source_rule"], row["source_event_id"]),
        )
