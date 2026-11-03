"""Register a real Celery worker and periodic durable-outbox recovery tasks."""

import logging
import os
import re

from billiard.exceptions import SoftTimeLimitExceeded

from app.services.task_flow import Actor, FlowError
from app.taskflow.store import PgTaskFlow

logger = logging.getLogger(__name__)
COMPUTE = "app.taskflow.compute"
DISPATCH = "app.taskflow.dispatch"
SWEEP = "app.taskflow.sweep"
QUEUE = "audit_flow"
MAINTENANCE_QUEUE = "audit_flow_maintenance"


def repository():
    # Explicit DSN avoids importing the application's async engine or providers.
    return PgTaskFlow(os.environ["AUDIT_FLOW_DSN"])


def build_control_draft(payload):
    """A deterministic synthetic business handler, not an LLM or audit opinion."""
    digest = payload.get("evidence_sha256") if isinstance(payload, dict) else None
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Evidence fingerprint required")
    raw = payload.get("delta_raw")
    decimals = payload.get("decimals")
    if (
        not isinstance(raw, str)
        or not re.fullmatch(r"[0-9]{1,20}", raw)
        or int(raw) > 2**64 - 1
    ):
        raise ValueError("Expected u64 ASCII integer string")
    if type(decimals) is not int or not 0 <= decimals <= 18:
        raise ValueError("Unsupported decimals")
    scale = 10**decimals
    amount = (
        str(int(raw))
        if decimals == 0
        else f"{int(raw)//scale}.{int(raw)%scale:0{decimals}d}"
    )
    return {
        "title": "Synthetic daily reconciliation draft",
        "evidence_sha256": payload["evidence_sha256"],
        "amount": amount,
        "unit": "DEMO_CASH",
        "delta_raw": raw,
        "decimals": decimals,
        "conclusion": "Reviewer must check underlying evidence before archive",
    }


def dispatch_batch(app, *, limit=25, test_hook=None):
    store = repository()
    sent = 0
    for _ in range(limit):
        event = store.claim_outbox(
            lease_seconds=int(os.environ.get("AUDIT_FLOW_DISPATCH_LEASE", "10"))
        )
        if not event:
            break
        # Network work occurs after claim_outbox's transaction has committed.
        app.send_task(
            COMPUTE,
            args=[event["tenant"], event["task_id"]],
            task_id=event["event_id"],
            queue=QUEUE,
            retry=False,
        )
        if test_hook:
            test_hook("after-broker-before-ack")
        store.ack_outbox(event)
        sent += 1
    return sent


def register_tasks(app):
    if COMPUTE in app.tasks:
        return

    @app.task(
        name=COMPUTE,
        bind=True,
        acks_late=True,
        reject_on_worker_lost=True,
        ignore_result=True,
        soft_time_limit=8,
        time_limit=10,
    )
    def compute(self, tenant, task_id):
        store = repository()
        worker = Actor(tenant, f"{self.request.hostname}:{os.getpid()}", "worker")
        lease = store.claim(
            worker,
            task_id,
            lease_seconds=int(os.environ.get("AUDIT_FLOW_WORK_LEASE", "20")),
        )
        if lease is None:
            return {"outcome": "not_claimed"}
        try:
            task = store.task(worker, task_id)
            payload = task["input_json"]
            if task["operation"] != "control_draft:v1":
                raise ValueError("Unsupported operation")
            mode = payload.get("fixture_mode") if isinstance(payload, dict) else None
            if mode and os.environ.get("AUDIT_FLOW_DEMO") != "1":
                raise ValueError("Synthetic fault injection is disabled")
            if mode == "crash_once" and lease.attempt == 1:
                os._exit(73)  # Dedicated demo prefork child only; never main process.
            if mode == "transient_once" and lease.attempt == 1:
                store.fail(
                    worker,
                    lease,
                    transient=True,
                    reason="synthetic temporary read failure",
                )
                return {"outcome": "retry_scheduled"}
            if mode not in {None, "crash_once", "transient_once"}:
                raise ValueError("Unknown synthetic mode")
            output = build_control_draft(payload)
            return {"outcome": store.complete(worker, lease, output)}
        except SoftTimeLimitExceeded:
            store.fail(worker, lease, transient=True, reason="compute soft time limit")
            return {"outcome": "soft_timeout"}
        except (ValueError, FlowError):
            store.fail(worker, lease, transient=False, reason="invalid compute input")
            return {"outcome": "failed"}
        # Unexpected failures propagate to Celery. If the DB is unavailable or
        # the process dies, the DB lease/sweeper remains the recovery authority.
        # No self.retry(): business retry has exactly one owner, the DB outbox.

    @app.task(name=DISPATCH, ignore_result=True)
    def dispatch():
        return dispatch_batch(app)

    @app.task(name=SWEEP, ignore_result=True)
    def sweep():
        return repository().sweep(
            rearm_seconds=int(os.environ.get("AUDIT_FLOW_REARM_SECONDS", "20"))
        )

    app.conf.task_routes = {
        **(app.conf.task_routes or {}),
        COMPUTE: {"queue": QUEUE},
        DISPATCH: {"queue": MAINTENANCE_QUEUE},
        SWEEP: {"queue": MAINTENANCE_QUEUE},
    }
    app.conf.beat_schedule = {
        **(app.conf.beat_schedule or {}),
        "audit-flow-dispatch": {
            "task": DISPATCH,
            "schedule": 1.0,
            "options": {"queue": MAINTENANCE_QUEUE, "expires": 5},
        },
        "audit-flow-sweep": {
            "task": SWEEP,
            "schedule": 2.0,
            "options": {"queue": MAINTENANCE_QUEUE, "expires": 5},
        },
    }
