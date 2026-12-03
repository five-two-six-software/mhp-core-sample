"""Youth-controlled sharing: one policy check, receipts for every access, deny by default."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import chain, combinations
from typing import Annotated

import pytest

from conftest import FakeClock
from mhp_core.sharing import (
    SUPPORTER_CEILING, Action, FieldGroup, InMemoryGrantStore, InMemoryReceiptLog, PlanView, Purpose,
    ShareGrant, SharedView, SharingPolicy, Subject, field_groups_of, project,
)

YOUTH = Subject(user_id="youth-1", role="youth")
MENTOR = Subject(user_id="mentor-1", role="supporter")
OPERATOR = Subject(user_id="staff-1", role="operator")
NOW = datetime(2027, 3, 1, 12, tzinfo=UTC)

VIEW = PlanView(
    first_name="Maya", ready_pathways=["fyi_voucher"], open_tasks=["UPLOAD-ID-DOCS"],
    blockers=[], documents_on_file=["birth_certificate"], phone="555-0100",
)


@pytest.fixture
def grants() -> InMemoryGrantStore:
    return InMemoryGrantStore()


@pytest.fixture
def receipts() -> InMemoryReceiptLog:
    return InMemoryReceiptLog()


@pytest.fixture
def policy(grants: InMemoryGrantStore, receipts: InMemoryReceiptLog, clock: FakeClock) -> SharingPolicy:
    return SharingPolicy(grants, receipts, clock=clock)


def grant(groups: set[FieldGroup], **kw: object) -> ShareGrant:
    base: dict[str, object] = dict(
        grant_id="g-1", youth_id="youth-1", supporter_id="mentor-1", field_groups=frozenset(groups),
        actions=frozenset({Action.VIEW}), purpose=Purpose.HOUSING_SUPPORT, expires_at=NOW + timedelta(days=30),
    )
    base.update(kw)
    return ShareGrant.model_validate(base)


def check(policy: SharingPolicy, subject: Subject = MENTOR, *, group=FieldGroup.PLAN_SUMMARY,
          action=Action.VIEW, purpose=Purpose.HOUSING_SUPPORT):
    return policy.check(subject, youth_id="youth-1", action=action, field_group=group, purpose=purpose)


def test_youth_sees_their_own_plan(policy: SharingPolicy) -> None:
    assert project(VIEW, policy=policy, subject=YOUTH, youth_id="youth-1",
                   purpose=Purpose.HOUSING_SUPPORT) == VIEW.model_dump()


def test_signing_in_alone_grants_nothing(policy: SharingPolicy) -> None:
    assert project(VIEW, policy=policy, subject=MENTOR, youth_id="youth-1", purpose=Purpose.HOUSING_SUPPORT) == {}
    assert check(policy).reason == "no_grant"


def test_staff_have_no_standing_access(policy: SharingPolicy, grants: InMemoryGrantStore) -> None:
    assert check(policy, OPERATOR).reason == "no_standing_access"


def test_supporter_sees_only_granted_groups(policy: SharingPolicy, grants: InMemoryGrantStore) -> None:
    grants.add(grant({FieldGroup.PLAN_SUMMARY}))
    shown = project(VIEW, policy=policy, subject=MENTOR, youth_id="youth-1", purpose=Purpose.HOUSING_SUPPORT)
    assert shown == {"first_name": "Maya", "ready_pathways": ["fyi_voucher"]}


@pytest.mark.parametrize(("change", "reason"), [
    ({"purpose": Purpose.MENTORING}, "purpose_not_granted"),
    ({"actions": frozenset({Action.DOWNLOAD})}, "action_not_granted"),
    ({"field_groups": frozenset({FieldGroup.PLAN_DETAIL})}, "field_group_not_granted"),
    ({"expires_at": NOW}, "expired"),
    ({"revoked_at": NOW - timedelta(minutes=1)}, "revoked"),
])
def test_each_grant_condition_is_enforced(policy: SharingPolicy, grants: InMemoryGrantStore,
                                          change: dict, reason: str) -> None:
    grants.add(grant({FieldGroup.PLAN_SUMMARY}, **change))
    decision = check(policy)
    assert (decision.allowed, decision.reason) == (False, reason)


def test_revoke_takes_effect_on_the_next_request(policy: SharingPolicy, grants: InMemoryGrantStore,
                                                 clock: FakeClock) -> None:
    grants.add(grant({FieldGroup.PLAN_SUMMARY}))
    assert check(policy).allowed
    grants.revoke("g-1", at=clock())
    assert check(policy).reason == "revoked"


def test_block_overrides_any_grant(policy: SharingPolicy, grants: InMemoryGrantStore) -> None:
    grants.add(grant(set(SUPPORTER_CEILING)))
    grants.block("youth-1", "mentor-1")
    assert check(policy).reason == "blocked_by_youth"


def test_role_ceiling_beats_an_overly_broad_grant(policy: SharingPolicy, grants: InMemoryGrantStore) -> None:
    grants.add(grant(set(FieldGroup)))
    assert check(policy, group=FieldGroup.CONTACT).reason == "above_role_ceiling"


def test_every_access_attempt_leaves_a_receipt(policy: SharingPolicy, grants: InMemoryGrantStore,
                                               receipts: InMemoryReceiptLog) -> None:
    grants.add(grant({FieldGroup.PLAN_SUMMARY}))
    check(policy)
    check(policy, group=FieldGroup.DOCUMENTS)
    check(policy, OPERATOR)
    log = receipts.for_youth("youth-1")
    assert [(r.subject_id, r.allowed, r.reason) for r in log] == [
        ("mentor-1", True, "grant"),
        ("mentor-1", False, "field_group_not_granted"),
        ("staff-1", False, "no_standing_access"),
    ]


def _all_subsets(items: list[FieldGroup]):
    return chain.from_iterable(combinations(items, n) for n in range(len(items) + 1))


@pytest.mark.parametrize("granted", list(_all_subsets(list(FieldGroup))), ids=lambda g: "+".join(g) or "none")
def test_no_field_outside_the_grant_is_ever_returned(granted: tuple[FieldGroup, ...], receipts, clock) -> None:
    """For every possible grant, each returned field belongs to a granted group inside the ceiling."""
    store = InMemoryGrantStore()
    store.add(grant(set(granted)))
    shown = project(VIEW, policy=SharingPolicy(store, receipts, clock=clock), subject=MENTOR,
                    youth_id="youth-1", purpose=Purpose.HOUSING_SUPPORT)
    groups = field_groups_of(PlanView)
    allowed = set(granted) & SUPPORTER_CEILING
    assert {groups[name] for name in shown} <= allowed
    assert set(shown) == {name for name, g in groups.items() if g in allowed}


def test_a_view_field_without_a_field_group_is_rejected_when_defined() -> None:
    with pytest.raises(TypeError, match="must declare exactly one FieldGroup"):
        class LeakyView(SharedView):  # noqa: F841
            first_name: Annotated[str, FieldGroup.PLAN_SUMMARY]
            case_notes: str
