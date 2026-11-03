"""Real PostgreSQL contract tests; never run against an application database."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import timedelta
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest
import uuid

import psycopg2

from app.services.task_flow import Actor, FlowError, IdempotencyConflict, fingerprint
from app.taskflow.store import PgTaskFlow
from app.taskflow.tasks import build_control_draft


class PgTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = os.environ["AUDIT_FLOW_TEST_DSN"]
        params = psycopg2.extensions.parse_dsn(cls.dsn)
        if (
            params.get("dbname") != "audit_flow_test"
            or params.get("host") != "127.0.0.1"
        ):
            raise RuntimeError(
                "Tests require the dedicated loopback audit_flow_test database"
            )
        PgTaskFlow(cls.dsn).migrate()

    def setUp(self):
        self.f = PgTaskFlow(self.dsn)
        self.tenant = "test-" + uuid.uuid4().hex
        self.m = Actor(self.tenant, "maker", "analyst")
        self.w = Actor(self.tenant, "worker", "worker")
        self.r = Actor(self.tenant, "reviewer", "reviewer")
        self.p = Actor(self.tenant, "publisher", "publisher")
        self.o = Actor(self.tenant, "operator", "operator")
        self.payload = {
            "evidence_sha256": fingerprint("synthetic evidence"),
            "delta_raw": "1250000",
            "decimals": 6,
            "policy_version": "p1",
        }

    def tearDown(self):
        # No DELETE/TRUNCATE of history. Prevent old test tasks entering dispatch.
        with self.f.tx() as cur:
            cur.execute(
                "UPDATE audit_flow.tasks SET state='failed' WHERE tenant=%s",
                (self.tenant,),
            )

    def new(self, **kwargs):
        return self.f.submit(
            self.m, "daily", "control_draft:v1", "key-1", self.payload, **kwargs
        )["task_id"]

    def ready(self):
        task = self.new()
        lease = self.f.claim(self.w, task)
        self.assertEqual(
            self.f.complete(self.w, lease, {"draft": "review"}), "accepted"
        )
        return task, self.f.task(self.m, task)["output_hash"]

    def approved(self):
        task, digest = self.ready()
        self.f.review(self.r, task, digest, approve=True, reason="checked")
        return task

    def adjust(self, task, field, expression):
        # Only trusted test constants select SQL identifiers/expressions.
        with self.f.tx() as cur:
            cur.execute(
                f"UPDATE audit_flow.tasks SET {field}={expression} WHERE id=%s", (task,)
            )

    def count(self, table):
        with self.f.tx() as cur:
            cur.execute(
                f"SELECT count(*) AS n FROM audit_flow.{table} WHERE tenant=%s",
                (self.tenant,),
            )
            return cur.fetchone()["n"]

    def artifact_count(self, task):
        with self.f.tx() as cur:
            cur.execute(
                "SELECT count(*) AS n FROM audit_flow.artifacts WHERE task_id=%s",
                (task,),
            )
            return cur.fetchone()["n"]

    def test_duplicate_submit_and_policy_conflict(self):
        task = self.new()
        self.assertEqual(self.new(), task)
        self.assertEqual(self.count("tasks"), 1)
        self.assertEqual(self.count("outbox"), 1)
        with self.assertRaises(IdempotencyConflict):
            self.new(max_attempts=1)
        self.assertIn(
            "submit_conflict", [e["kind"] for e in self.f.events(self.m, task)]
        )

    def test_concurrent_submissions_use_database_unique_constraint(self):
        barrier = threading.Barrier(4)

        def submit(_):
            barrier.wait()
            return self.new()

        with ThreadPoolExecutor(4) as pool:
            ids = list(pool.map(submit, range(4)))
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(self.count("tasks"), 1)

    def test_tenant_isolation(self):
        task = self.new()
        with self.assertRaises(FlowError):
            self.f.task(Actor("other", "maker", "analyst"), task)
        self.assertNotEqual(
            self.f.submit(
                Actor("other", "maker", "analyst"),
                "daily",
                "control_draft:v1",
                "key-1",
                self.payload,
            )["task_id"],
            task,
        )
        with self.f.tx() as cur:
            cur.execute(
                "UPDATE audit_flow.tasks SET state='failed' WHERE tenant='other'"
            )

    def test_task_and_outbox_rollback_together(self):
        def fail(stage):
            if stage == "submit-after-task":
                raise RuntimeError("injected")

        self.f.test_hook = fail
        with self.assertRaises(RuntimeError):
            self.new()
        self.assertEqual(self.count("tasks"), 0)
        self.assertEqual(self.count("outbox"), 0)

    def test_two_independent_processes_claim_once(self):
        task = self.new()
        script = Path(__file__).with_name("taskflow_pg_child.py")
        procs = [
            subprocess.Popen(
                [
                    sys.executable,
                    str(script),
                    "claim",
                    self.dsn,
                    self.tenant,
                    task,
                    w,
                    "{}",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for w in ["w1", "w2"]
        ]
        leases = []
        for proc in procs:
            stdout, stderr = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 0, stderr)
            leases.append(json.loads(stdout)["lease"])
        self.assertEqual(sum(lease is not None for lease in leases), 1)

    def test_skip_locked_dispatchers_claim_different_notifications(self):
        one = self.new()
        two = self.f.submit(self.m, "daily", "control_draft:v1", "key-2", self.payload)[
            "task_id"
        ]
        with self.f.tx() as locked:
            locked.execute(
                "SELECT event_id FROM audit_flow.outbox WHERE task_id=%s FOR UPDATE",
                (one,),
            )
            event = self.f.claim_outbox()
            self.assertEqual(event["task_id"], two)
        self.assertEqual(self.f.claim_outbox()["task_id"], one)

    def test_duplicate_delivery_and_completion(self):
        task = self.new()
        lease = self.f.claim(self.w, task)
        self.assertIsNone(self.f.claim(self.w, task))
        self.assertEqual(self.f.complete(self.w, lease, {}), "accepted")
        self.assertEqual(self.f.complete(self.w, lease, {}), "duplicate")
        self.assertEqual(self.f.complete(self.w, lease, {"changed": True}), "conflict")
        self.assertEqual(self.artifact_count(task), 1)

    def test_expired_lease_cannot_heartbeat_or_finish(self):
        task = self.new()
        lease = self.f.claim(self.w, task)
        self.adjust(task, "lease_until", "clock_timestamp()-interval '1 second'")
        self.assertFalse(self.f.heartbeat(self.w, lease))
        self.assertEqual(self.f.complete(self.w, lease, {}), "stale")

    def test_database_time_is_read_after_lock_wait(self):
        task = self.new()
        lease = self.f.claim(self.w, task)
        with self.f.tx() as lock:
            lock.execute(
                "UPDATE audit_flow.tasks SET lease_until=clock_timestamp()+interval '0.15 second' WHERE id=%s",
                (task,),
            )
            with ThreadPoolExecutor(1) as pool:
                future = pool.submit(self.f.complete, self.w, lease, {})
                time.sleep(0.25)
                # Release the lock before joining the competing completion.
                lock.connection.commit()
                self.assertEqual(future.result(timeout=3), "stale")

    def test_old_attempt_cannot_overwrite_new_one(self):
        task = self.new()
        old = self.f.claim(self.w, task)
        self.adjust(task, "lease_until", "clock_timestamp()-interval '1 second'")
        self.f.sweep()
        self.adjust(task, "next_run", "clock_timestamp()-interval '1 second'")
        new = self.f.claim(self.w, task)
        self.assertEqual(new.attempt, 2)
        self.assertEqual(self.f.complete(self.w, old, {"old": True}), "stale")
        self.assertEqual(self.f.complete(self.w, new, {"new": True}), "accepted")

    def test_retry_backoff_and_attempt_budget(self):
        task = self.new(max_attempts=2)
        lease = self.f.claim(self.w, task)
        before = self.f.task(self.m, task)["next_run"]
        self.f.fail(self.w, lease, transient=True, reason="temporary")
        self.assertGreaterEqual(
            self.f.task(self.m, task)["next_run"], before + timedelta(seconds=1)
        )
        self.assertIsNone(self.f.claim(self.w, task))
        self.adjust(task, "next_run", "clock_timestamp()-interval '1 second'")
        self.f.fail(self.w, self.f.claim(self.w, task), transient=True, reason="again")
        self.assertEqual(self.f.task(self.m, task)["state"], "failed")

    def test_permanent_error_does_not_retry(self):
        task = self.new()
        self.f.fail(
            self.w, self.f.claim(self.w, task), transient=False, reason="invalid schema"
        )
        self.assertEqual(self.f.task(self.m, task)["state"], "failed")
        self.assertEqual(self.count("outbox"), 1)

    def test_total_deadline_wins_over_worker_result(self):
        task = self.new()
        lease = self.f.claim(self.w, task)
        self.adjust(task, "work_deadline", "clock_timestamp()-interval '1 second'")
        self.assertEqual(self.f.complete(self.w, lease, {}), "stale")
        # The normal invariant is lease_until<=work_deadline; set both for sweeper.
        self.adjust(task, "lease_until", "clock_timestamp()-interval '1 second'")
        self.f.sweep()
        self.assertEqual(self.f.task(self.m, task)["state"], "failed")

    def test_completion_transaction_rolls_back_on_exception(self):
        task = self.new()
        lease = self.f.claim(self.w, task)

        def fail(stage):
            if stage == "complete-after-artifact":
                raise RuntimeError("injected")

        self.f.test_hook = fail
        with self.assertRaises(RuntimeError):
            self.f.complete(self.w, lease, {})
        self.assertEqual(self.artifact_count(task), 0)
        self.assertEqual(self.f.task(self.m, task)["state"], "running")

    def test_process_exit_before_commit_leaves_no_artifact(self):
        task = self.new()
        lease = self.f.claim(self.w, task)
        script = Path(__file__).with_name("taskflow_pg_child.py")
        proc = subprocess.run(
            [
                sys.executable,
                str(script),
                "crash",
                self.dsn,
                self.tenant,
                task,
                self.w.actor_id,
                json.dumps(asdict(lease)),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 73, proc.stderr)
        self.assertEqual(self.artifact_count(task), 0)
        self.assertEqual(self.f.complete(self.w, lease, {}), "accepted")

    def test_review_requires_exact_hash_and_independent_identity(self):
        task, digest = self.ready()
        with self.assertRaises(FlowError):
            self.f.review(self.r, task, "wrong", approve=True, reason="checked")
        for identity in [self.w.actor_id, self.m.actor_id]:
            with self.assertRaises(PermissionError):
                self.f.review(
                    Actor(self.tenant, identity, "reviewer"),
                    task,
                    digest,
                    approve=True,
                    reason="self",
                )

    def test_review_replay_cannot_change_reason(self):
        task, digest = self.ready()
        for expected in ["accepted", "duplicate"]:
            self.assertEqual(
                self.f.review(self.r, task, digest, approve=True, reason="checked"),
                expected,
            )
        with self.assertRaises(IdempotencyConflict):
            self.f.review(self.r, task, digest, approve=True, reason="different")

    def test_rejection_and_waiting_do_not_auto_publish(self):
        task, digest = self.ready()
        self.adjust(task, "work_deadline", "clock_timestamp()-interval '1 day'")
        self.f.sweep()
        self.assertEqual(self.f.task(self.m, task)["state"], "review_pending")
        with self.assertRaises(FlowError):
            self.f.begin_publication(self.p, task)
        self.f.review(self.r, task, digest, approve=False, reason="missing evidence")
        with self.assertRaises(FlowError):
            self.f.begin_publication(self.p, task)

    def test_expired_publication_becomes_uncertain_without_resend(self):
        task = self.approved()
        lease = self.f.begin_publication(self.p, task)
        self.adjust(task, "pub_until", "clock_timestamp()-interval '1 second'")
        before = self.count("outbox")
        self.f.sweep()
        self.assertEqual(self.f.task(self.m, task)["state"], "uncertain")
        self.assertEqual(self.count("outbox"), before)
        self.assertEqual(self.f.confirm_publication(self.p, lease, "late"), "stale")
        with self.assertRaises(FlowError):
            self.f.begin_publication(self.p, task)

    def test_verified_not_applied_retry_preserves_key_and_fences_old_ack(self):
        task = self.approved()
        old = self.f.begin_publication(self.p, task)
        self.f.publication_uncertain(self.p, old, "lost ack")
        self.f.resolve_publication(
            self.o,
            task,
            old.request_key,
            applied=False,
            evidence="authoritative absent",
        )
        new = self.f.begin_publication(self.p, task)
        self.assertEqual(new.request_key, old.request_key)
        self.assertNotEqual(new.token, old.token)
        self.assertEqual(self.f.confirm_publication(self.p, old, "old"), "stale")
        self.assertEqual(self.f.confirm_publication(self.p, new, "new"), "accepted")
        self.assertEqual(self.f.confirm_publication(self.p, new, "new"), "duplicate")

    def test_resolution_is_independent_auditable_and_idempotent(self):
        task = self.approved()
        lease = self.f.begin_publication(self.p, task)
        self.f.publication_uncertain(self.p, lease, "unknown")
        with self.assertRaises(PermissionError):
            self.f.resolve_publication(
                Actor(self.tenant, self.p.actor_id, "operator"),
                task,
                lease.request_key,
                applied=True,
                evidence="receipt",
            )
        for expected in ["accepted", "duplicate"]:
            self.assertEqual(
                self.f.resolve_publication(
                    self.o, task, lease.request_key, applied=True, evidence="receipt"
                ),
                expected,
            )
        with self.assertRaises(IdempotencyConflict):
            self.f.resolve_publication(
                self.o, task, lease.request_key, applied=False, evidence="changed"
            )

    def test_outbox_lost_ack_reclaim_rejects_stale_dispatcher(self):
        self.new()
        old = self.f.claim_outbox()
        with self.f.tx() as cur:
            cur.execute(
                "UPDATE audit_flow.outbox SET dispatch_until=clock_timestamp()-interval '1 second' WHERE event_id=%s",
                (old["event_id"],),
            )
        new = self.f.claim_outbox()
        self.assertEqual(new["event_id"], old["event_id"])
        self.assertFalse(self.f.ack_outbox(old))
        self.assertTrue(self.f.ack_outbox(new))

    def test_still_queued_task_is_rearmed_after_broker_delivery(self):
        self.new()
        event = self.f.claim_outbox()
        self.f.ack_outbox(event)
        with self.f.tx() as cur:
            cur.execute(
                "UPDATE audit_flow.outbox SET delivered_at=clock_timestamp()-interval '2 seconds' WHERE event_id=%s",
                (event["event_id"],),
            )
        self.assertEqual(self.f.sweep(rearm_seconds=1)["rearmed"], 1)
        self.assertEqual(self.f.claim_outbox()["event_id"], event["event_id"])

    def test_immutable_records_reject_update_and_delete(self):
        task, _ = self.ready()
        with self.assertRaises(psycopg2.Error):
            with self.f.tx() as cur:
                cur.execute(
                    "UPDATE audit_flow.artifacts SET hash='wrong' WHERE task_id=%s",
                    (task,),
                )
        with self.assertRaises(psycopg2.Error):
            with self.f.tx() as cur:
                cur.execute("DELETE FROM audit_flow.events WHERE task_id=%s", (task,))

    def test_financial_handler_uses_integer_precision(self):
        self.assertEqual(build_control_draft(self.payload)["amount"], "1.250000")
        self.assertEqual(build_control_draft(self.payload)["unit"], "DEMO_CASH")
        with self.assertRaises(ValueError):
            build_control_draft({**self.payload, "evidence_sha256": 42})
        for raw in ["+1", "1.2", str(2**64)]:
            with self.assertRaises(ValueError):
                build_control_draft({**self.payload, "delta_raw": raw})

    def test_bootstrap_and_alembic_revision_upgrade(self):
        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        from sqlalchemy import create_engine

        self.f.migrate()
        self.f.migrate()
        path = (
            Path(__file__).resolve().parents[1]
            / "migrations/versions/015_audit_task_flow.py"
        )
        spec = importlib.util.spec_from_file_location("flow_revision", path)
        revision = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(revision)
        # Preserve the validated test DSN, including password and connection options.
        # Rebuilding a passwordless URL hid this CI failure under local trust auth.
        engine = create_engine(
            "postgresql+psycopg2://", creator=lambda: psycopg2.connect(self.dsn)
        )
        try:
            with engine.begin() as connection:
                with Operations.context(MigrationContext.configure(connection)):
                    revision.upgrade()
            self.assertEqual(revision.down_revision, "014_document_blob_fallback")
        finally:
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
