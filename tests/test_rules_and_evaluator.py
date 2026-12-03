"""Rule schema validation, release validation and evaluator behavior."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError

from conftest import FYI, fact, ready_facts
from mhp_core.evaluator import LabelState, Tri, evaluate, evaluate_condition
from mhp_core.facts import FactSnapshot, FactStatus
from mhp_core.rules import Condition, RuleDefinition, RuleRelease

AS_OF = datetime(2027, 3, 1, 12, tzinfo=UTC)


def rule(**overrides: object) -> RuleDefinition:
    base: dict[str, object] = {
        "id": "RULE-TEST", "version": 1, "level": "state", "authority": "test",
        "jurisdiction": "*", "pathway": "fyi_voucher", "precedence": 10,
        "effective_from": date(2026, 1, 1),
        "when": [{"fact": "has_referral_contact", "op": "is_true"}],
        "asserts": ["referral_contact_identified"],
        "explanation": "test", "unknown_guidance": "check with a person",
    }
    base.update(overrides)
    return RuleDefinition.model_validate(base)


def release_of(*rules: RuleDefinition) -> RuleRelease:
    return RuleRelease(release_id="test", approved_by="reviewer", approved_at=AS_OF, rules=rules)


# --- Rule schema: rules are data with a closed set of operators ---------------

def test_unknown_operator_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Condition.model_validate({"fact": "age_band", "op": "matches_regex", "value": ".*"})


def test_rule_cannot_carry_extra_fields_such_as_code() -> None:
    with pytest.raises(ValidationError):
        rule(python="__import__('os').system('rm -rf /')")


@pytest.mark.parametrize("cond", [
    {"fact": "x", "op": "in", "value": "18-20"},     # 'in' needs a list
    {"fact": "x", "op": "lte", "value": "90"},       # numeric operator needs a number
    {"fact": "x", "op": "lte", "value": True},       # bool is not a number here
    {"fact": "x", "op": "is_true", "value": True},   # is_true takes no value
    {"fact": "x", "op": "eq"},                       # eq needs a value
])
def test_operator_value_mismatch_is_rejected(cond: dict) -> None:
    with pytest.raises(ValidationError):
        Condition.model_validate(cond)


def test_effective_dates_must_be_in_order() -> None:
    with pytest.raises(ValidationError, match="effective_to must be after"):
        rule(effective_from=date(2027, 1, 1), effective_to=date(2026, 1, 1))


def test_release_is_immutable(release: RuleRelease) -> None:
    with pytest.raises(ValidationError):
        release.release_id = "edited"  # type: ignore[misc]


# --- Release validation: contradictory releases cannot be published ----------

def test_release_rejects_same_precedence_contradiction() -> None:
    a = rule(id="RULE-A")
    b = rule(id="RULE-B", asserts=[], denies=["referral_contact_identified"])
    with pytest.raises(ValidationError, match="RULE-A and RULE-B disagree"):
        release_of(a, b)


def test_release_allows_override_at_higher_precedence() -> None:
    a = rule(id="RULE-A")
    b = rule(id="RULE-B", asserts=[], denies=["referral_contact_identified"],
             jurisdiction="santa_clara", precedence=20)
    assert len(release_of(a, b).rules) == 2


def test_release_allows_same_precedence_when_dates_do_not_overlap() -> None:
    a = rule(id="RULE-A", effective_to=date(2027, 1, 1))
    b = rule(id="RULE-B", asserts=[], denies=["referral_contact_identified"], effective_from=date(2027, 1, 1))
    assert len(release_of(a, b).rules) == 2


def test_release_rejects_duplicate_rule_ids() -> None:
    with pytest.raises(ValidationError, match="appears more than once"):
        release_of(rule(), rule())


# --- Evaluator ----------------------------------------------------------------

def test_missing_fact_is_unknown_never_false() -> None:
    cond = Condition(fact="has_referral_contact", op="is_true")
    result, why = evaluate_condition(cond, FactSnapshot([], as_of=AS_OF))
    assert result is Tri.UNKNOWN
    assert why == f"has_referral_contact:{FactStatus.MISSING}"


def test_bool_fact_does_not_satisfy_integer_condition() -> None:
    cond = Condition(fact="days_until_leaving_care", op="lte", value=90)
    snap = FactSnapshot([fact("days_until_leaving_care", True)], as_of=AS_OF)
    assert evaluate_condition(cond, snap)[0] is Tri.UNKNOWN


def test_rule_not_yet_in_effect_is_ignored() -> None:
    future = rule(effective_from=date(2027, 6, 1))
    a = evaluate(FactSnapshot(ready_facts(), as_of=AS_OF), release_of(future),
                 pathway_id=FYI.id, jurisdiction="san_francisco")
    assert a.labels == {}
    assert a.reason_codes == ()


def test_expired_rule_is_ignored() -> None:
    old = rule(effective_to=date(2027, 3, 1))  # ends the day we evaluate
    a = evaluate(FactSnapshot(ready_facts(), as_of=AS_OF), release_of(old),
                 pathway_id=FYI.id, jurisdiction="san_francisco")
    assert a.labels == {}


def test_false_condition_wins_over_unknown_condition() -> None:
    """Kleene AND: if any condition is false the rule is not met, even if another is unknown."""
    r = rule(when=[{"fact": "has_referral_contact", "op": "is_true"},
                   {"fact": "missing_fact", "op": "is_true"}])
    snap = FactSnapshot([fact("has_referral_contact", False)], as_of=AS_OF)
    a = evaluate(snap, release_of(r), pathway_id=FYI.id, jurisdiction="san_francisco")
    assert a.reason_codes == ("RULE-TEST@v1:not_met",)
    assert a.unknowns == ()


def test_assessment_records_release_and_facts_fingerprint(release: RuleRelease) -> None:
    snap = FactSnapshot(ready_facts(), as_of=AS_OF)
    a = evaluate(snap, release, pathway_id=FYI.id, jurisdiction="san_francisco")
    assert a.release_id == "fyi-demo-2027.01"
    assert a.facts_digest == snap.digest()
    assert all(code.startswith("RULE-") for code in a.reason_codes)


def test_evaluation_is_deterministic(release: RuleRelease) -> None:
    facts = ready_facts()
    first = evaluate(FactSnapshot(facts, as_of=AS_OF), release, pathway_id=FYI.id, jurisdiction="santa_clara")
    again = evaluate(FactSnapshot(list(reversed(facts)), as_of=AS_OF), release,
                     pathway_id=FYI.id, jurisdiction="santa_clara")
    assert first == again


def test_facts_recorded_after_as_of_are_not_visible() -> None:
    later = fact("has_referral_contact", True, observed_at=datetime(2027, 4, 1, tzinfo=UTC))
    a = evaluate(FactSnapshot([later], as_of=AS_OF), release_of(rule()),
                 pathway_id=FYI.id, jurisdiction="san_francisco")
    assert a.labels["referral_contact_identified"] is LabelState.UNKNOWN
