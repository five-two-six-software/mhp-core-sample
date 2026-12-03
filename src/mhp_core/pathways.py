"""Pathways and readiness.

Readiness is a per-pathway checklist state, never a numeric score
(PKG-DIR-010) and never an eligibility decision. A pathway is ready when every
label it requires is YES.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from .evaluator import Assessment, LabelState


class Readiness(StrEnum):
    READY = "ready"
    NOT_YET = "not_yet"
    UNKNOWN = "unknown"  # a person needs to confirm something first


class Pathway(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    title: str
    required_labels: frozenset[str] = Field(min_length=1)


def readiness(pathway: Pathway, assessment: Assessment) -> Readiness:
    if assessment.pathway_id != pathway.id:
        raise ValueError(f"assessment is for {assessment.pathway_id}, not {pathway.id}")
    states = [assessment.labels.get(label) for label in sorted(pathway.required_labels)]
    if all(s is LabelState.YES for s in states):
        return Readiness.READY
    if any(s is None or s is LabelState.NO for s in states):
        return Readiness.NOT_YET
    return Readiness.UNKNOWN
