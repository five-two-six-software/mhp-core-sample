"""The outbox worker.

The plan service writes outbox rows in the same transaction as the state
change. This worker picks them up and does the follow-on work (notifications,
search indexing) with retries, backoff and a dead-letter state.

Each consumer records a receipt in the same transaction as its own database
work, so a redelivered message never creates a second notification row or
task. An external call (an SMS vendor, say) can still repeat after a crash,
which is why messages carry a stable message_id the vendor can deduplicate on.

In PostgreSQL the claim query adds FOR UPDATE SKIP LOCKED so several workers
can share the queue; Procrastinate packages the same pattern. SQLite has a
single writer, so the sample takes the write lock instead.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .plan_service import Clock, utc_now
from .store import Database


@dataclass(frozen=True)
class OutboxMessage:
    message_id: str
    topic: str
    payload: dict[str, Any]
    attempts: int


Handler = Callable[[sqlite3.Connection, OutboxMessage], None]


@dataclass
class WorkerStats:
    processed: int = 0
    retried: int = 0
    dead: int = 0


class UnknownTopic(Exception):
    pass


class OutboxWorker:
    def __init__(
        self,
        db: Database,
        consumer: str,
        handlers: Mapping[str, Handler],
        *,
        max_attempts: int = 5,
        base_backoff: timedelta = timedelta(seconds=2),
        clock: Clock = utc_now,
    ) -> None:
        self._db = db
        self._consumer = consumer
        self._handlers = dict(handlers)
        self._max_attempts = max_attempts
        self._base_backoff = base_backoff
        self._clock = clock

    def run_once(self, limit: int = 10) -> WorkerStats:
        stats = WorkerStats()
        now = self._clock()
        with self._db.transaction() as conn:
            # PostgreSQL: ... ORDER BY seq LIMIT %s FOR UPDATE SKIP LOCKED
            rows = conn.execute(
                "SELECT message_id, topic, payload, attempts FROM outbox"
                " WHERE status = 'pending' AND available_at <= ? ORDER BY seq LIMIT ?",
                (now.isoformat(), limit),
            ).fetchall()
        for row in rows:
            msg = OutboxMessage(row["message_id"], row["topic"], json.loads(row["payload"]), row["attempts"])
            self._process(msg, now, stats)
        return stats

    def _process(self, msg: OutboxMessage, now: datetime, stats: WorkerStats) -> None:
        try:
            with self._db.transaction() as conn:
                seen = conn.execute(
                    "SELECT 1 FROM consumer_receipt WHERE consumer = ? AND message_id = ?",
                    (self._consumer, msg.message_id),
                ).fetchone()
                if seen is None:
                    handler = self._handlers.get(msg.topic)
                    if handler is None:
                        raise UnknownTopic(msg.topic)
                    handler(conn, msg)
                    conn.execute(
                        "INSERT INTO consumer_receipt (consumer, message_id, processed_at) VALUES (?, ?, ?)",
                        (self._consumer, msg.message_id, now.isoformat()),
                    )
                conn.execute("UPDATE outbox SET status = 'done' WHERE message_id = ?", (msg.message_id,))
            stats.processed += 1
        except Exception as exc:  # noqa: BLE001 - any handler failure is retried, then dead-lettered
            attempts = msg.attempts + 1
            with self._db.transaction() as conn:
                if attempts >= self._max_attempts:
                    conn.execute(
                        "UPDATE outbox SET status = 'dead', attempts = ?, last_error = ? WHERE message_id = ?",
                        (attempts, repr(exc)[:500], msg.message_id),
                    )
                    stats.dead += 1
                else:
                    retry_at = now + self._base_backoff * (2 ** (attempts - 1))
                    conn.execute(
                        "UPDATE outbox SET attempts = ?, available_at = ?, last_error = ? WHERE message_id = ?",
                        (attempts, retry_at.isoformat(), repr(exc)[:500], msg.message_id),
                    )
                    stats.retried += 1


def notify_when_ready(conn: sqlite3.Connection, msg: OutboxMessage) -> None:
    """Example consumer: queue a 'you're ready' notification when a pathway becomes ready.

    The notification row holds only the template name, never plan details
    (minimal sensitive detail, NOTIF-001).
    """
    p = msg.payload
    if p["new_readiness"] == "ready" and p["old_readiness"] != "ready":
        conn.execute(
            "INSERT INTO notification (message_id, youth_id, template) VALUES (?, ?, ?)",
            (msg.message_id, p["youth_id"], "pathway_ready"),
        )
