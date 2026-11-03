"""Offline AuditAI workflow reference. SQLite is not a Postgres/Celery adapter."""

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import sqlite3
import time
from typing import Callable
import uuid


class FlowError(Exception):
    pass


class IdempotencyConflict(FlowError):
    pass


@dataclass(frozen=True)
class Actor:
    tenant: str
    actor_id: str
    role: str


@dataclass(frozen=True)
class WorkLease:
    task_id: str
    token: str
    attempt: int


@dataclass(frozen=True)
class PublishLease:
    task_id: str
    token: str
    request_key: str
    artifact_hash: str


def canonical(value) -> str:
    try:
        encoded = json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (ValueError, TypeError) as exc:
        raise FlowError("Expected finite JSON data") from exc
    if len(encoded.encode()) > 65536:
        raise FlowError("Payload exceeds course limit")
    return encoded


def fingerprint(value) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def label(value, name):
    if not isinstance(value, str) or not value.strip() or len(value) > 512:
        raise FlowError(f"Invalid {name}")


def integer(value, name, minimum=0, maximum=2**53 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise FlowError(f"Invalid {name}")


class TaskFlow:
    def __init__(
        self,
        path,
        *,
        clock: Callable[[], int] = lambda: int(time.time()),
        test_hook=None,
    ):
        self.clock, self.test_hook = clock, test_hook
        self.db = sqlite3.connect(str(path), isolation_level=None, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
          PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA foreign_keys=ON;
          CREATE TABLE IF NOT EXISTS tf_tasks(
            id TEXT PRIMARY KEY, tenant TEXT NOT NULL, case_id TEXT NOT NULL, operation TEXT NOT NULL,
            request_key TEXT NOT NULL, input_hash TEXT NOT NULL, input_json TEXT NOT NULL,
            state TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL,
            work_deadline INTEGER NOT NULL, next_run INTEGER NOT NULL,
            worker_id TEXT, lease_token TEXT, lease_until INTEGER,
            output_hash TEXT, reviewed_hash TEXT, reviewer_id TEXT,
            pub_token TEXT, pub_key TEXT, pub_until INTEGER, pub_actor TEXT,
            pub_attempt INTEGER NOT NULL DEFAULT 0, ack_ref TEXT, last_error TEXT,
            UNIQUE(tenant,case_id,operation,request_key));
          CREATE TABLE IF NOT EXISTS tf_artifacts(task_id TEXT PRIMARY KEY REFERENCES tf_tasks(id),
            hash TEXT NOT NULL, body TEXT NOT NULL, producer TEXT NOT NULL, produced_at INTEGER NOT NULL);
          CREATE TABLE IF NOT EXISTS tf_outbox(event_id TEXT PRIMARY KEY, tenant TEXT NOT NULL,
            task_id TEXT NOT NULL REFERENCES tf_tasks(id), available_at INTEGER NOT NULL, delivered INTEGER NOT NULL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS tf_events(event_id TEXT PRIMARY KEY, tenant TEXT NOT NULL,
            task_id TEXT NOT NULL REFERENCES tf_tasks(id), actor TEXT NOT NULL, kind TEXT NOT NULL,
            body TEXT NOT NULL, recorded_at INTEGER NOT NULL);
          CREATE TRIGGER IF NOT EXISTS tf_events_no_update BEFORE UPDATE ON tf_events BEGIN SELECT RAISE(ABORT,'immutable audit'); END;
          CREATE TRIGGER IF NOT EXISTS tf_events_no_delete BEFORE DELETE ON tf_events BEGIN SELECT RAISE(ABORT,'immutable audit'); END;
          CREATE TRIGGER IF NOT EXISTS tf_artifacts_no_update BEFORE UPDATE ON tf_artifacts BEGIN SELECT RAISE(ABORT,'immutable artifact'); END;
          CREATE TRIGGER IF NOT EXISTS tf_artifacts_no_delete BEFORE DELETE ON tf_artifacts BEGIN SELECT RAISE(ABORT,'immutable artifact'); END;
        """)

    def close(self):
        self.db.close()

    def now(self):
        result = self.clock()
        integer(result, "server seconds")
        return result

    @contextmanager
    def tx(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def _role(self, actor, role):
        label(actor.tenant, "tenant")
        label(actor.actor_id, "actor")
        if actor.role != role:
            raise PermissionError(f"Requires {role} role from trusted adapter")

    def _row(self, actor, task_id):
        row = self.db.execute(
            "SELECT * FROM tf_tasks WHERE id=? AND tenant=?", (task_id, actor.tenant)
        ).fetchone()
        if row is None:
            raise FlowError("Unknown task in tenant")
        return row

    def _event(self, task, actor, kind, body):
        event_id = fingerprint([task["id"], actor, kind, body])
        self.db.execute(
            "INSERT OR IGNORE INTO tf_events VALUES(?,?,?,?,?,?,?)",
            (
                event_id,
                task["tenant"],
                task["id"],
                actor,
                kind,
                canonical(body),
                self.now(),
            ),
        )

    def _enqueue(self, task, generation, at):
        self.db.execute(
            "INSERT OR IGNORE INTO tf_outbox(event_id,tenant,task_id,available_at) VALUES(?,?,?,?)",
            (f'{task["id"]}:run:{generation}', task["tenant"], task["id"], at),
        )

    def submit(
        self,
        actor,
        case_id,
        operation,
        request_key,
        payload,
        *,
        budget_seconds=300,
        max_attempts=3,
    ):
        self._role(actor, "analyst")
        for value, name in [
            (case_id, "case"),
            (operation, "operation"),
            (request_key, "request key"),
        ]:
            label(value, name)
        integer(budget_seconds, "work budget", 1, 86400)
        integer(max_attempts, "attempt budget", 1, 10)
        body, now = canonical(payload), self.now()
        content_hash = fingerprint(
            {
                "payload": payload,
                "budget_seconds": budget_seconds,
                "max_attempts": max_attempts,
            }
        )
        conflict = False
        with self.tx():
            found = self.db.execute(
                "SELECT * FROM tf_tasks WHERE tenant=? AND case_id=? AND operation=? AND request_key=?",
                (actor.tenant, case_id, operation, request_key),
            ).fetchone()
            if found:
                conflict = found["input_hash"] != content_hash
                self._event(
                    found,
                    actor.actor_id,
                    "submit_conflict" if conflict else "submit_reused",
                    {"input_hash": content_hash},
                )
                task_id = found["id"]
            else:
                task_id = str(uuid.uuid4())
                self.db.execute(
                    """INSERT INTO tf_tasks(id,tenant,case_id,operation,request_key,input_hash,input_json,
                    state,max_attempts,work_deadline,next_run) VALUES(?,?,?,?,?,?,?,'queued',?,?,?)""",
                    (
                        task_id,
                        actor.tenant,
                        case_id,
                        operation,
                        request_key,
                        content_hash,
                        body,
                        max_attempts,
                        now + budget_seconds,
                        now,
                    ),
                )
                if self.test_hook:
                    self.test_hook("submit-after-task")
                task = self._row(actor, task_id)
                self._enqueue(task, 1, now)
                self._event(
                    task, actor.actor_id, "submitted", {"input_hash": content_hash}
                )
        if conflict:
            raise IdempotencyConflict(
                "Same business key has different input; audit retained"
            )
        return {"task_id": task_id, "reused": found is not None}

    def task(self, actor, task_id):
        result = dict(self._row(actor, task_id))
        for name in ["lease_token", "pub_token"]:
            result.pop(name)
        return result

    def events(self, actor, task_id):
        self._row(actor, task_id)
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT kind,actor,body,recorded_at FROM tf_events WHERE task_id=? ORDER BY rowid",
                (task_id,),
            )
        ]

    def outbox_due(self, actor):
        self._role(actor, "dispatcher")
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT * FROM tf_outbox WHERE tenant=? AND delivered=0 AND available_at<=? ORDER BY available_at,event_id LIMIT 100",
                (actor.tenant, self.now()),
            )
        ]

    def acknowledge_outbox(self, actor, event_id):
        self._role(actor, "dispatcher")
        with self.tx():
            self.db.execute(
                "UPDATE tf_outbox SET delivered=1 WHERE tenant=? AND event_id=?",
                (actor.tenant, event_id),
            )

    def claim(self, actor, task_id, *, lease_seconds=20):
        self._role(actor, "worker")
        integer(lease_seconds, "lease", 1, 3600)
        with self.tx():
            now = self.now()
            row = self._row(actor, task_id)
            if row["state"] not in {"queued", "retry_wait"} or row["next_run"] > now:
                return None
            if row["work_deadline"] <= now or row["attempt"] >= row["max_attempts"]:
                self.db.execute(
                    "UPDATE tf_tasks SET state='failed',last_error='work budget exhausted' WHERE id=?",
                    (task_id,),
                )
                self._event(
                    row, actor.actor_id, "budget_exhausted", {"attempt": row["attempt"]}
                )
                return None
            token = str(uuid.uuid4())
            attempt = row["attempt"] + 1
            self.db.execute(
                "UPDATE tf_tasks SET state='running',worker_id=?,lease_token=?,lease_until=?,attempt=? WHERE id=?",
                (
                    actor.actor_id,
                    token,
                    min(now + lease_seconds, row["work_deadline"]),
                    attempt,
                    task_id,
                ),
            )
            self._event(row, actor.actor_id, "claimed", {"attempt": attempt})
            return WorkLease(task_id, token, attempt)

    def _current(self, row, actor, lease):
        now = self.now()
        return (
            row["state"] == "running"
            and row["worker_id"] == actor.actor_id
            and row["lease_token"] == lease.token
            and row["attempt"] == lease.attempt
            and row["lease_until"] > now
            and row["work_deadline"] > now
        )

    def heartbeat(self, actor, lease, *, lease_seconds=20):
        self._role(actor, "worker")
        integer(lease_seconds, "lease", 1, 3600)
        with self.tx():
            row = self._row(actor, lease.task_id)
            if not self._current(row, actor, lease):
                return False
            self.db.execute(
                "UPDATE tf_tasks SET lease_until=? WHERE id=?",
                (min(self.now() + lease_seconds, row["work_deadline"]), lease.task_id),
            )
            return True

    def _retry_or_fail(self, row, actor, reason):
        now = self.now()
        delay = min(60, 2 ** max(0, row["attempt"] - 1))
        retry = (
            row["attempt"] < row["max_attempts"] and now + delay < row["work_deadline"]
        )
        state = "retry_wait" if retry else "failed"
        self.db.execute(
            "UPDATE tf_tasks SET state=?,next_run=?,last_error=? WHERE id=?",
            (state, now + delay, reason, row["id"]),
        )
        if retry:
            self._enqueue(row, row["attempt"] + 1, now + delay)
        self._event(
            row,
            actor,
            "retry_scheduled" if retry else "failed",
            {"attempt": row["attempt"], "reason": reason},
        )

    def fail(self, actor, lease, *, transient, reason):
        self._role(actor, "worker")
        label(reason, "failure reason")
        if type(transient) is not bool:
            raise FlowError("Failure classification must be explicit")
        with self.tx():
            row = self._row(actor, lease.task_id)
            if not self._current(row, actor, lease):
                return False
            if transient:
                self._retry_or_fail(row, actor.actor_id, reason)
            else:
                self.db.execute(
                    "UPDATE tf_tasks SET state='failed',last_error=? WHERE id=?",
                    (reason, lease.task_id),
                )
                self._event(
                    row,
                    actor.actor_id,
                    "permanent_failure",
                    {"attempt": row["attempt"], "reason": reason},
                )
            return True

    def complete(self, actor, lease, output):
        self._role(actor, "worker")
        body = canonical(output)
        digest = fingerprint(output)
        with self.tx():
            row = self._row(actor, lease.task_id)
            if (
                row["output_hash"]
                and row["lease_token"] == lease.token
                and row["worker_id"] == actor.actor_id
                and row["attempt"] == lease.attempt
            ):
                result = "duplicate" if row["output_hash"] == digest else "conflict"
                self._event(
                    row, actor.actor_id, "completion_" + result, {"hash": digest}
                )
                return result
            if not self._current(row, actor, lease):
                self._event(
                    row,
                    actor.actor_id,
                    "stale_completion",
                    {"attempt": lease.attempt, "hash": digest},
                )
                return "stale"
            changed = self.db.execute(
                """UPDATE tf_tasks SET state='review_pending',output_hash=? WHERE id=?
                AND state='running' AND lease_token=? AND lease_until>?""",
                (digest, lease.task_id, lease.token, self.now()),
            ).rowcount
            if changed != 1:
                return "stale"
            self.db.execute(
                "INSERT INTO tf_artifacts VALUES(?,?,?,?,?)",
                (lease.task_id, digest, body, actor.actor_id, self.now()),
            )
            if self.test_hook:
                self.test_hook("complete-after-artifact")
            self._event(
                row,
                actor.actor_id,
                "output_ready",
                {"attempt": lease.attempt, "hash": digest},
            )
            return "accepted"

    def review(self, actor, task_id, expected_hash, *, approve, reason):
        self._role(actor, "reviewer")
        label(reason, "review reason")
        if type(approve) is not bool:
            raise FlowError("Review decision must be explicit")
        with self.tx():
            row = self._row(actor, task_id)
            target = "approved" if approve else "rejected"
            if row["worker_id"] == actor.actor_id:
                raise PermissionError("Producer cannot review own output")
            submitter = self.db.execute(
                "SELECT actor FROM tf_events WHERE task_id=? AND kind='submitted' LIMIT 1",
                (task_id,),
            ).fetchone()
            if submitter and submitter["actor"] == actor.actor_id:
                raise PermissionError("Submitter cannot review own case output")
            if row["output_hash"] != expected_hash:
                raise FlowError("Review hash mismatch")
            if row["state"] == target and row["reviewer_id"] == actor.actor_id:
                previous = self.db.execute(
                    "SELECT body FROM tf_events WHERE task_id=? AND kind='reviewed'",
                    (task_id,),
                ).fetchone()
                if previous and json.loads(previous["body"]) != {
                    "hash": expected_hash,
                    "approve": approve,
                    "reason": reason,
                }:
                    raise IdempotencyConflict("Review replay changes recorded decision")
                return "duplicate"
            if row["state"] != "review_pending":
                raise FlowError("Output is not pending review")
            self.db.execute(
                "UPDATE tf_tasks SET state=?,reviewed_hash=?,reviewer_id=? WHERE id=?",
                (target, expected_hash, actor.actor_id, task_id),
            )
            self._event(
                row,
                actor.actor_id,
                "reviewed",
                {"hash": expected_hash, "approve": approve, "reason": reason},
            )
            return "accepted"

    def begin_publication(self, actor, task_id, *, timeout_seconds=10):
        self._role(actor, "publisher")
        integer(timeout_seconds, "publication timeout", 1, 3600)
        with self.tx():
            row = self._row(actor, task_id)
            if row["state"] != "approved" or row["reviewed_hash"] != row["output_hash"]:
                raise FlowError("Current artifact must be approved")
            if row["worker_id"] == actor.actor_id:
                raise PermissionError("Producer cannot publish own output")
            if row["pub_attempt"] >= 3:
                raise FlowError("Publication attempt budget exhausted")
            request_key = fingerprint(
                [row["tenant"], task_id, row["output_hash"], "archive-approved-draft"]
            )
            token = str(uuid.uuid4())
            attempt = row["pub_attempt"] + 1
            self.db.execute(
                "UPDATE tf_tasks SET state='publishing',pub_key=?,pub_token=?,pub_until=?,pub_actor=?,pub_attempt=? WHERE id=?",
                (
                    request_key,
                    token,
                    self.now() + timeout_seconds,
                    actor.actor_id,
                    attempt,
                    task_id,
                ),
            )
            self._event(
                row,
                actor.actor_id,
                "publication_prepared",
                {"key": request_key, "attempt": attempt},
            )
            return PublishLease(task_id, token, request_key, row["output_hash"])

    def publication_uncertain(self, actor, lease, reason):
        self._role(actor, "publisher")
        label(reason, "uncertainty reason")
        with self.tx():
            row = self._row(actor, lease.task_id)
            if (
                row["state"] != "publishing"
                or row["pub_token"] != lease.token
                or row["pub_actor"] != actor.actor_id
                or row["pub_key"] != lease.request_key
                or row["output_hash"] != lease.artifact_hash
            ):
                return False
            self.db.execute(
                "UPDATE tf_tasks SET state='uncertain',last_error=? WHERE id=?",
                (reason, lease.task_id),
            )
            self._event(
                row,
                actor.actor_id,
                "publication_uncertain",
                {"attempt": row["pub_attempt"], "reason": reason},
            )
            return True

    def confirm_publication(self, actor, lease, ack_ref):
        self._role(actor, "publisher")
        label(ack_ref, "acknowledgement")
        with self.tx():
            row = self._row(actor, lease.task_id)
            matching = (
                row["pub_token"] == lease.token
                and row["pub_key"] == lease.request_key
                and row["pub_actor"] == actor.actor_id
                and row["output_hash"] == lease.artifact_hash
            )
            if matching and row["state"] == "completed" and row["ack_ref"] == ack_ref:
                return "duplicate"
            if (
                not matching
                or row["state"] != "publishing"
                or row["pub_until"] <= self.now()
            ):
                if matching and row["state"] == "publishing":
                    self.db.execute(
                        "UPDATE tf_tasks SET state='uncertain' WHERE id=?",
                        (lease.task_id,),
                    )
                self._event(
                    row,
                    actor.actor_id,
                    "late_publication_ack",
                    {"key": lease.request_key, "ack": ack_ref},
                )
                return "stale"
            self.db.execute(
                "UPDATE tf_tasks SET state='completed',ack_ref=? WHERE id=?",
                (ack_ref, lease.task_id),
            )
            self._event(
                row,
                actor.actor_id,
                "publication_confirmed",
                {"key": lease.request_key, "ack": ack_ref},
            )
            return "accepted"

    def resolve_publication(self, actor, task_id, request_key, *, applied, evidence):
        self._role(actor, "operator")
        label(evidence, "verification evidence")
        if type(applied) is not bool:
            raise FlowError("Verification outcome must be explicit")
        with self.tx():
            row = self._row(actor, task_id)
            if actor.actor_id in {row["worker_id"], row["pub_actor"]}:
                raise PermissionError("Independent verifier required")
            previous = self.db.execute(
                "SELECT actor,body FROM tf_events WHERE task_id=? AND kind='publication_resolved' ORDER BY rowid DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            expected = {
                "attempt": row["pub_attempt"],
                "key": request_key,
                "applied": applied,
                "evidence": evidence,
            }
            if (
                previous
                and json.loads(previous["body"])["attempt"] == row["pub_attempt"]
            ):
                if (
                    previous["actor"] == actor.actor_id
                    and json.loads(previous["body"]) == expected
                ):
                    return "duplicate"
                raise IdempotencyConflict("Resolution replay changes recorded evidence")
            if row["state"] != "uncertain" or row["pub_key"] != request_key:
                raise FlowError("No matching uncertain publication")
            self.db.execute(
                "UPDATE tf_tasks SET state=?,ack_ref=?,last_error=NULL WHERE id=?",
                (
                    "completed" if applied else "approved",
                    evidence if applied else None,
                    task_id,
                ),
            )
            self._event(
                row,
                actor.actor_id,
                "publication_resolved",
                {
                    "attempt": row["pub_attempt"],
                    "key": request_key,
                    "applied": applied,
                    "evidence": evidence,
                },
            )
            return "accepted"

    def sweep(self, actor):
        self._role(actor, "operator")
        now = self.now()
        changed = []
        with self.tx():
            rows = self.db.execute(
                """SELECT * FROM tf_tasks WHERE tenant=? AND (
                (state='running' AND lease_until<=?) OR (state IN ('queued','retry_wait') AND work_deadline<=?)
                OR (state='publishing' AND pub_until<=?)) LIMIT 100""",
                (actor.tenant, now, now, now),
            ).fetchall()
            for row in rows:
                if row["state"] == "publishing":
                    self.db.execute(
                        "UPDATE tf_tasks SET state='uncertain',last_error='publication lease expired' WHERE id=?",
                        (row["id"],),
                    )
                    self._event(
                        row,
                        actor.actor_id,
                        "publication_uncertain",
                        {"attempt": row["pub_attempt"], "reason": "lease expired"},
                    )
                else:
                    self._retry_or_fail(
                        row, actor.actor_id, "work lease or budget expired"
                    )
                changed.append(row["id"])
        return changed
