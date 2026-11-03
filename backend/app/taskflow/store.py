"""Native PostgreSQL repository. Every public mutation owns one short transaction."""

from contextlib import contextmanager
from datetime import timedelta
import uuid

import psycopg2
from psycopg2.extras import Json, RealDictCursor

from app.services.task_flow import (
    FlowError,
    IdempotencyConflict,
    WorkLease,
    PublishLease,
    canonical,
    fingerprint,
    integer,
    label,
)
from app.taskflow.schema import SCHEMA_SQL


class PgTaskFlow:
    def __init__(self, dsn, *, test_hook=None, cursor=None):
        self.dsn, self.test_hook = dsn, test_hook
        # Trusted HTTP gateway may share its authorization transaction. Never
        # accept this cursor or transaction control from a client request.
        self._cursor = cursor

    @contextmanager
    def tx(self):
        if self._cursor is not None:
            yield self._cursor
            return
        connection = psycopg2.connect(
            self.dsn, connect_timeout=3, application_name="audit-task-flow"
        )
        try:
            with connection:
                with connection.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute(
                        "SET LOCAL statement_timeout='5s'; SET LOCAL lock_timeout='2s'; SET LOCAL timezone='UTC'"
                    )
                    yield cur
        finally:
            connection.close()

    def migrate(self):
        with self.tx() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(73190405)")
            cur.execute(SCHEMA_SQL)

    @staticmethod
    def now(cur):
        cur.execute("SELECT clock_timestamp() AS now")
        return cur.fetchone()["now"]

    @staticmethod
    def role(actor, role):
        label(actor.tenant, "tenant")
        label(actor.actor_id, "actor")
        if actor.role != role:
            raise PermissionError(f"Requires trusted {role} context")

    @staticmethod
    def row(cur, actor, task_id, *, lock=False, skip=False):
        suffix = " FOR UPDATE" if lock else ""
        if skip:
            suffix += " SKIP LOCKED"
        cur.execute(
            "SELECT * FROM audit_flow.tasks WHERE tenant=%s AND id=%s" + suffix,
            (actor.tenant, task_id),
        )
        row = cur.fetchone()
        if row is None and not skip:
            raise FlowError("Unknown task in tenant")
        return row

    @staticmethod
    def event(cur, row, actor, kind, body):
        cur.execute(
            "INSERT INTO audit_flow.events(event_id,task_id,tenant,actor,kind,body) VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (
                fingerprint([row["id"], actor, kind, body]),
                row["id"],
                row["tenant"],
                actor,
                kind,
                Json(body, dumps=canonical),
            ),
        )

    @staticmethod
    def enqueue(cur, row, generation, at):
        cur.execute(
            "INSERT INTO audit_flow.outbox(event_id,task_id,tenant,generation,available_at) VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (f'{row["id"]}:run:{generation}', row["id"], row["tenant"], generation, at),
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
        self.role(actor, "analyst")
        for value, name in [
            (case_id, "case"),
            (operation, "operation"),
            (request_key, "request key"),
        ]:
            label(value, name)
        integer(budget_seconds, "work budget", 1, 86400)
        integer(max_attempts, "attempt budget", 1, 10)
        canonical(payload)
        digest = fingerprint(
            {
                "payload": payload,
                "budget_seconds": budget_seconds,
                "max_attempts": max_attempts,
            }
        )
        conflict = False
        with self.tx() as cur:
            cur.execute(
                """INSERT INTO audit_flow.tasks(id,tenant,case_id,operation,request_key,input_hash,input_json,submitter,state,max_attempts,work_deadline,next_run)
             VALUES(%s,%s,%s,%s,%s,%s,%s,%s,'queued',%s,clock_timestamp()+%s*interval '1 second',clock_timestamp())
             ON CONFLICT(tenant,case_id,operation,request_key) DO NOTHING RETURNING *""",
                (
                    str(uuid.uuid4()),
                    actor.tenant,
                    case_id,
                    operation,
                    request_key,
                    digest,
                    Json(payload, dumps=canonical),
                    actor.actor_id,
                    max_attempts,
                    budget_seconds,
                ),
            )
            row = cur.fetchone()
            reused = row is None
            if reused:
                # A new READ COMMITTED statement sees the concurrent winner.
                cur.execute(
                    "SELECT * FROM audit_flow.tasks WHERE tenant=%s AND case_id=%s AND operation=%s AND request_key=%s FOR UPDATE",
                    (actor.tenant, case_id, operation, request_key),
                )
                row = cur.fetchone()
                conflict = row["input_hash"] != digest
                self.event(
                    cur,
                    row,
                    actor.actor_id,
                    "submit_conflict" if conflict else "submit_reused",
                    {"input_hash": digest},
                )
            else:
                if self.test_hook:
                    self.test_hook("submit-after-task")
                self.enqueue(cur, row, 1, row["next_run"])
                self.event(
                    cur, row, actor.actor_id, "submitted", {"input_hash": digest}
                )
            result = {"task_id": row["id"], "reused": reused}
        if conflict:
            raise IdempotencyConflict(
                "Same business key has different input; original retained"
            )
        return result

    def task(self, actor, task_id):
        with self.tx() as cur:
            result = dict(self.row(cur, actor, task_id))
            result.pop("lease_token")
            result.pop("pub_token")
            return result

    def events(self, actor, task_id):
        with self.tx() as cur:
            self.row(cur, actor, task_id)
            cur.execute(
                "SELECT sequence,actor,kind,body,recorded_at FROM audit_flow.events WHERE task_id=%s ORDER BY sequence",
                (task_id,),
            )
            return [dict(r) for r in cur.fetchall()]

    def claim(self, actor, task_id, *, lease_seconds=20):
        self.role(actor, "worker")
        integer(lease_seconds, "lease", 1, 3600)
        with self.tx() as cur:
            row = self.row(cur, actor, task_id, lock=True, skip=True)
            now = self.now(cur)  # Read DB time AFTER acquiring the row lock.
            if (
                not row
                or row["state"] not in {"queued", "retry_wait"}
                or row["next_run"] > now
            ):
                return None
            if row["work_deadline"] <= now or row["attempt"] >= row["max_attempts"]:
                cur.execute(
                    "UPDATE audit_flow.tasks SET state='failed',last_error='work budget exhausted' WHERE id=%s",
                    (task_id,),
                )
                self.event(
                    cur,
                    row,
                    actor.actor_id,
                    "budget_exhausted",
                    {"attempt": row["attempt"]},
                )
                return None
            token = str(uuid.uuid4())
            attempt = row["attempt"] + 1
            cur.execute(
                "UPDATE audit_flow.tasks SET state='running',attempt=%s,lease_token=%s,lease_until=%s,worker_id=%s WHERE id=%s RETURNING id",
                (
                    attempt,
                    token,
                    min(now + timedelta(seconds=lease_seconds), row["work_deadline"]),
                    actor.actor_id,
                    task_id,
                ),
            )
            self.event(cur, row, actor.actor_id, "claimed", {"attempt": attempt})
            return WorkLease(task_id, token, attempt)

    @staticmethod
    def current(row, actor, lease, now):
        return (
            row["state"] == "running"
            and row["worker_id"] == actor.actor_id
            and str(row["lease_token"]) == lease.token
            and row["attempt"] == lease.attempt
            and row["lease_until"] > now
            and row["work_deadline"] > now
        )

    def heartbeat(self, actor, lease, *, lease_seconds=20):
        self.role(actor, "worker")
        integer(lease_seconds, "lease", 1, 3600)
        with self.tx() as cur:
            row = self.row(cur, actor, lease.task_id, lock=True)
            now = self.now(cur)
            if not self.current(row, actor, lease, now):
                return False
            cur.execute(
                "UPDATE audit_flow.tasks SET lease_until=%s WHERE id=%s",
                (
                    min(now + timedelta(seconds=lease_seconds), row["work_deadline"]),
                    lease.task_id,
                ),
            )
            return True

    def retry_or_fail(self, cur, row, actor, reason, now):
        delay = min(60, 2 ** max(0, row["attempt"] - 1))
        due = now + timedelta(seconds=delay)
        retry = row["attempt"] < row["max_attempts"] and due < row["work_deadline"]
        cur.execute(
            "UPDATE audit_flow.tasks SET state=%s,next_run=%s,last_error=%s WHERE id=%s",
            ("retry_wait" if retry else "failed", due, reason, row["id"]),
        )
        if retry:
            self.enqueue(cur, row, row["attempt"] + 1, due)
        self.event(
            cur,
            row,
            actor,
            "retry_scheduled" if retry else "failed",
            {"attempt": row["attempt"], "reason": reason},
        )

    def fail(self, actor, lease, *, transient, reason):
        self.role(actor, "worker")
        label(reason, "error reason")
        if type(transient) is not bool:
            raise FlowError("Explicit classification required")
        with self.tx() as cur:
            row = self.row(cur, actor, lease.task_id, lock=True)
            now = self.now(cur)
            if not self.current(row, actor, lease, now):
                return False
            if transient:
                self.retry_or_fail(cur, row, actor.actor_id, reason, now)
            else:
                cur.execute(
                    "UPDATE audit_flow.tasks SET state='failed',last_error=%s WHERE id=%s",
                    (reason, lease.task_id),
                )
                self.event(
                    cur,
                    row,
                    actor.actor_id,
                    "permanent_failure",
                    {"attempt": lease.attempt, "reason": reason},
                )
            return True

    def complete(self, actor, lease, output):
        self.role(actor, "worker")
        canonical(output)
        digest = fingerprint(output)
        with self.tx() as cur:
            row = self.row(cur, actor, lease.task_id, lock=True)
            now = self.now(cur)
            if (
                row["output_hash"]
                and str(row["lease_token"]) == lease.token
                and row["attempt"] == lease.attempt
                and row["worker_id"] == actor.actor_id
            ):
                result = "duplicate" if row["output_hash"] == digest else "conflict"
                self.event(
                    cur, row, actor.actor_id, "completion_" + result, {"hash": digest}
                )
                return result
            if not self.current(row, actor, lease, now):
                self.event(
                    cur,
                    row,
                    actor.actor_id,
                    "stale_completion",
                    {"attempt": lease.attempt, "hash": digest},
                )
                return "stale"
            # CAS and all domain writes commit together. Recheck the DB clock in
            # the final UPDATE rather than relying on the earlier Python check.
            cur.execute(
                """UPDATE audit_flow.tasks SET state='review_pending',output_hash=%s WHERE id=%s AND tenant=%s
             AND state='running' AND worker_id=%s AND lease_token=%s AND attempt=%s
             AND lease_until>clock_timestamp() AND work_deadline>clock_timestamp() RETURNING id""",
                (
                    digest,
                    lease.task_id,
                    actor.tenant,
                    actor.actor_id,
                    lease.token,
                    lease.attempt,
                ),
            )
            if not cur.fetchone():
                return "stale"
            cur.execute(
                "INSERT INTO audit_flow.artifacts(task_id,hash,body,producer) VALUES(%s,%s,%s,%s)",
                (lease.task_id, digest, Json(output, dumps=canonical), actor.actor_id),
            )
            if self.test_hook:
                self.test_hook("complete-after-artifact")
            self.event(
                cur,
                row,
                actor.actor_id,
                "output_ready",
                {"attempt": lease.attempt, "hash": digest},
            )
            return "accepted"

    def review(self, actor, task_id, expected_hash, *, approve, reason):
        self.role(actor, "reviewer")
        label(reason, "review reason")
        if type(approve) is not bool:
            raise FlowError("Explicit decision required")
        with self.tx() as cur:
            row = self.row(cur, actor, task_id, lock=True)
            if actor.actor_id in {row["worker_id"], row["submitter"]}:
                raise PermissionError("Independent reviewer required")
            if row["output_hash"] != expected_hash:
                raise FlowError("Review hash mismatch")
            decision = {"hash": expected_hash, "approve": approve, "reason": reason}
            target = "approved" if approve else "rejected"
            if row["state"] == target and row["reviewer_id"] == actor.actor_id:
                cur.execute(
                    "SELECT body FROM audit_flow.events WHERE task_id=%s AND kind='reviewed'",
                    (task_id,),
                )
                if cur.fetchone()["body"] != decision:
                    raise IdempotencyConflict("Changed review replay")
                return "duplicate"
            if row["state"] != "review_pending":
                raise FlowError("Not pending review")
            cur.execute(
                "UPDATE audit_flow.tasks SET state=%s,reviewed_hash=%s,reviewer_id=%s WHERE id=%s",
                (target, expected_hash, actor.actor_id, task_id),
            )
            self.event(cur, row, actor.actor_id, "reviewed", decision)
            return "accepted"

    def begin_publication(self, actor, task_id, *, timeout_seconds=10):
        self.role(actor, "publisher")
        integer(timeout_seconds, "publication timeout", 1, 3600)
        with self.tx() as cur:
            row = self.row(cur, actor, task_id, lock=True)
            if row["state"] != "approved" or row["reviewed_hash"] != row["output_hash"]:
                raise FlowError("Current output must be approved")
            if row["worker_id"] == actor.actor_id:
                raise PermissionError("Producer cannot publish")
            if row["pub_attempt"] >= 3:
                raise FlowError("Publication budget exhausted")
            key = fingerprint(
                [row["tenant"], task_id, row["output_hash"], "archive-approved-draft"]
            )
            token = str(uuid.uuid4())
            attempt = row["pub_attempt"] + 1
            cur.execute(
                "UPDATE audit_flow.tasks SET state='publishing',pub_key=%s,pub_token=%s,pub_until=%s,pub_actor=%s,pub_attempt=%s WHERE id=%s",
                (
                    key,
                    token,
                    self.now(cur) + timedelta(seconds=timeout_seconds),
                    actor.actor_id,
                    attempt,
                    task_id,
                ),
            )
            self.event(
                cur,
                row,
                actor.actor_id,
                "publication_prepared",
                {"key": key, "attempt": attempt},
            )
            return PublishLease(task_id, token, key, row["output_hash"])

    def publication_uncertain(self, actor, lease, reason):
        self.role(actor, "publisher")
        label(reason, "uncertainty reason")
        with self.tx() as cur:
            row = self.row(cur, actor, lease.task_id, lock=True)
            if row["state"] != "publishing" or not self.publication_matches(
                row, actor, lease
            ):
                return False
            cur.execute(
                "UPDATE audit_flow.tasks SET state='uncertain',last_error=%s WHERE id=%s",
                (reason, lease.task_id),
            )
            self.event(
                cur,
                row,
                actor.actor_id,
                "publication_uncertain",
                {"attempt": row["pub_attempt"], "reason": reason},
            )
            return True

    @staticmethod
    def publication_matches(row, actor, lease):
        return (
            str(row["pub_token"]) == lease.token
            and row["pub_key"] == lease.request_key
            and row["pub_actor"] == actor.actor_id
            and row["output_hash"] == lease.artifact_hash
        )

    def confirm_publication(self, actor, lease, ack_ref):
        self.role(actor, "publisher")
        label(ack_ref, "acknowledgement")
        with self.tx() as cur:
            row = self.row(cur, actor, lease.task_id, lock=True)
            matching = self.publication_matches(row, actor, lease)
            if matching and row["state"] == "completed" and row["ack_ref"] == ack_ref:
                return "duplicate"
            if (
                not matching
                or row["state"] != "publishing"
                or row["pub_until"] <= self.now(cur)
            ):
                if matching and row["state"] == "publishing":
                    cur.execute(
                        "UPDATE audit_flow.tasks SET state='uncertain' WHERE id=%s",
                        (lease.task_id,),
                    )
                self.event(
                    cur,
                    row,
                    actor.actor_id,
                    "late_publication_ack",
                    {"key": lease.request_key, "ack": ack_ref},
                )
                return "stale"
            cur.execute(
                "UPDATE audit_flow.tasks SET state='completed',ack_ref=%s WHERE id=%s",
                (ack_ref, lease.task_id),
            )
            self.event(
                cur,
                row,
                actor.actor_id,
                "publication_confirmed",
                {"key": lease.request_key, "ack": ack_ref},
            )
            return "accepted"

    def resolve_publication(self, actor, task_id, request_key, *, applied, evidence):
        self.role(actor, "operator")
        label(evidence, "verification evidence")
        if type(applied) is not bool:
            raise FlowError("Explicit outcome required")
        with self.tx() as cur:
            row = self.row(cur, actor, task_id, lock=True)
            if actor.actor_id in {row["worker_id"], row["pub_actor"]}:
                raise PermissionError("Independent verifier required")
            decision = {
                "attempt": row["pub_attempt"],
                "key": request_key,
                "applied": applied,
                "evidence": evidence,
            }
            cur.execute(
                "SELECT actor,body FROM audit_flow.events WHERE task_id=%s AND kind='publication_resolved' ORDER BY sequence DESC LIMIT 1",
                (task_id,),
            )
            previous = cur.fetchone()
            if previous and previous["body"]["attempt"] == row["pub_attempt"]:
                if previous["actor"] == actor.actor_id and previous["body"] == decision:
                    return "duplicate"
                raise IdempotencyConflict("Changed recovery replay")
            if row["state"] != "uncertain" or row["pub_key"] != request_key:
                raise FlowError("No matching uncertain publication")
            cur.execute(
                "UPDATE audit_flow.tasks SET state=%s,ack_ref=%s,last_error=NULL WHERE id=%s",
                (
                    "completed" if applied else "approved",
                    evidence if applied else None,
                    task_id,
                ),
            )
            self.event(cur, row, actor.actor_id, "publication_resolved", decision)
            return "accepted"

    def claim_outbox(self, *, lease_seconds=10):
        integer(lease_seconds, "dispatch lease", 1, 3600)
        token = str(uuid.uuid4())
        with self.tx() as cur:
            cur.execute(
                """WITH due AS (
             SELECT o.event_id FROM audit_flow.outbox o JOIN audit_flow.tasks t ON t.id=o.task_id
             WHERE o.delivered_at IS NULL AND o.available_at<=clock_timestamp()
             AND (o.dispatch_until IS NULL OR o.dispatch_until<=clock_timestamp())
             AND t.state IN ('queued','retry_wait') AND t.next_run<=clock_timestamp()
             AND t.work_deadline>clock_timestamp() AND o.generation=t.attempt+1
             ORDER BY o.available_at,o.event_id LIMIT 1 FOR UPDATE OF o SKIP LOCKED)
             UPDATE audit_flow.outbox o SET dispatch_token=%s,dispatch_until=clock_timestamp()+%s*interval '1 second'
             FROM due WHERE o.event_id=due.event_id RETURNING o.*""",
                (token, lease_seconds),
            )
            row = cur.fetchone()
            return dict(row) if row else None

    def ack_outbox(self, event):
        with self.tx() as cur:
            cur.execute(
                """UPDATE audit_flow.outbox SET delivered_at=clock_timestamp(),deliveries=deliveries+1
             WHERE event_id=%s AND dispatch_token=%s AND delivered_at IS NULL
             AND dispatch_until>clock_timestamp() RETURNING event_id""",
                (event["event_id"], event["dispatch_token"]),
            )
            return cur.fetchone() is not None

    def sweep(self, *, rearm_seconds=20):
        integer(rearm_seconds, "rearm interval", 1, 3600)
        with self.tx() as cur:
            cur.execute("""SELECT * FROM audit_flow.tasks WHERE
             (state='running' AND lease_until<=clock_timestamp()) OR
             (state IN ('queued','retry_wait') AND work_deadline<=clock_timestamp()) OR
             (state='publishing' AND pub_until<=clock_timestamp())
             ORDER BY created_at LIMIT 100 FOR UPDATE SKIP LOCKED""")
            rows = cur.fetchall()
            for row in rows:
                if row["state"] == "publishing":
                    cur.execute(
                        "UPDATE audit_flow.tasks SET state='uncertain',last_error='publication lease expired' WHERE id=%s",
                        (row["id"],),
                    )
                    self.event(
                        cur,
                        row,
                        "system-sweeper",
                        "publication_uncertain",
                        {"attempt": row["pub_attempt"], "reason": "lease expired"},
                    )
                else:
                    self.retry_or_fail(
                        cur,
                        row,
                        "system-sweeper",
                        "lease or budget expired",
                        self.now(cur),
                    )
            # Broker acceptance is not completion. Re-wake still-ready tasks
            # after a quiet interval, including a lost broker queue after restart.
            cur.execute(
                """UPDATE audit_flow.outbox o SET delivered_at=NULL,dispatch_until=NULL
             FROM audit_flow.tasks t WHERE t.id=o.task_id AND t.state IN ('queued','retry_wait')
             AND t.next_run<=clock_timestamp() AND t.work_deadline>clock_timestamp()
             AND o.generation=t.attempt+1 AND o.delivered_at<clock_timestamp()-%s*interval '1 second'""",
                (rearm_seconds,),
            )
            return {"expired": len(rows), "rearmed": cur.rowcount}
