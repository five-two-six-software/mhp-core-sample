# MHP Core Domain Sample

Prepared by Five Two Six Software for the My Housing Platform bid, December 2026.

This repository is a working model of the core of My Housing Platform as the
build requirements describe it. It shows how we model a domain and how we
test it. It is small on purpose: about 1,200 lines of Python and 85 tests, with
no services to start.

| Area | Requirements it covers | Code |
|---|---|---|
| Rules as data, evaluated deterministically, UNKNOWN instead of guessing | RULE-001, RULE-TEST-001, GEO-PILOT-001 | `rules.py`, `evaluator.py` |
| Readiness as a per-pathway checklist, not a score | PLAN-001, PKG-DIR-010 | `pathways.py` |
| One transaction for state, event, tasks, audit and outbox; idempotent retries; optimistic concurrency | Section 3.1, AUDIT-ATOMIC-001 | `plan_service.py`, `store.py` |
| Outbox worker with retries, backoff, dead letter and idempotent consumers | Section 5 | `outbox.py` |
| Youth-controlled sharing, one policy check, access receipts, deny-by-default fields | SHARE-EVAL-001, ACCESS-RECEIPT-001, REVOKE-001 | `sharing.py` |

The rules in `rules/fyi_voucher.release.json` are illustrative. They are
shaped like FYI voucher rules but are **not** real program rules.

## Run It

Requires Python 3.12 or later.

```
python -m venv .venv
.venv/bin/pip install -e ".[dev]"        # Windows: .venv\Scripts\pip install -e ".[dev]"
.venv/bin/pytest                          # 85 passed
.venv/bin/python -m mhp_core.demo         # a short walkthrough of the loop
```

## How the Domain Is Modeled

```
 Facts ──> Rules evaluator ──> Assessment ──> Pathway state ──> Readiness
   ^        (approved release)   (labels,        + events
   │                              reasons,           │
   └──────── completed tasks add facts <──── Tasks <─┘
```

**Facts are append-only.** A correction is a newer fact from the same source.
When sources disagree (the youth says one age band, staff record another), the
fact is *conflicting*. When a fact has passed its `valid_until` date, it is
*stale*. Either way, a person has to confirm it.

**Rules are data.** A rule is a JSON decision table with a closed set of typed
operators (`eq`, `neq`, `gte`, `lte`, `in`, `is_true`, `is_false`). There is
no eval and no free-form code. Each rule carries its level (federal, state,
county), jurisdiction, effective dates, precedence, explanation, and the
guidance to show when it cannot be decided.

**Three-valued logic.** Every condition is TRUE, FALSE or UNKNOWN. A missing,
stale, conflicting, unverified or wrong-type fact makes the condition UNKNOWN,
never false. If the deciding rules disagree, the label is UNKNOWN. UNKNOWN
creates a "confirm with a person" task rather than a guess.

**Precedence is explicit.** A county rule at precedence 20 overrides a state
rule at precedence 10 when it applies. If the county rule cannot be decided,
the state rule does not quietly win. The label stays UNKNOWN (see the golden
case `scc_unknown_county_rule_is_not_overridden_by_state_rule`).

**Releases are validated before publishing.** A release is immutable. It
cannot be published if two rules that can apply on the same day, in the same
place, at the same precedence, disagree about a label.

**Feedback without rewriting history.** When a fact changes, the rules run
again. Readiness that no longer holds is withdrawn by a new event. Tasks the
rules stop asking for are marked resolved, pointing to the event that resolved
them. The database refuses updates and deletes on facts, events and audit rows.

## How It Is Tested

- **Golden cases** (`tests/golden/fyi_voucher_cases.json`) are the release
  gate. They cover boundaries (90 days in, 91 out), effective dates,
  jurisdictions, overrides, conflicting sources, corrections and stale
  documents. Two meta-tests fail if any rule lacks a golden case where it is
  decided and one where it is unknown.
- **Transaction tests** prove that a plan update writes everything or nothing,
  including when the audit write fails. They also prove that a retry with the
  same idempotency key writes nothing new and an out-of-date version is
  rejected.
- **Authorization tests** try every possible combination of granted field
  groups and check that no returned field falls outside the grant and the role
  ceiling. A view with a field that has no declared group cannot be defined.
- **Mutation check.** Before publishing we broke the code on purpose: treating
  missing facts as false failed 10 tests, and removing the field group check
  failed 17.

## Production Differences

| This sample | In MHP |
|---|---|
| SQLite, for zero setup | PostgreSQL on Amazon RDS, same schema and transaction boundaries |
| Worker claims rows under SQLite's write lock | `SELECT ... FOR UPDATE SKIP LOCKED`, likely through Procrastinate |
| In-memory grant store and receipt log | PostgreSQL tables, written in the same transaction as the access |
| Pydantic models called directly | The same models as FastAPI request and response contracts |
| One pathway | Pilot pathways plus a versioned rule layer that combines them into overall readiness |
