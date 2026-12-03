from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from mhp_core.facts import Fact
from mhp_core.pathways import Pathway
from mhp_core.plan_service import PlanService
from mhp_core.rules import RuleRelease
from mhp_core.store import Database

ROOT = Path(__file__).resolve().parents[1]
RELEASE_PATH = ROOT / "rules" / "fyi_voucher.release.json"
GOLDEN_PATH = ROOT / "tests" / "golden" / "fyi_voucher_cases.json"

FYI = Pathway(
    id="fyi_voucher",
    title="Foster Youth to Independence voucher",
    required_labels=frozenset({"age_in_range", "exit_window_open", "identity_documents_ready",
                               "referral_contact_identified"}),
)

START = datetime(2027, 3, 1, 12, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self, now: datetime = START) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


class SequentialIds:
    def __init__(self) -> None:
        self.n = 0

    def __call__(self) -> str:
        self.n += 1
        return f"id-{self.n:04d}"


def fact(key: str, value: Any, **kw: Any) -> Fact:
    kw.setdefault("source", "youth")
    kw.setdefault("observed_at", datetime(2027, 2, 1, tzinfo=UTC))
    return Fact(key=key, value=value, **kw)


def ready_facts() -> list[Fact]:
    golden = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    return [fact(**f) for f in golden["base_facts"]]


@pytest.fixture(scope="session")
def release() -> RuleRelease:
    return RuleRelease.load(RELEASE_PATH)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def db() -> Database:
    return Database()


@pytest.fixture
def service(db: Database, release: RuleRelease, clock: FakeClock) -> PlanService:
    svc = PlanService(db, release, [FYI], clock=clock, new_id=SequentialIds())
    svc.create_plan("youth-1", "san_francisco")
    return svc
