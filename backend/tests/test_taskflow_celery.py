"""Live integration tests: actual Redis broker, prefork workers and Celery Beat."""

import os
import time
import unittest
import uuid

import redis

from app.services.task_flow import Actor, FlowError, fingerprint
from app.taskflow.store import PgTaskFlow
from app.taskflow.tasks import COMPUTE, QUEUE, MAINTENANCE_QUEUE, dispatch_batch
from app.workers.celery_app import celery_app


class CeleryTests(unittest.TestCase):
    def setUp(self):
        self.f = PgTaskFlow(os.environ["AUDIT_FLOW_DSN"])
        self.tenant = "celery-test-" + uuid.uuid4().hex
        self.m = Actor(self.tenant, "maker", "analyst")
        self.r = Actor(self.tenant, "reviewer", "reviewer")
        self.payload = {
            "evidence_sha256": fingerprint("synthetic source"),
            "delta_raw": "1250000",
            "decimals": 6,
            "policy_version": "p1",
        }

    def tearDown(self):
        with self.f.tx() as cur:
            cur.execute(
                "UPDATE audit_flow.tasks SET state='failed' WHERE tenant=%s",
                (self.tenant,),
            )

    def submit(self, **changes):
        return self.f.submit(
            self.m,
            "daily",
            "control_draft:v1",
            "request-1",
            {**self.payload, **changes},
        )["task_id"]

    def wait_state(self, task, state, timeout=25):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            row = self.f.task(self.m, task)
            if row["state"] == state:
                return row
            time.sleep(0.1)
        self.fail(f"Expected {state}, got {row['state']}")

    def count_artifacts(self, task):
        with self.f.tx() as cur:
            cur.execute(
                "SELECT count(*) AS n FROM audit_flow.artifacts WHERE task_id=%s",
                (task,),
            )
            return cur.fetchone()["n"]

    def consumers(self, action):
        for queue in [QUEUE, MAINTENANCE_QUEUE]:
            response = getattr(celery_app.control, action)(queue, reply=True, timeout=2)
            self.assertTrue(response, f"No worker reply for {action}")

    def test_actual_app_registration_and_beat_delivery(self):
        self.assertFalse(celery_app.conf.task_always_eager)
        self.assertIn(COMPUTE, celery_app.tasks)
        self.assertTrue(celery_app.tasks[COMPUTE].acks_late)
        task = self.submit()
        row = self.wait_state(task, "review_pending")
        self.assertEqual(row["attempt"], 1)
        self.assertEqual(self.count_artifacts(task), 1)
        with self.f.tx() as cur:
            cur.execute(
                "SELECT body FROM audit_flow.artifacts WHERE task_id=%s", (task,)
            )
            self.assertEqual(cur.fetchone()["body"]["amount"], "1.250000")

    def test_duplicate_broker_messages_do_not_duplicate_output(self):
        task = self.submit()
        for _ in range(5):
            celery_app.send_task(
                COMPUTE,
                args=[self.tenant, task],
                task_id="same-celery-id-" + task,
                queue=QUEUE,
                retry=False,
            )
        row = self.wait_state(task, "review_pending")
        self.assertEqual(row["attempt"], 1)
        self.assertEqual(self.count_artifacts(task), 1)

    def test_transient_business_retry_is_owned_by_database_outbox(self):
        task = self.submit(fixture_mode="transient_once")
        row = self.wait_state(task, "review_pending")
        self.assertEqual(row["attempt"], 2)
        self.assertEqual(self.count_artifacts(task), 1)
        self.assertIn(
            "retry_scheduled", [e["kind"] for e in self.f.events(self.m, task)]
        )

    def test_prefork_child_exit_recovers_after_lease_expiry(self):
        task = self.submit(fixture_mode="crash_once")
        row = self.wait_state(task, "review_pending")
        self.assertEqual(row["attempt"], 2)
        self.assertEqual(self.count_artifacts(task), 1)
        self.assertIn(
            "retry_scheduled", [e["kind"] for e in self.f.events(self.m, task)]
        )

    def test_invalid_input_fails_without_business_retry(self):
        task = self.submit(delta_raw="+1")
        row = self.wait_state(task, "failed")
        self.assertEqual(row["attempt"], 1)
        self.assertEqual(self.count_artifacts(task), 0)

    def test_publish_then_dispatch_ack_loss_can_redeliver_safely(self):
        self.consumers("cancel_consumer")
        try:
            time.sleep(0.25)  # Let any already running maintenance call finish.
            task = self.submit()

            def lost_ack(stage):
                raise RuntimeError("simulated dispatcher crash after publish")

            with self.assertRaises(RuntimeError):
                dispatch_batch(celery_app, limit=1, test_hook=lost_ack)
            client = redis.Redis.from_url(os.environ["CELERY_BROKER_URL"])
            self.assertGreaterEqual(client.llen(QUEUE), 1)
            time.sleep(2.1)  # Real dispatch lease expiry; not a virtual clock.
            self.assertEqual(dispatch_batch(celery_app, limit=1), 1)
            self.assertGreaterEqual(client.llen(QUEUE), 2)
        finally:
            self.consumers("add_consumer")
        row = self.wait_state(task, "review_pending")
        self.assertEqual(row["attempt"], 1)
        self.assertEqual(self.count_artifacts(task), 1)

    def test_missing_broker_queue_is_recovered_from_still_ready_task(self):
        self.consumers("cancel_consumer")
        try:
            time.sleep(0.25)
            task = self.submit()
            self.assertEqual(dispatch_batch(celery_app, limit=1), 1)
            client = redis.Redis.from_url(os.environ["CELERY_BROKER_URL"])
            self.assertGreaterEqual(client.llen(QUEUE), 1)
            client.delete(QUEUE)  # Only this lab's private Redis instance.
            self.assertEqual(client.llen(QUEUE), 0)
            time.sleep(2.1)
            self.assertGreaterEqual(self.f.sweep(rearm_seconds=2)["rearmed"], 1)
            self.assertEqual(dispatch_batch(celery_app, limit=1), 1)
        finally:
            self.consumers("add_consumer")
        self.assertEqual(self.wait_state(task, "review_pending")["attempt"], 1)

    def test_worker_output_still_requires_exact_content_review(self):
        task = self.submit()
        row = self.wait_state(task, "review_pending")
        publisher = Actor(self.tenant, "publisher", "publisher")
        with self.assertRaises(FlowError):
            self.f.begin_publication(publisher, task)
        self.f.review(
            self.r,
            task,
            row["output_hash"],
            approve=True,
            reason="synthetic evidence checked",
        )
        lease = self.f.begin_publication(publisher, task)
        self.f.publication_uncertain(publisher, lease, "simulated external lost ack")
        self.f.resolve_publication(
            Actor(self.tenant, "operator", "operator"),
            task,
            lease.request_key,
            applied=True,
            evidence="synthetic verified receipt",
        )
        self.assertEqual(self.f.task(self.m, task)["state"], "completed")


if __name__ == "__main__":
    unittest.main()
