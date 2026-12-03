"""The deterministic rules evaluator.

Input: a fact snapshot and an approved rule release.
Output: an Assessment with label states, reason codes, planned tasks and any
UNKNOWN findings, stamped with the release and a fingerprint of the facts.

Conditions use three-valued logic. A condition on a fact that is missing,
stale, conflicting, unverified or the wrong type is UNKNOWN, never false. If
the deciding rules disagree, the label is UNKNOWN. The evaluator never infers
an answer it cannot support (requirement RULE-001).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from .facts import FactSnapshot, FactStatus, FactValue
from .rules import Condition, RuleDefinition, RuleRelease, TaskTemplate


class Tri(StrEnum):
    TRUE = "true"
    FALSE = "false"
    UNKNOWN = "unknown"


class LabelState(StrEnum):
    YES = "yes"
    NO = "no"
    UNKNOWN = "unknown"


class PlannedTask(BaseModel):
    model_config = ConfigDict(frozen=True)

    code: str
    title: str
    assignee: str
    source_rule: str


class UnknownFinding(BaseModel):
    model_config = ConfigDict(frozen=True)

    rule_id: str
    reasons: tuple[str, ...]
    guidance: str


class Assessment(BaseModel):
    model_config = ConfigDict(frozen=True)

    release_id: str
    pathway_id: str
    jurisdiction: str
    as_of: date
    facts_digest: str
    labels: dict[str, LabelState]
    reason_codes: tuple[str, ...]
    tasks: tuple[PlannedTask, ...]
    unknowns: tuple[UnknownFinding, ...]


class _WrongType(Exception):
    pass


def _same_type(actual: FactValue, expected: FactValue) -> None:
    if type(actual) is not type(expected):  # bool is not int here, on purpose
        raise _WrongType


def _test(cond: Condition, v: FactValue) -> bool:
    match cond.op:
        case "is_true" | "is_false":
            if type(v) is not bool:
                raise _WrongType
            return v is (cond.op == "is_true")
        case "eq" | "neq":
            _same_type(v, cond.value)  # type: ignore[arg-type]
            return (v == cond.value) is (cond.op == "eq")
        case "gte" | "lte":
            _same_type(v, cond.value)  # type: ignore[arg-type]
            return v >= cond.value if cond.op == "gte" else v <= cond.value  # type: ignore[operator]
        case "in":
            options = cond.value  # validated as a non-empty tuple
            if not any(type(v) is type(o) for o in options):  # type: ignore[union-attr]
                raise _WrongType
            return any(type(v) is type(o) and v == o for o in options)  # type: ignore[union-attr]
    raise AssertionError(f"operator not handled: {cond.op}")  # pragma: no cover


def evaluate_condition(cond: Condition, snapshot: FactSnapshot) -> tuple[Tri, str | None]:
    reading = snapshot.read(cond.fact, require_verified=cond.require_verified)
    if reading.status is not FactStatus.PRESENT:
        return Tri.UNKNOWN, f"{cond.fact}:{reading.status}"
    try:
        return (Tri.TRUE if _test(cond, reading.value) else Tri.FALSE), None  # type: ignore[arg-type]
    except _WrongType:
        return Tri.UNKNOWN, f"{cond.fact}:wrong_type"


def _all_of(results: list[Tri]) -> Tri:
    if Tri.FALSE in results:
        return Tri.FALSE
    if Tri.UNKNOWN in results:
        return Tri.UNKNOWN
    return Tri.TRUE


def _tasks(templates: tuple[TaskTemplate, ...], rule: RuleDefinition) -> list[PlannedTask]:
    return [PlannedTask(code=t.code, title=t.title, assignee=t.assignee, source_rule=rule.id) for t in templates]


def applicable_rules(release: RuleRelease, *, pathway_id: str, jurisdiction: str, on: date) -> list[RuleDefinition]:
    return sorted(
        (r for r in release.rules
         if r.pathway == pathway_id and r.jurisdiction in ("*", jurisdiction) and r.in_effect(on)),
        key=lambda r: r.id,
    )


def evaluate(
    snapshot: FactSnapshot,
    release: RuleRelease,
    *,
    pathway_id: str,
    jurisdiction: str,
) -> Assessment:
    on = snapshot.as_of.date()
    claims: dict[str, list[tuple[int, LabelState]]] = defaultdict(list)
    reasons: list[str] = []
    tasks: list[PlannedTask] = []
    unknowns: list[UnknownFinding] = []

    for rule in applicable_rules(release, pathway_id=pathway_id, jurisdiction=jurisdiction, on=on):
        results = [evaluate_condition(c, snapshot) for c in rule.when]
        outcome = _all_of([r for r, _ in results])

        if outcome is Tri.TRUE:
            reasons.append(f"{rule.id}@v{rule.version}:met")
            for label in rule.asserts:
                claims[label].append((rule.precedence, LabelState.YES))
            for label in rule.denies:
                claims[label].append((rule.precedence, LabelState.NO))
            tasks += _tasks(rule.tasks_when_met, rule)
        elif outcome is Tri.FALSE:
            reasons.append(f"{rule.id}@v{rule.version}:not_met")
            tasks += _tasks(rule.tasks_when_not_met, rule)
        else:
            why = tuple(sorted(r for _, r in results if r))
            reasons.append(f"{rule.id}@v{rule.version}:unknown({','.join(why)})")
            unknowns.append(UnknownFinding(rule_id=rule.id, reasons=why, guidance=rule.unknown_guidance))
            for label in rule.asserts | rule.denies:
                claims[label].append((rule.precedence, LabelState.UNKNOWN))
            tasks.append(PlannedTask(code=f"CONFIRM-{rule.id}", title=rule.unknown_guidance,
                                     assignee="youth", source_rule=rule.id))

    labels: dict[str, LabelState] = {}
    for label in sorted(claims):
        top = max(p for p, _ in claims[label])
        states = {s for p, s in claims[label] if p == top}
        if len(states) == 1:
            labels[label] = states.pop()
        else:  # the deciding rules disagree, or one of them could not be decided
            labels[label] = LabelState.UNKNOWN
            reasons.append(f"undecided:{label}")

    return Assessment(
        release_id=release.release_id,
        pathway_id=pathway_id,
        jurisdiction=jurisdiction,
        as_of=on,
        facts_digest=snapshot.digest(),
        labels=labels,
        reason_codes=tuple(reasons),
        tasks=tuple(sorted(tasks, key=lambda t: t.code)),
        unknowns=tuple(unknowns),
    )
