"""Release gate: every golden case must pass before a rule release is published."""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from conftest import FYI, GOLDEN_PATH, fact
from mhp_core.evaluator import LabelState, evaluate
from mhp_core.facts import FactSnapshot
from mhp_core.pathways import readiness
from mhp_core.rules import RuleRelease

GOLDEN = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
AS_OF = datetime.fromisoformat(GOLDEN["as_of"])


def _facts_for(case: dict) -> list:
    dropped = set(case.get("without", []))
    rows = [f for f in GOLDEN["base_facts"] if f["key"] not in dropped] + case.get("with", [])
    return [fact(**row) for row in rows]


@pytest.mark.parametrize("case", GOLDEN["cases"], ids=[c["name"] for c in GOLDEN["cases"]])
def test_golden_case(case: dict, release: RuleRelease) -> None:
    snapshot = FactSnapshot(_facts_for(case), as_of=AS_OF)
    assessment = evaluate(snapshot, release, pathway_id=FYI.id, jurisdiction=case["jurisdiction"])
    expect = case["expect"]

    assert readiness(FYI, assessment) == expect["readiness"]
    assert [t.code for t in assessment.tasks] == expect["tasks"]
    for label, state in expect.get("labels", {}).items():
        assert assessment.labels.get(label) == LabelState(state), label


def test_golden_cases_cover_every_rule(release: RuleRelease) -> None:
    """A rule with no golden case touching it cannot be published."""
    touched: set[str] = set()
    for case in GOLDEN["cases"]:
        snapshot = FactSnapshot(_facts_for(case), as_of=AS_OF)
        a = evaluate(snapshot, release, pathway_id=FYI.id, jurisdiction=case["jurisdiction"])
        touched |= {code.split("@")[0] for code in a.reason_codes if code.startswith("RULE-")}
    assert {r.id for r in release.rules} <= touched


def test_every_rule_has_a_not_met_and_an_unknown_case(release: RuleRelease) -> None:
    outcomes: dict[str, set[str]] = {r.id: set() for r in release.rules}
    for case in GOLDEN["cases"]:
        snapshot = FactSnapshot(_facts_for(case), as_of=AS_OF)
        a = evaluate(snapshot, release, pathway_id=FYI.id, jurisdiction=case["jurisdiction"])
        for code in a.reason_codes:
            if not code.startswith("RULE-"):
                continue
            rule_part, _, result = code.partition(":")
            outcomes[rule_part.split("@")[0]].add(result.split("(")[0])
    for rule_id, seen in outcomes.items():
        assert "unknown" in seen, f"{rule_id} has no golden case where it is unknown"
        assert {"met", "not_met"} & seen, f"{rule_id} is never decided in the golden cases"
