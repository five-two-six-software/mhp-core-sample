"""Storage and transactions.

MHP runs on PostgreSQL. This sample uses SQLite from the standard library so
the tests run anywhere with no services to start. The schema and the
transaction boundaries are the same ones we would use in PostgreSQL; the
differences are noted where they matter (see outbox.py for the queue).

History tables are append-only and the database enforces it with triggers, so
a bug cannot quietly rewrite an event, a fact or an audit row.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE plan (
    youth_id      TEXT PRIMARY KEY,
    jurisdiction  TEXT NOT NULL,
    version       INTEGER NOT NULL            -- optimistic concurrency
);

CREATE TABLE fact (
    seq           INTEGER PRIMARY KEY,
    youth_id      TEXT NOT NULL REFERENCES plan(youth_id),
    body          TEXT NOT NULL               -- Fact as validated JSON
);

CREATE TABLE pathway_state (
    youth_id      TEXT NOT NULL REFERENCES plan(youth_id),
    pathway_id    TEXT NOT NULL,
    readiness     TEXT NOT NULL,
    release_id    TEXT NOT NULL,
    last_event_id TEXT NOT NULL,
    PRIMARY KEY (youth_id, pathway_id)
);

CREATE TABLE pathway_event (
    seq             INTEGER PRIMARY KEY,
    event_id        TEXT NOT NULL UNIQUE,
    schema_version  INTEGER NOT NULL,
    youth_id        TEXT NOT NULL REFERENCES plan(youth_id),
    pathway_id      TEXT NOT NULL,
    old_readiness   TEXT,
    new_readiness   TEXT NOT NULL,
    release_id      TEXT NOT NULL,
    facts_digest    TEXT NOT NULL,
    reason_codes    TEXT NOT NULL,
    actor           TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE TABLE pathway_task (
    task_id           TEXT PRIMARY KEY,
    youth_id          TEXT NOT NULL REFERENCES plan(youth_id),
    pathway_id        TEXT NOT NULL,
    code              TEXT NOT NULL,
    title             TEXT NOT NULL,
    assignee          TEXT NOT NULL,
    source_rule       TEXT NOT NULL,
    source_event_id   TEXT NOT NULL REFERENCES pathway_event(event_id),
    status            TEXT NOT NULL CHECK (status IN ('open', 'resolved')),
    resolved_by_event TEXT REFERENCES pathway_event(event_id)
);
-- At most one open copy of a task, however many times the rules run.
CREATE UNIQUE INDEX one_open_task ON pathway_task (youth_id, pathway_id, code) WHERE status = 'open';

CREATE TABLE audit_event (
    seq         INTEGER PRIMARY KEY,
    actor       TEXT NOT NULL,
    action      TEXT NOT NULL,
    object_ref  TEXT NOT NULL,
    result      TEXT NOT NULL,
    release_id  TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE outbox (
    seq           INTEGER PRIMARY KEY,
    message_id    TEXT NOT NULL UNIQUE,
    topic         TEXT NOT NULL,
    payload       TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('pending', 'done', 'dead')),
    attempts      INTEGER NOT NULL DEFAULT 0,
    available_at  TEXT NOT NULL,
    last_error    TEXT
);

CREATE TABLE consumer_receipt (
    consumer      TEXT NOT NULL,
    message_id    TEXT NOT NULL,
    processed_at  TEXT NOT NULL,
    PRIMARY KEY (consumer, message_id)
);

CREATE TABLE idempotency (
    key       TEXT PRIMARY KEY,
    youth_id  TEXT NOT NULL,
    response  TEXT NOT NULL
);

-- Example side effect owned by an outbox consumer.
CREATE TABLE notification (
    seq         INTEGER PRIMARY KEY,
    message_id  TEXT NOT NULL,
    youth_id    TEXT NOT NULL,
    template    TEXT NOT NULL
);
"""

_APPEND_ONLY = ("fact", "pathway_event", "audit_event")


def _append_only_triggers() -> str:
    return "\n".join(
        f"""
        CREATE TRIGGER {t}_no_update BEFORE UPDATE ON {t}
        BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END;
        CREATE TRIGGER {t}_no_delete BEFORE DELETE ON {t}
        BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END;
        """
        for t in _APPEND_ONLY
    )


class Database:
    def __init__(self, path: str = ":memory:") -> None:
        # Autocommit mode: transactions are opened explicitly by transaction().
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA + _append_only_triggers())

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """One unit of work: everything inside commits together or not at all."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def count(self, table: str, where: str = "1=1", *params: object) -> int:
        """Small helper for tests and the demo."""
        return self.conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params).fetchone()[0]
