"""Youth facts and the snapshot the rules evaluator reads.

A fact is something the system knows about a youth: an answer they gave, a
document status, or something a supporter or staff member recorded. Facts are
append-only. A correction is a newer fact from the same source, never an edit.

The snapshot answers one question per fact key: can the rules rely on this
value right now? If not, it says why (missing, stale, conflicting or
unverified), and the evaluator turns that into UNKNOWN instead of guessing.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from datetime import datetime
from enum import StrEnum
from typing import Literal, NamedTuple

from pydantic import BaseModel, ConfigDict

FactValue = bool | int | str
FactSource = Literal["youth", "supporter", "document", "staff"]


class FactStatus(StrEnum):
    PRESENT = "present"
    MISSING = "missing"
    STALE = "stale"
    CONFLICTING = "conflicting"
    UNVERIFIED = "unverified"


class Fact(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    key: str
    value: FactValue
    source: FactSource
    observed_at: datetime
    verified: bool = False
    valid_until: datetime | None = None


class FactReading(NamedTuple):
    status: FactStatus
    value: FactValue | None = None


def _canonical(value: FactValue) -> tuple[str, FactValue]:
    # Keep True and 1 distinct: Python treats them as equal, the rules must not.
    return (type(value).__name__, value)


class FactSnapshot:
    """An immutable view of a youth's facts as of one moment."""

    def __init__(self, facts: Iterable[Fact], as_of: datetime) -> None:
        self.as_of = as_of
        self._by_key: dict[str, list[Fact]] = {}
        for fact in facts:
            if fact.observed_at <= as_of:  # facts recorded later are not visible yet
                self._by_key.setdefault(fact.key, []).append(fact)

    def read(self, key: str, *, require_verified: bool = False) -> FactReading:
        facts = self._by_key.get(key)
        if not facts:
            return FactReading(FactStatus.MISSING)

        # Within one source, the newest fact supersedes older ones (a correction).
        latest_per_source: dict[str, Fact] = {}
        for fact in sorted(facts, key=lambda f: f.observed_at):
            latest_per_source[fact.source] = fact

        current = [
            f for f in latest_per_source.values()
            if f.valid_until is None or f.valid_until > self.as_of
        ]
        if not current:
            return FactReading(FactStatus.STALE)

        # Across sources, disagreement is a conflict a person has to resolve.
        if len({_canonical(f.value) for f in current}) > 1:
            return FactReading(FactStatus.CONFLICTING)

        newest = max(current, key=lambda f: f.observed_at)
        if require_verified and not any(f.verified for f in current):
            return FactReading(FactStatus.UNVERIFIED, newest.value)
        return FactReading(FactStatus.PRESENT, newest.value)

    def digest(self) -> str:
        """A stable fingerprint of the inputs, stored on every pathway event."""
        rows = sorted(
            f.model_dump_json() for facts in self._by_key.values() for f in facts
        )
        payload = json.dumps({"as_of": self.as_of.isoformat(), "facts": rows})
        return hashlib.sha256(payload.encode()).hexdigest()[:16]
