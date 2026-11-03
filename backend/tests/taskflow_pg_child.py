"""Independent process helpers for PostgreSQL claim and transaction crash tests."""

from dataclasses import asdict
import json
import os
import sys

from app.services.task_flow import Actor, WorkLease
from app.taskflow.store import PgTaskFlow

mode, dsn, tenant, task, worker, data = sys.argv[1:]


def hook(stage):
    if mode == "crash" and stage == "complete-after-artifact":
        os._exit(73)


store = PgTaskFlow(dsn, test_hook=hook)
actor = Actor(tenant, worker, "worker")
if mode == "claim":
    lease = store.claim(actor, task)
    print(json.dumps({"lease": asdict(lease) if lease else None}))
else:
    store.complete(
        actor, WorkLease(**json.loads(data)), {"draft": "crash-before-commit"}
    )
