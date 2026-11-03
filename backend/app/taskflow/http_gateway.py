"""Case-scoped authorization and domain operations in one PostgreSQL transaction."""

from dataclasses import dataclass
import os
import uuid

from fastapi import HTTPException
import psycopg2

from app.services.task_flow import Actor, FlowError, IdempotencyConflict
from app.taskflow.store import PgTaskFlow


@dataclass(frozen=True)
class Scope:
    user_id: uuid.UUID
    case_id: uuid.UUID
    capability: str


class HttpTaskFlow:
    def __init__(self, dsn=None):
        self.dsn = dsn or os.environ["AUDIT_FLOW_DSN"]

    @staticmethod
    def authorize(cur, scope):
        # Case membership is the reviewed application's collaboration boundary.
        # org_id is derived from this locked case, not supplied by request/JWT.
        cur.execute(
            """SELECT c.org_id,c.is_deleted,m.role,u.is_active
          FROM public.cases c JOIN public.case_members m ON m.case_id=c.id
          JOIN public.users u ON u.id=m.user_id
          WHERE c.id=%s AND u.id=%s FOR SHARE OF c,m,u""",
            (str(scope.case_id), str(scope.user_id)),
        )
        row = cur.fetchone()
        if not row or row["is_deleted"]:
            raise HTTPException(404, {"code": "case_not_found"})
        if not row["is_active"]:
            raise HTTPException(
                401,
                {"code": "invalid_access_token"},
                headers={"WWW-Authenticate": "Bearer"},
            )
        allowed = {
            "read": {"lead_lawyer", "associate"},
            "submit": {"lead_lawyer", "associate"},
            "review": {"lead_lawyer"},
        }
        if row["role"] not in allowed[scope.capability]:
            raise HTTPException(403, {"code": "task_flow_forbidden"})
        return Actor(
            str(row["org_id"]),
            str(scope.user_id),
            "reviewer" if scope.capability == "review" else "analyst",
        )

    @staticmethod
    def bound_task(cur, actor, scope, task_id, *, share=False):
        cur.execute(
            "SELECT * FROM audit_flow.tasks WHERE id=%s AND tenant=%s AND case_id=%s"
            + (" FOR SHARE" if share else ""),
            (str(task_id), actor.tenant, str(scope.case_id)),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, {"code": "task_not_found"})
        return row

    def execute(self, scope, action):
        pending = None
        try:
            with PgTaskFlow(self.dsn).tx() as cur:
                actor = self.authorize(cur, scope)
                store = PgTaskFlow(self.dsn, cursor=cur)
                try:
                    result = action(cur, store, actor)
                except IdempotencyConflict:
                    pending = HTTPException(409, {"code": "idempotency_conflict"})
                except PermissionError:
                    pending = HTTPException(
                        403, {"code": "independent_review_required"}
                    )
                except FlowError as error:
                    code = (
                        "artifact_version_conflict"
                        if str(error) == "Review hash mismatch"
                        else "task_state_conflict"
                    )
                    pending = HTTPException(409, {"code": code})
                # Catch domain errors INSIDE the outer transaction so a recorded
                # key-conflict event commits. SQL errors still roll everything back.
            if pending:
                raise pending
            return result
        except psycopg2.Error:
            raise HTTPException(
                503, {"code": "task_store_unavailable"}, headers={"Retry-After": "1"}
            )

    @staticmethod
    def summary(row):
        names = [
            "id",
            "case_id",
            "state",
            "attempt",
            "max_attempts",
            "created_at",
            "next_run",
            "work_deadline",
            "output_hash",
            "reviewed_hash",
            "reviewer_id",
        ]
        result = {name: row[name] for name in names}
        result["error_code"] = "task_failed" if row["state"] == "failed" else None
        return result

    def submit(self, scope, key, body):
        def action(cur, store, actor):
            submitted = store.submit(
                actor,
                str(scope.case_id),
                "control_draft:v1",
                key,
                body.payload.model_dump(mode="json"),
                budget_seconds=body.budget_seconds,
                max_attempts=body.max_attempts,
            )
            row = self.bound_task(cur, actor, scope, submitted["task_id"])
            return {**self.summary(row), "reused": submitted["reused"]}

        return self.execute(scope, action)

    def detail(self, scope, task_id):
        def action(cur, store, actor):
            # A short shared task lock keeps state/hash and the artifact from
            # straddling a concurrent worker completion under READ COMMITTED.
            row = self.bound_task(cur, actor, scope, task_id, share=True)
            cur.execute(
                "SELECT hash,body,produced_at FROM audit_flow.artifacts WHERE task_id=%s",
                (str(task_id),),
            )
            artifact = cur.fetchone()
            return {
                **self.summary(row),
                "artifact": dict(artifact) if artifact else None,
            }

        return self.execute(scope, action)

    def listing(self, scope, limit, after):
        def action(cur, store, actor):
            params = [actor.tenant, str(scope.case_id)]
            extra = ""
            if after:
                anchor = self.bound_task(cur, actor, scope, after)
                extra = " AND (created_at,id)>(%s,%s)"
                params.extend([anchor["created_at"], str(after)])
            cur.execute(
                "SELECT * FROM audit_flow.tasks WHERE tenant=%s AND case_id=%s"
                + extra
                + " ORDER BY created_at,id LIMIT %s",
                (*params, limit + 1),
            )
            rows = cur.fetchall()
            more = len(rows) > limit
            return {
                "items": [self.summary(r) for r in rows[:limit]],
                "next_cursor": rows[limit - 1]["id"] if more else None,
            }

        return self.execute(scope, action)

    def history(self, scope, task_id, limit, after):
        def action(cur, store, actor):
            self.bound_task(cur, actor, scope, task_id)
            cur.execute(
                "SELECT sequence,actor,kind,body,recorded_at FROM audit_flow.events WHERE task_id=%s AND sequence>%s ORDER BY sequence LIMIT %s",
                (str(task_id), after, limit + 1),
            )
            rows = cur.fetchall()
            more = len(rows) > limit
            items = []
            for r in rows[:limit]:
                keys = (
                    {"hash", "approve", "reason"}
                    if r["kind"] == "reviewed"
                    else {"hash", "attempt", "input_hash"}
                )
                try:
                    identity = str(uuid.UUID(r["actor"]))
                except (ValueError, AttributeError):
                    identity = "system"
                items.append(
                    {
                        "sequence": r["sequence"],
                        "actor_id": identity,
                        "kind": r["kind"],
                        "body": {k: v for k, v in r["body"].items() if k in keys},
                        "recorded_at": r["recorded_at"],
                    }
                )
            return {
                "items": items,
                "next_cursor": rows[limit - 1]["sequence"] if more else None,
            }

        return self.execute(scope, action)

    def review(self, scope, task_id, body):
        def action(cur, store, actor):
            self.bound_task(cur, actor, scope, task_id)
            outcome = store.review(
                actor,
                str(task_id),
                body.artifact_hash,
                approve=body.decision == "approve",
                reason=body.reason,
            )
            return {
                "outcome": outcome,
                "task": self.summary(self.bound_task(cur, actor, scope, task_id)),
            }

        return self.execute(scope, action)
