"""Plan update and rule evaluation: the flow every other flow depends on.

In one database transaction, a plan update:
  1. returns the stored result if this idempotency key was already used,
  2. rejects the update if the plan changed since the caller read it,
  3. appends the new facts,
  4. re-runs the rules for every pathway,
  5. writes the new pathway state, an append-only event, new tasks, and
     resolves tasks the rules no longer ask for,
  6. writes the audit row and an outbox message for follow-on work.

If any step fails, including the audit write, nothing is saved.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Protocol
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from .evaluator import evaluate
from .facts import Fact, FactSnapshot
from .pathways import Pathway, Readiness, readiness
from .rules import RuleRelease
from .store import Database

EVENT_SCHEMA_VERSION = 1

Clock = Callable[[], datetime]
IdFactory = Callable[[], str]


def utc_now() -> datetime:
    return datetime.now(UTC)


class StalePlanVersion(Exception):
    """The plan changed since the caller read it. Reload and try again."""


class IdempotencyKeyReused(Exception):
    """An idempotency key was reused for a different youth."""


class AuditWriter(Protocol):
    def write(self, conn: sqlite3.Connection, *, actor: str, action: str, object_ref: str,
              result: str, release_id: str | None, at: datetime) -> None: ...


class SqlAuditWriter:
    def write(self, conn: sqlite3.Connection, *, actor: str, action: str, object_ref: str,
              result: str, release_id: str | None, at: datetime) -> None:
        conn.execute(
            "INSERT INTO audit_event (actor, action, object_ref, result, release_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (actor, action, object_ref, result, release_id, at.isoformat()),
        )


class PlanUpdate(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    youth_id: str
    actor: str
    expected_version: int = Field(ge=0)
    idempotency_key: str = Field(min_length=8)
    facts: tuple[Fact, ...] = Field(min_length=1)


class PathwayOutcome(BaseModel):
    pathway_id: str
    readiness: Readiness
    changed: bool
    open_tasks: list[str]
    needs_confirmation: list[str]


class PlanUpdateResult(BaseModel):
    youth_id: str
    plan_version: int
    pathways: list[PathwayOutcome]
    replayed: bool = False


class PlanService:
    def __init__(
        self,
        db: Database,
        release: RuleRelease,
        pathways: Sequence[Pathway],
        *,
        audit: AuditWriter | None = None,
        clock: Clock = utc_now,
        new_id: IdFactory = lambda: uuid4().hex,
    ) -> None:
        self._db = db
        self._release = release
        self._pathways = tuple(sorted(pathways, key=lambda p: p.id))
        self._audit = audit or SqlAuditWriter()
        self._clock = clock
        self._new_id = new_id

    def create_plan(self, youth_id: str, jurisdiction: str) -> None:
        with self._db.transaction() as conn:
            conn.execute("INSERT INTO plan (youth_id, jurisdiction, version) VALUES (?, ?, 0)",
                         (youth_id, jurisdiction))
            self._audit.write(conn, actor=youth_id, action="plan.create", object_ref=f"plan:{youth_id}",
                              result="ok", release_id=None, at=self._clock())

    def submit(self, cmd: PlanUpdate) -> PlanUpdateResult:
        now = self._clock()
        with self._db.transaction() as conn:
            prior = conn.execute("SELECT youth_id, response FROM idempotency WHERE key = ?",
                                 (cmd.idempotency_key,)).fetchone()
            if prior is not None:
                if prior["youth_id"] != cmd.youth_id:
                    raise IdempotencyKeyReused(cmd.idempotency_key)
                return PlanUpdateResult.model_validate_json(prior["response"]).model_copy(update={"replayed": True})

            plan = conn.execute("SELECT jurisdiction, version FROM plan WHERE youth_id = ?",
                                (cmd.youth_id,)).fetchone()
            if plan is None:
                raise LookupError(f"no plan for youth {cmd.youth_id}")
            if plan["version"] != cmd.expected_version:
                raise StalePlanVersion(f"expected version {cmd.expected_version}, plan is at {plan['version']}")

            for fact in cmd.facts:
                conn.execute("INSERT INTO fact (youth_id, body) VALUES (?, ?)",
                             (cmd.youth_id, fact.model_dump_json()))

            snapshot = FactSnapshot(self._load_facts(conn, cmd.youth_id), as_of=now)
            outcomes = [self._apply(conn, cmd, p, snapshot, plan["jurisdiction"], now) for p in self._pathways]

            self._audit.write(conn, actor=cmd.actor, action="plan.update", object_ref=f"plan:{cmd.youth_id}",
                              result="ok", release_id=self._release.release_id, at=now)

            new_version = plan["version"] + 1
            conn.execute("UPDATE plan SET version = ? WHERE youth_id = ? AND version = ?",
                         (new_version, cmd.youth_id, plan["version"]))

            result = PlanUpdateResult(youth_id=cmd.youth_id, plan_version=new_version, pathways=outcomes)
            conn.execute("INSERT INTO idempotency (key, youth_id, response) VALUES (?, ?, ?)",
                         (cmd.idempotency_key, cmd.youth_id, result.model_dump_json()))
            return result

    @staticmethod
    def _load_facts(conn: sqlite3.Connection, youth_id: str) -> list[Fact]:
        rows = conn.execute("SELECT body FROM fact WHERE youth_id = ? ORDER BY seq", (youth_id,))
        return [Fact.model_validate_json(r["body"]) for r in rows]

    def _apply(self, conn: sqlite3.Connection, cmd: PlanUpdate, pathway: Pathway,
               snapshot: FactSnapshot, jurisdiction: str, now: datetime) -> PathwayOutcome:
        assessment = evaluate(snapshot, self._release, pathway_id=pathway.id, jurisdiction=jurisdiction)
        new_state = readiness(pathway, assessment)

        row = conn.execute("SELECT readiness FROM pathway_state WHERE youth_id = ? AND pathway_id = ?",
                           (cmd.youth_id, pathway.id)).fetchone()
        old_state = Readiness(row["readiness"]) if row else None

        wanted = {t.code: t for t in assessment.tasks}
        open_now = {r["code"]: r["task_id"] for r in conn.execute(
            "SELECT code, task_id FROM pathway_task WHERE youth_id = ? AND pathway_id = ? AND status = 'open'",
            (cmd.youth_id, pathway.id))}
        to_open = sorted(wanted.keys() - open_now.keys())
        to_resolve = sorted(open_now.keys() - wanted.keys())

        changed = old_state != new_state or bool(to_open or to_resolve)
        if changed:
            event_id = self._new_id()
            conn.execute(
                "INSERT INTO pathway_event (event_id, schema_version, youth_id, pathway_id, old_readiness,"
                " new_readiness, release_id, facts_digest, reason_codes, actor, idempotency_key, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (event_id, EVENT_SCHEMA_VERSION, cmd.youth_id, pathway.id, old_state, new_state,
                 assessment.release_id, assessment.facts_digest, json.dumps(assessment.reason_codes),
                 cmd.actor, cmd.idempotency_key, now.isoformat()),
            )
            for code in to_resolve:  # the rules no longer ask for this; history keeps why
                conn.execute("UPDATE pathway_task SET status = 'resolved', resolved_by_event = ? WHERE task_id = ?",
                             (event_id, open_now[code]))
            for code in to_open:
                t = wanted[code]
                conn.execute(
                    "INSERT INTO pathway_task (task_id, youth_id, pathway_id, code, title, assignee,"
                    " source_rule, source_event_id, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open')",
                    (self._new_id(), cmd.youth_id, pathway.id, t.code, t.title, t.assignee, t.source_rule, event_id),
                )
            conn.execute(
                "INSERT INTO pathway_state (youth_id, pathway_id, readiness, release_id, last_event_id)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT (youth_id, pathway_id) DO UPDATE SET"
                " readiness = excluded.readiness, release_id = excluded.release_id,"
                " last_event_id = excluded.last_event_id",
                (cmd.youth_id, pathway.id, new_state, assessment.release_id, event_id),
            )
            payload = {
                "schema_version": EVENT_SCHEMA_VERSION,
                "event_id": event_id,
                "correlation_id": cmd.idempotency_key,
                "actor": cmd.actor,
                "youth_id": cmd.youth_id,
                "pathway_id": pathway.id,
                "old_readiness": old_state,
                "new_readiness": new_state,
                "release_id": assessment.release_id,
                "new_tasks": to_open,
            }
            conn.execute(
                "INSERT INTO outbox (message_id, topic, payload, status, available_at)"
                " VALUES (?, 'pathway.changed', ?, 'pending', ?)",
                (self._new_id(), json.dumps(payload), now.isoformat()),
            )

        return PathwayOutcome(
            pathway_id=pathway.id,
            readiness=new_state,
            changed=changed,
            open_tasks=sorted(wanted),
            needs_confirmation=[u.rule_id for u in assessment.unknowns],
        )
