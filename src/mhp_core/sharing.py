"""Youth-controlled sharing.

Signing in proves who someone is. It never decides what they can see. One
policy check runs on every protected read, and every decision, allowed or
denied, leaves an access receipt the youth can see (SHARE-EVAL-001,
ACCESS-RECEIPT-001).

Responses are built from typed views where every field declares its field
group. A field without a group fails at import time, so nothing can be
returned by accident (deny by default).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict

from .plan_service import Clock, utc_now


class FieldGroup(StrEnum):
    PLAN_SUMMARY = "plan_summary"
    PLAN_DETAIL = "plan_detail"
    DOCUMENTS = "documents"
    CONTACT = "contact"


class Action(StrEnum):
    VIEW = "view"
    DOWNLOAD = "download"
    UPLOAD = "upload"


class Purpose(StrEnum):
    HOUSING_SUPPORT = "housing_support"
    MENTORING = "mentoring"


# The most a supporter can ever be granted, whatever the youth chooses.
SUPPORTER_CEILING = frozenset({FieldGroup.PLAN_SUMMARY, FieldGroup.PLAN_DETAIL, FieldGroup.DOCUMENTS})

_FROZEN = ConfigDict(frozen=True, extra="forbid")


class Subject(BaseModel):
    model_config = _FROZEN

    user_id: str
    role: Literal["youth", "supporter", "operator"]


class ShareGrant(BaseModel):
    model_config = _FROZEN

    grant_id: str
    youth_id: str
    supporter_id: str
    field_groups: frozenset[FieldGroup]
    actions: frozenset[Action]
    purpose: Purpose
    expires_at: datetime
    revoked_at: datetime | None = None


class Decision(BaseModel):
    model_config = _FROZEN

    allowed: bool
    reason: str
    grant_id: str | None = None


class AccessReceipt(BaseModel):
    model_config = _FROZEN

    youth_id: str
    subject_id: str
    role: str
    action: Action
    field_group: FieldGroup
    purpose: Purpose
    allowed: bool
    reason: str
    at: datetime


class GrantStore(Protocol):
    def grants_for(self, youth_id: str, supporter_id: str) -> Sequence[ShareGrant]: ...
    def is_blocked(self, youth_id: str, supporter_id: str) -> bool: ...


class ReceiptLog(Protocol):
    def record(self, receipt: AccessReceipt) -> None: ...


class InMemoryGrantStore:
    def __init__(self) -> None:
        self._grants: dict[str, ShareGrant] = {}
        self._blocks: set[tuple[str, str]] = set()

    def add(self, grant: ShareGrant) -> None:
        self._grants[grant.grant_id] = grant

    def revoke(self, grant_id: str, at: datetime) -> None:
        self._grants[grant_id] = self._grants[grant_id].model_copy(update={"revoked_at": at})

    def block(self, youth_id: str, supporter_id: str) -> None:
        self._blocks.add((youth_id, supporter_id))

    def grants_for(self, youth_id: str, supporter_id: str) -> list[ShareGrant]:
        return [g for g in self._grants.values() if g.youth_id == youth_id and g.supporter_id == supporter_id]

    def is_blocked(self, youth_id: str, supporter_id: str) -> bool:
        return (youth_id, supporter_id) in self._blocks


class InMemoryReceiptLog:
    def __init__(self) -> None:
        self.receipts: list[AccessReceipt] = []

    def record(self, receipt: AccessReceipt) -> None:
        self.receipts.append(receipt)

    def for_youth(self, youth_id: str) -> list[AccessReceipt]:
        return [r for r in self.receipts if r.youth_id == youth_id]


class SharingPolicy:
    def __init__(self, grants: GrantStore, receipts: ReceiptLog, *, clock: Clock = utc_now) -> None:
        self._grants = grants
        self._receipts = receipts
        self._clock = clock

    def check(self, subject: Subject, *, youth_id: str, action: Action,
              field_group: FieldGroup, purpose: Purpose) -> Decision:
        now = self._clock()
        decision = self._decide(subject, youth_id, action, field_group, purpose, now)
        self._receipts.record(AccessReceipt(
            youth_id=youth_id, subject_id=subject.user_id, role=subject.role, action=action,
            field_group=field_group, purpose=purpose, allowed=decision.allowed, reason=decision.reason, at=now,
        ))
        return decision

    def _decide(self, subject: Subject, youth_id: str, action: Action,
                group: FieldGroup, purpose: Purpose, now: datetime) -> Decision:
        if subject.role == "youth":
            ok = subject.user_id == youth_id
            return Decision(allowed=ok, reason="owner" if ok else "not_owner")
        if subject.role == "operator":
            return Decision(allowed=False, reason="no_standing_access")
        if group not in SUPPORTER_CEILING:
            return Decision(allowed=False, reason="above_role_ceiling")
        if self._grants.is_blocked(youth_id, subject.user_id):
            return Decision(allowed=False, reason="blocked_by_youth")

        grants = sorted(self._grants.grants_for(youth_id, subject.user_id), key=lambda g: g.grant_id)
        if not grants:
            return Decision(allowed=False, reason="no_grant")

        misses: set[str] = set()
        for g in grants:
            if g.revoked_at is not None and g.revoked_at <= now:
                misses.add("revoked")
            elif g.expires_at <= now:
                misses.add("expired")
            elif g.purpose != purpose:
                misses.add("purpose_not_granted")
            elif action not in g.actions:
                misses.add("action_not_granted")
            elif group not in g.field_groups:
                misses.add("field_group_not_granted")
            else:
                return Decision(allowed=True, reason="grant", grant_id=g.grant_id)
        return Decision(allowed=False, reason=",".join(sorted(misses)))


def field_groups_of(view: type[BaseModel]) -> dict[str, FieldGroup]:
    groups: dict[str, FieldGroup] = {}
    for name, info in view.model_fields.items():
        declared = [m for m in info.metadata if isinstance(m, FieldGroup)]
        if len(declared) != 1:
            raise TypeError(f"{view.__name__}.{name} must declare exactly one FieldGroup")
        groups[name] = declared[0]
    return groups


class SharedView(BaseModel):
    """Base class for anything returned to a supporter. Checks field groups at class creation."""

    model_config = _FROZEN

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: object) -> None:
        super().__pydantic_init_subclass__(**kwargs)
        field_groups_of(cls)


class PlanView(SharedView):
    first_name: Annotated[str, FieldGroup.PLAN_SUMMARY]
    ready_pathways: Annotated[list[str], FieldGroup.PLAN_SUMMARY]
    open_tasks: Annotated[list[str], FieldGroup.PLAN_DETAIL]
    blockers: Annotated[list[str], FieldGroup.PLAN_DETAIL]
    documents_on_file: Annotated[list[str], FieldGroup.DOCUMENTS]
    phone: Annotated[str | None, FieldGroup.CONTACT]


def project(view: SharedView, *, policy: SharingPolicy, subject: Subject,
            youth_id: str, purpose: Purpose) -> dict[str, object]:
    """Return only the fields the subject may see. Everything else is left out."""
    groups = field_groups_of(type(view))
    allowed = {
        g for g in sorted(set(groups.values()))
        if policy.check(subject, youth_id=youth_id, action=Action.VIEW, field_group=g, purpose=purpose).allowed
    }
    return {name: getattr(view, name) for name, g in groups.items() if g in allowed}
