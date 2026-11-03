"""Local operator CLI; trusted server/operator entry, not a public auth layer."""

import argparse
import json
import os

from app.services.task_flow import Actor, FlowError
from app.taskflow.store import PgTaskFlow


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate")
    s = sub.add_parser("submit")
    s.add_argument("--tenant", required=True)
    s.add_argument("--actor", required=True)
    s.add_argument("--case", required=True)
    s.add_argument("--key", required=True)
    s.add_argument("--input", required=True)
    s.add_argument("--budget", type=int, default=300)
    s.add_argument("--attempts", type=int, default=3)
    for name in ["get", "events", "review"]:
        q = sub.add_parser(name)
        q.add_argument("task_id")
        q.add_argument("--tenant", required=True)
        q.add_argument("--actor", required=True)
        if name == "review":
            q.add_argument("--hash", required=True)
            q.add_argument("--decision", choices=["approve", "reject"], required=True)
            q.add_argument("--reason", required=True)
    sub.add_parser("dispatch")
    sub.add_parser("sweep")
    args = p.parse_args()
    store = PgTaskFlow(os.environ["AUDIT_FLOW_DSN"])
    try:
        if args.command == "migrate":
            result = store.migrate() or {"schema_version": 1}
        elif args.command == "submit":
            with open(args.input) as handle:
                payload = json.load(handle)
            result = store.submit(
                Actor(args.tenant, args.actor, "analyst"),
                args.case,
                "control_draft:v1",
                args.key,
                payload,
                budget_seconds=args.budget,
                max_attempts=args.attempts,
            )
        elif args.command in {"get", "events"}:
            result = getattr(store, "task" if args.command == "get" else "events")(
                Actor(args.tenant, args.actor, "analyst"), args.task_id
            )
        elif args.command == "review":
            result = store.review(
                Actor(args.tenant, args.actor, "reviewer"),
                args.task_id,
                args.hash,
                approve=args.decision == "approve",
                reason=args.reason,
            )
        elif args.command == "dispatch":
            from app.workers.celery_app import celery_app
            from app.taskflow.tasks import dispatch_batch

            result = {"sent": dispatch_batch(celery_app)}
        else:
            result = store.sweep()
        print(json.dumps(result, indent=2, default=str))
    except (FlowError, PermissionError, ValueError) as error:
        p.exit(1, f"error: {error}\n")


if __name__ == "__main__":
    main()
