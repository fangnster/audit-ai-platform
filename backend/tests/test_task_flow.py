from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/services"))
from task_flow import Actor, FlowError, IdempotencyConflict, TaskFlow, fingerprint


class Clock:
    value = 100

    def __call__(self):
        return self.value


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="audit-task-flow-")
        self.path = Path(self.tmp.name) / "flow.sqlite"
        self.clock = Clock()
        self.f = TaskFlow(self.path, clock=self.clock)
        self.m = Actor("bank-a", "maker", "analyst")
        self.w = Actor("bank-a", "worker-1", "worker")
        self.r = Actor("bank-a", "reviewer", "reviewer")
        self.p = Actor("bank-a", "publisher", "publisher")
        self.o = Actor("bank-a", "operator", "operator")
        self.d = Actor("bank-a", "dispatcher", "dispatcher")
        self.payload = {
            "evidence_hash": fingerprint("synthetic evidence"),
            "policy_version": "p1",
            "template_version": "v1",
        }

    def tearDown(self):
        self.f.close()
        self.tmp.cleanup()

    def new(self, **kwargs):
        return self.f.submit(
            self.m, "daily-control", "draft-report", "request-1", self.payload, **kwargs
        )["task_id"]

    def ready(self):
        task = self.new()
        lease = self.f.claim(self.w, task)
        self.assertIsNotNone(lease)
        self.assertEqual(
            self.f.complete(self.w, lease, {"draft": "review me"}), "accepted"
        )
        return task, self.f.task(self.m, task)["output_hash"]

    def approved(self):
        task, digest = self.ready()
        self.f.review(
            self.r, task, digest, approve=True, reason="Evidence and wording checked"
        )
        return task

    def count(self, table):
        return self.f.db.execute(f"SELECT COUNT(*) FROM tf_{table}").fetchone()[0]

    def test_duplicate_submit_creates_one_task_and_outbox(self):
        task = self.new()
        self.assertEqual(self.new(), task)
        self.assertEqual(self.count("tasks"), 1)
        self.assertEqual(self.count("outbox"), 1)

    def test_key_conflict_is_retained_and_does_not_replace_input(self):
        task = self.new()
        before = self.f.task(self.m, task)["input_hash"]
        with self.assertRaises(IdempotencyConflict):
            self.f.submit(
                self.m,
                "daily-control",
                "draft-report",
                "request-1",
                {"different": True},
            )
        self.assertEqual(self.f.task(self.m, task)["input_hash"], before)
        self.assertTrue(
            any(e["kind"] == "submit_conflict" for e in self.f.events(self.m, task))
        )

    def test_budget_policy_cannot_silently_change_on_duplicate(self):
        self.new()
        with self.assertRaises(IdempotencyConflict):
            self.new(max_attempts=1)

    def test_tenant_namespace_and_cross_tenant_visibility(self):
        one = self.new()
        other = Actor("bank-b", "maker", "analyst")
        two = self.f.submit(
            other, "daily-control", "draft-report", "request-1", self.payload
        )["task_id"]
        self.assertNotEqual(one, two)
        with self.assertRaises(FlowError):
            self.f.task(other, one)

    def test_duplicate_delivery_cannot_claim_twice(self):
        task = self.new()
        self.assertIsNotNone(self.f.claim(self.w, task))
        self.assertIsNone(self.f.claim(self.w, task))

    def test_heartbeat_cannot_revive_an_expired_lease(self):
        lease = self.f.claim(self.w, self.new(), lease_seconds=5)
        self.clock.value = 104
        self.assertTrue(self.f.heartbeat(self.w, lease, lease_seconds=5))
        self.clock.value = 109
        self.assertFalse(self.f.heartbeat(self.w, lease))
        self.assertEqual(self.f.complete(self.w, lease, {}), "stale")

    def test_transient_retry_obeys_backoff_and_attempt_budget(self):
        task = self.new(max_attempts=2)
        lease = self.f.claim(self.w, task)
        self.f.fail(
            self.w, lease, transient=True, reason="temporary dependency failure"
        )
        self.assertIsNone(self.f.claim(self.w, task))
        self.clock.value = 101
        lease = self.f.claim(self.w, task)
        self.f.fail(self.w, lease, transient=True, reason="still unavailable")
        self.assertEqual(self.f.task(self.m, task)["state"], "failed")

    def test_permanent_error_is_not_retried(self):
        task = self.new()
        lease = self.f.claim(self.w, task)
        self.f.fail(self.w, lease, transient=False, reason="Invalid document schema")
        self.assertEqual(self.f.task(self.m, task)["state"], "failed")
        self.assertEqual(self.count("outbox"), 1)

    def test_total_work_deadline_is_enforced_at_completion(self):
        task = self.new(budget_seconds=3)
        lease = self.f.claim(self.w, task, lease_seconds=20)
        self.clock.value = 103
        self.assertEqual(self.f.complete(self.w, lease, {}), "stale")
        self.f.sweep(self.o)
        self.assertEqual(self.f.task(self.m, task)["state"], "failed")

    def test_expired_old_worker_cannot_overwrite_new_worker(self):
        task = self.new()
        old = self.f.claim(self.w, task, lease_seconds=5)
        self.clock.value = 105
        self.f.sweep(self.o)
        self.clock.value = 106
        worker2 = Actor("bank-a", "worker-2", "worker")
        new = self.f.claim(worker2, task)
        self.assertEqual(self.f.complete(self.w, old, {"draft": "old"}), "stale")
        self.assertEqual(self.f.complete(worker2, new, {"draft": "new"}), "accepted")
        self.assertEqual(
            self.f.task(self.m, task)["output_hash"], fingerprint({"draft": "new"})
        )

    def test_completion_ack_loss_replays_one_artifact(self):
        task = self.new()
        lease = self.f.claim(self.w, task)
        body = {"draft": "one"}
        self.assertEqual(self.f.complete(self.w, lease, body), "accepted")
        self.assertEqual(self.f.complete(self.w, lease, body), "duplicate")
        self.assertEqual(self.count("artifacts"), 1)

    def test_changed_completion_cannot_replace_accepted_artifact(self):
        task = self.new()
        lease = self.f.claim(self.w, task)
        self.f.complete(self.w, lease, {"draft": "first"})
        self.assertEqual(
            self.f.complete(self.w, lease, {"draft": "changed"}), "conflict"
        )
        self.assertEqual(
            self.f.task(self.m, task)["output_hash"], fingerprint({"draft": "first"})
        )

    def test_output_requires_explicit_review_before_publication(self):
        task, digest = self.ready()
        self.assertEqual(self.f.task(self.m, task)["state"], "review_pending")
        with self.assertRaises(FlowError):
            self.f.begin_publication(self.p, task)
        self.f.review(self.r, task, digest, approve=True, reason="checked")
        self.assertEqual(self.f.task(self.m, task)["reviewed_hash"], digest)

    def test_wrong_hash_and_producer_self_review_are_rejected(self):
        task, digest = self.ready()
        with self.assertRaises(FlowError):
            self.f.review(self.r, task, "wrong", approve=True, reason="checked")
        with self.assertRaises(PermissionError):
            self.f.review(
                Actor("bank-a", "worker-1", "reviewer"),
                task,
                digest,
                approve=True,
                reason="self",
            )

    def test_submitter_cannot_be_own_reviewer(self):
        task, digest = self.ready()
        with self.assertRaises(PermissionError):
            self.f.review(
                Actor("bank-a", "maker", "reviewer"),
                task,
                digest,
                approve=True,
                reason="self",
            )

    def test_review_replay_is_idempotent_but_cannot_rewrite_reason(self):
        task, digest = self.ready()
        for expected in ["accepted", "duplicate"]:
            self.assertEqual(
                self.f.review(self.r, task, digest, approve=True, reason="checked"),
                expected,
            )
        with self.assertRaises(IdempotencyConflict):
            self.f.review(self.r, task, digest, approve=True, reason="changed reason")
        self.assertEqual(
            sum(e["kind"] == "reviewed" for e in self.f.events(self.m, task)), 1
        )

    def test_resolution_ack_loss_is_idempotent_and_cannot_rewrite_evidence(self):
        task = self.approved()
        lease = self.f.begin_publication(self.p, task)
        self.f.publication_uncertain(self.p, lease, "unknown")
        for expected in ["accepted", "duplicate"]:
            self.assertEqual(
                self.f.resolve_publication(
                    self.o, task, lease.request_key, applied=True, evidence="receipt-1"
                ),
                expected,
            )
        with self.assertRaises(IdempotencyConflict):
            self.f.resolve_publication(
                self.o, task, lease.request_key, applied=False, evidence="changed"
            )

    def test_publisher_cannot_verify_own_uncertain_write(self):
        task = self.approved()
        lease = self.f.begin_publication(self.p, task)
        self.f.publication_uncertain(self.p, lease, "unknown")
        with self.assertRaises(PermissionError):
            self.f.resolve_publication(
                Actor("bank-a", self.p.actor_id, "operator"),
                task,
                lease.request_key,
                applied=True,
                evidence="receipt",
            )

    def test_rejected_output_cannot_publish(self):
        task, digest = self.ready()
        self.f.review(self.r, task, digest, approve=False, reason="Missing evidence")
        with self.assertRaises(FlowError):
            self.f.begin_publication(self.p, task)

    def test_queue_budget_expiry_and_review_wait_are_different(self):
        task = self.new(budget_seconds=1)
        self.clock.value = 101
        self.f.sweep(self.o)
        self.assertEqual(self.f.task(self.m, task)["state"], "failed")
        other = self.f.submit(
            self.m, "daily-control", "draft-report", "request-2", self.payload
        )["task_id"]
        lease = self.f.claim(self.w, other)
        self.f.complete(self.w, lease, {})
        self.clock.value = 5000
        self.f.sweep(self.o)
        self.assertEqual(self.f.task(self.m, other)["state"], "review_pending")

    def test_outbox_ack_loss_can_redeliver_without_second_claim(self):
        task = self.new()
        first = self.f.outbox_due(self.d)
        self.assertEqual(first, self.f.outbox_due(self.d))
        lease = self.f.claim(self.w, task)
        self.assertIsNotNone(lease)
        self.assertIsNone(self.f.claim(self.w, task))
        self.f.acknowledge_outbox(self.d, first[0]["event_id"])
        self.assertEqual(self.f.outbox_due(self.d), [])

    def test_publication_intent_is_persisted_before_external_call(self):
        task = self.approved()
        lease = self.f.begin_publication(self.p, task)
        self.assertEqual(self.f.task(self.m, task)["pub_key"], lease.request_key)
        with self.assertRaises(FlowError):
            self.f.begin_publication(self.p, task)

    def test_publication_timeout_never_schedules_automatic_resend(self):
        task = self.approved()
        self.f.begin_publication(self.p, task, timeout_seconds=5)
        before = self.count("outbox")
        self.clock.value = 105
        self.f.sweep(self.o)
        self.assertEqual(self.f.task(self.m, task)["state"], "uncertain")
        self.assertEqual(self.count("outbox"), before)
        with self.assertRaises(FlowError):
            self.f.begin_publication(self.p, task)

    def test_external_effect_with_lost_ack_is_resolved_without_resend(self):
        task = self.approved()
        lease = self.f.begin_publication(self.p, task)
        fake_external = {lease.request_key: "archive-receipt-1"}
        self.f.publication_uncertain(
            self.p, lease, "write accepted but acknowledgement lost"
        )
        self.f.resolve_publication(
            self.o,
            task,
            lease.request_key,
            applied=True,
            evidence=fake_external[lease.request_key],
        )
        self.assertEqual(self.f.task(self.m, task)["state"], "completed")
        self.assertEqual(len(fake_external), 1)

    def test_verified_not_applied_allows_same_request_key_and_new_lease(self):
        task = self.approved()
        old = self.f.begin_publication(self.p, task)
        self.f.publication_uncertain(self.p, old, "unknown")
        self.f.resolve_publication(
            self.o,
            task,
            old.request_key,
            applied=False,
            evidence="External query: not found",
        )
        new = self.f.begin_publication(self.p, task)
        self.assertEqual(old.request_key, new.request_key)
        self.assertNotEqual(old.token, new.token)
        self.assertEqual(self.f.confirm_publication(self.p, old, "late-ack"), "stale")
        self.assertEqual(
            self.f.confirm_publication(self.p, new, "current-ack"), "accepted"
        )

    def test_uncertainty_resolution_requires_role_and_evidence(self):
        task = self.approved()
        lease = self.f.begin_publication(self.p, task)
        self.f.publication_uncertain(self.p, lease, "unknown")
        with self.assertRaises(PermissionError):
            self.f.resolve_publication(
                self.p, task, lease.request_key, applied=True, evidence="x"
            )
        with self.assertRaises(FlowError):
            self.f.resolve_publication(
                self.o, task, lease.request_key, applied=True, evidence=""
            )

    def test_late_ack_without_sweep_cannot_mark_completed(self):
        task = self.approved()
        lease = self.f.begin_publication(self.p, task, timeout_seconds=1)
        self.clock.value = 101
        self.assertEqual(self.f.confirm_publication(self.p, lease, "late"), "stale")
        self.assertEqual(self.f.task(self.m, task)["state"], "uncertain")

    def test_successful_publication_ack_replay_is_idempotent(self):
        task = self.approved()
        lease = self.f.begin_publication(self.p, task)
        self.assertEqual(self.f.confirm_publication(self.p, lease, "ack"), "accepted")
        self.assertEqual(self.f.confirm_publication(self.p, lease, "ack"), "duplicate")

    def test_task_and_outbox_creation_are_atomic(self):
        def fail(stage):
            if stage == "submit-after-task":
                raise RuntimeError("injected")

        self.f.test_hook = fail
        with self.assertRaises(RuntimeError):
            self.new()
        self.assertEqual(self.count("tasks"), 0)
        self.assertEqual(self.count("outbox"), 0)
        self.f.test_hook = None
        self.new()
        self.assertEqual(self.count("outbox"), 1)

    def test_artifact_failure_rolls_back_state_and_dedup_record(self):
        task = self.new()
        lease = self.f.claim(self.w, task)

        def fail(stage):
            if stage == "complete-after-artifact":
                raise RuntimeError("injected")

        self.f.test_hook = fail
        with self.assertRaises(RuntimeError):
            self.f.complete(self.w, lease, {})
        self.assertEqual(self.count("artifacts"), 0)
        self.assertEqual(self.f.task(self.m, task)["state"], "running")
        self.f.test_hook = None
        self.assertEqual(self.f.complete(self.w, lease, {}), "accepted")

    def test_restart_preserves_idempotency_and_review(self):
        task = self.approved()
        before = self.f.task(self.m, task)
        self.f.close()
        self.f = TaskFlow(self.path, clock=self.clock)
        self.assertEqual(self.new(), task)
        self.assertEqual(self.f.task(self.m, task), before)

    def test_two_independent_worker_processes_claim_once(self):
        task = self.new()
        self.f.close()
        script = Path(__file__).with_name("task_flow_child.py")
        procs = [
            subprocess.Popen(
                [
                    sys.executable,
                    str(script),
                    "claim",
                    str(self.path),
                    task,
                    worker,
                    "{}",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for worker in ["worker-1", "worker-2"]
        ]
        rows = []
        for p in procs:
            out, err = p.communicate(timeout=10)
            self.assertEqual(p.returncode, 0, err)
            rows.append(json.loads(out)["claim"])
        self.f = TaskFlow(self.path, clock=self.clock)
        self.assertEqual(sum(x is not None for x in rows), 1)

    def test_process_crash_during_completion_leaves_no_partial_artifact(self):
        task = self.new()
        lease = self.f.claim(self.w, task)
        self.f.close()
        script = Path(__file__).with_name("task_flow_child.py")
        p = subprocess.run(
            [
                sys.executable,
                str(script),
                "crash",
                str(self.path),
                task,
                "worker-1",
                json.dumps(asdict(lease)),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.f = TaskFlow(self.path, clock=self.clock)
        self.assertEqual(p.returncode, 73, p.stderr)
        self.assertEqual(self.count("artifacts"), 0)
        self.assertEqual(self.f.task(self.m, task)["state"], "running")
        self.assertEqual(self.f.complete(self.w, lease, {"draft": "retry"}), "accepted")

    def test_nonfinite_payloads_are_rejected_without_tasks(self):
        with self.assertRaises(FlowError):
            self.f.submit(self.m, "c", "draft", "k", {"value": float("nan")})
        self.assertEqual(self.count("tasks"), 0)

    def test_audit_and_artifact_are_immutable(self):
        self.ready()
        with self.assertRaises(sqlite3.IntegrityError):
            self.f.db.execute("UPDATE tf_artifacts SET body='changed'")
        with self.assertRaises(sqlite3.IntegrityError):
            self.f.db.execute("DELETE FROM tf_events")


if __name__ == "__main__":
    unittest.main()
