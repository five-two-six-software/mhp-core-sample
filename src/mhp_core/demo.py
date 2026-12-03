"""A short walkthrough of the core loop. Run with: python -m mhp_core.demo"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from .facts import Fact
from .outbox import OutboxWorker, notify_when_ready
from .pathways import Pathway
from .plan_service import PlanService, PlanUpdate
from .rules import RuleRelease
from .sharing import (
    Action, FieldGroup, InMemoryGrantStore, InMemoryReceiptLog, PlanView, Purpose, ShareGrant,
    SharingPolicy, Subject, project,
)
from .store import Database

RELEASE = Path(__file__).resolve().parents[2] / "rules" / "fyi_voucher.release.json"
FYI = Pathway(id="fyi_voucher", title="Foster Youth to Independence voucher",
              required_labels=frozenset({"age_in_range", "exit_window_open",
                                         "identity_documents_ready", "referral_contact_identified"}))


def main() -> None:
    now = datetime(2027, 3, 1, 12, tzinfo=UTC)
    db = Database()
    svc = PlanService(db, RuleRelease.load(RELEASE), [FYI], clock=lambda: now)
    svc.create_plan("maya", "san_francisco")

    def f(key: str, value: object, **kw: object) -> Fact:
        return Fact.model_validate({"key": key, "value": value, "source": "youth",
                                    "observed_at": now - timedelta(days=1), **kw})

    print("1. Maya answers her plan questions and uploads a birth certificate, but no state ID yet.")
    r = svc.submit(PlanUpdate(youth_id="maya", actor="maya", expected_version=0, idempotency_key="demo-0001", facts=(
        f("age_band", "18-20"), f("days_until_leaving_care", 45), f("has_referral_contact", True),
        f("doc.birth_certificate", "active", source="document", verified=True),
    )))
    p = r.pathways[0]
    print(f"   readiness: {p.readiness}   tasks: {p.open_tasks}   needs a person: {p.needs_confirmation}\n")

    print("2. She adds her state ID. The rules run again and the confirm task resolves.")
    r = svc.submit(PlanUpdate(youth_id="maya", actor="maya", expected_version=1, idempotency_key="demo-0002",
                              facts=(f("doc.state_id", "active", source="document"),)))
    p = r.pathways[0]
    print(f"   readiness: {p.readiness}   tasks: {p.open_tasks}")
    print(f"   events: {db.count('pathway_event')}   audit rows: {db.count('audit_event')}"
          f"   outbox messages: {db.count('outbox')}\n")

    print("3. The worker picks up the outbox and queues a 'you're ready' notification.")
    stats = OutboxWorker(db, "notifications", {"pathway.changed": notify_when_ready}, clock=lambda: now).run_once()
    print(f"   processed: {stats.processed}   notifications: {db.count('notification')}\n")

    print("4. Maya shares her plan summary, not her documents, with her mentor.")
    grants, receipts = InMemoryGrantStore(), InMemoryReceiptLog()
    grants.add(ShareGrant(grant_id="g-1", youth_id="maya", supporter_id="mentor", purpose=Purpose.HOUSING_SUPPORT,
                          field_groups=frozenset({FieldGroup.PLAN_SUMMARY}), actions=frozenset({Action.VIEW}),
                          expires_at=now + timedelta(days=90)))
    view = PlanView(first_name="Maya", ready_pathways=["fyi_voucher"], open_tasks=[], blockers=[],
                    documents_on_file=["birth_certificate", "state_id"], phone="555-0100")
    shown = project(view, policy=SharingPolicy(grants, receipts, clock=lambda: now),
                    subject=Subject(user_id="mentor", role="supporter"), youth_id="maya",
                    purpose=Purpose.HOUSING_SUPPORT)
    print(f"   mentor sees: {shown}")
    print("   Maya's access receipts:")
    for rec in receipts.for_youth("maya"):
        print(f"     {rec.subject_id} {rec.action} {rec.field_group}: {'allowed' if rec.allowed else 'denied'}"
              f" ({rec.reason})")


if __name__ == "__main__":
    main()
