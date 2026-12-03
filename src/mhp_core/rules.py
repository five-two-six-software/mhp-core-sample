"""Rule definitions and rule releases.

Rules are data, not code: JSON decision tables with a small, typed set of
operators. There is no eval and no way to express arbitrary logic. A release is
an approved, immutable set of rules. Publishing a release runs validation
first, so a release that contradicts itself cannot be published.
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .facts import FactValue

Operator = Literal["eq", "neq", "gte", "lte", "in", "is_true", "is_false"]
Jurisdiction = Literal["*", "san_francisco", "santa_clara"]

_FROZEN = ConfigDict(frozen=True, extra="forbid")


class Condition(BaseModel):
    model_config = _FROZEN

    fact: str
    op: Operator
    value: FactValue | tuple[FactValue, ...] | None = None
    require_verified: bool = False

    @model_validator(mode="after")
    def _value_matches_operator(self) -> Self:
        v = self.value
        if self.op in ("is_true", "is_false"):
            if v is not None:
                raise ValueError(f"'{self.op}' takes no value")
        elif self.op == "in":
            if not isinstance(v, tuple) or not v:
                raise ValueError("'in' needs a non-empty list of values")
        elif self.op in ("gte", "lte"):
            if isinstance(v, bool) or not isinstance(v, int):
                raise ValueError(f"'{self.op}' needs a whole number")
        elif v is None or isinstance(v, tuple):
            raise ValueError(f"'{self.op}' needs a single value")
        return self


class TaskTemplate(BaseModel):
    model_config = _FROZEN

    code: str = Field(pattern=r"^[A-Z0-9-]+$")
    title: str
    assignee: Literal["youth", "supporter"] = "youth"


class RuleDefinition(BaseModel):
    model_config = _FROZEN

    id: str = Field(pattern=r"^RULE-[A-Z0-9-]+$")
    version: int = Field(ge=1)
    level: Literal["federal", "state", "county", "provider"]
    authority: str
    jurisdiction: Jurisdiction
    pathway: str
    precedence: int = Field(ge=0)
    effective_from: date
    effective_to: date | None = None
    when: tuple[Condition, ...] = Field(min_length=1)
    asserts: frozenset[str] = frozenset()
    denies: frozenset[str] = frozenset()
    tasks_when_met: tuple[TaskTemplate, ...] = ()
    tasks_when_not_met: tuple[TaskTemplate, ...] = ()
    explanation: str
    unknown_guidance: str

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.effective_to and self.effective_to <= self.effective_from:
            raise ValueError(f"{self.id}: effective_to must be after effective_from")
        if not (self.asserts or self.denies):
            raise ValueError(f"{self.id}: a rule must assert or deny at least one label")
        if overlap := self.asserts & self.denies:
            raise ValueError(f"{self.id}: asserts and denies the same label {sorted(overlap)}")
        return self

    def in_effect(self, on: date) -> bool:
        return self.effective_from <= on and (self.effective_to is None or on < self.effective_to)

    def overlaps(self, other: RuleDefinition) -> bool:
        """Could both rules apply to the same youth on the same day?"""
        same_place = "*" in (self.jurisdiction, other.jurisdiction) or self.jurisdiction == other.jurisdiction
        ends_a = self.effective_to or date.max
        ends_b = other.effective_to or date.max
        same_time = self.effective_from < ends_b and other.effective_from < ends_a
        return self.pathway == other.pathway and same_place and same_time


class RuleRelease(BaseModel):
    """An approved, immutable set of rules. Every assessment records its release_id."""

    model_config = _FROZEN

    release_id: str
    approved_by: str
    approved_at: datetime
    rules: tuple[RuleDefinition, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _publishable(self) -> Self:
        problems: list[str] = []

        ids = [r.id for r in self.rules]
        for dup in sorted({i for i in ids if ids.count(i) > 1}):
            problems.append(f"{dup} appears more than once")

        # Two rules that can apply at the same time, at the same precedence,
        # must not disagree about a label. Different precedence is an override.
        rules = sorted(self.rules, key=lambda r: r.id)
        for i, a in enumerate(rules):
            for b in rules[i + 1:]:
                if a.precedence != b.precedence or not a.overlaps(b):
                    continue
                for label in sorted((a.asserts & b.denies) | (a.denies & b.asserts)):
                    problems.append(f"{a.id} and {b.id} disagree about '{label}' at precedence {a.precedence}")

        if problems:
            raise ValueError("release cannot be published: " + "; ".join(problems))
        return self

    @classmethod
    def load(cls, path: str | Path) -> RuleRelease:
        return cls.model_validate_json(Path(path).read_text(encoding="utf-8"))
