import json
import os
from pathlib import Path
import sys
from dataclasses import asdict

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/services"))
from task_flow import Actor, TaskFlow, WorkLease

mode, path, task_id, identity, payload = sys.argv[1:]


def hook(stage):
    if mode == "crash" and stage == "complete-after-artifact":
        os._exit(73)


flow = TaskFlow(path, clock=lambda: 100, test_hook=hook)
try:
    actor = Actor("bank-a", identity, "worker")
    if mode == "claim":
        lease = flow.claim(actor, task_id)
        print(json.dumps({"claim": asdict(lease) if lease else None}))
    else:
        print(
            flow.complete(
                actor,
                WorkLease(**json.loads(payload)),
                {"draft": "uncommitted child output"},
            )
        )
finally:
    flow.close()
