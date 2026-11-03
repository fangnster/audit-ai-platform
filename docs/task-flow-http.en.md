# Case-scoped HTTP task queries and independent review

This AI-assisted candidate connects the PostgreSQL/Celery task flow to AuditAI's **existing `app.main:app`**, registration/login, current-user dependency, case records and member-management endpoints. The compute handler remains synthetic. There is no model or external archive call and no new frontend.

Enable `AUDIT_FLOW_ENABLED=1` and configure the same PostgreSQL database for `DATABASE_URL` (async API) and `AUDIT_FLOW_DSN` (task repository). Apply Alembic migrations through `016_case_member_identity`. Use `backend/requirements-taskflow-http-lock.txt` for the tested HTTP/task subset. The course package supplies the controller and native source bootstrap; the complete backend's optional document/model dependencies are outside this subset.

## HTTP contract

All task endpoints are under `/api/v1/cases/{case_id}/task-flow` and require an access JWT from the existing login endpoint.

| Method/path | Result |
|---|---|
| POST base path + Idempotency-Key header | 202 new task, 200 identical replay, 409 changed input |
| GET base path | Bounded case-scoped keyset page (`limit`, `after` task UUID) |
| GET /{task_id} | State plus immutable artifact body/hash when present |
| GET /{task_id}/events | Bounded monotonic event page (`limit`, `after` sequence) |
| POST /{task_id}/reviews | Exact artifact hash, approve/reject and reason |

The input body has a strictly validated `payload`, optional work budget and attempt budget. The payload accepts an evidence SHA256, an ASCII u64 integer string, decimals 0–18, and policy/template/model-config versions. Tenant, actor, operation and fixture fault modes cannot be supplied by the HTTP client. The server fixes the operation to the synthetic `control_draft:v1` handler. A replay must preserve its request key and normalized input.

Review input is `{artifact_hash, decision, reason}`. It accepts no actor/role fields. Output DTOs whitelist fields and do not return execution tokens, raw inputs, dispatch tokens or worker host/PID identities. Task responses and controlled errors use `Cache-Control: no-store`; invalid body values are not echoed in validation errors. OpenAPI exposes typed task/artifact/page/review models.

Error contract: 401 invalid/missing/expired/non-access token; 403 a known member lacks the capability or attempts self-review; 404 case/task inaccessible or absent; 409 input/version/state conflict; 422 invalid request; 503 task/identity storage unavailable. A new task's Location header points to its query endpoint. Approval ends at `approved`, not automatic external publication.

## Permission model

The reviewed application explicitly treats organization records as compatibility shells and uses case membership for collaboration. This integration follows that existing meaning. It derives tenant from the authorized case's org_id and scopes every task lookup by **task ID, tenant and case ID**; it does not trust added JWT tenant/role claims or require a collaborator to join the creator's personal workspace.

| Existing CaseMember role | Read/submit | Review |
|---|---|---|
| lead_lawyer | yes | yes, independently |
| associate | yes | no |
| client | no | no |

These are the legacy role names, not evidence of a professional qualification. A system-admin flag does not implicitly grant case access. Submission and production identities remain ineligible to review their own output.

Current-user authentication now rejects refresh tokens, missing expiry/sub, malformed UUID subjects and inactive users with controlled 401 responses. python-jose is pinned to 3.5.0 in the main requirement and HTTP lock. Existing login still issues the access/refresh pair; no second token system was introduced.

Only the actual case owner (`lead_lawyer_id`) can add/remove members. Merely being an associate, client or another lead-role collaborator cannot grant roles. The owner cannot remove themselves. Revision 016 enforces one row per case/user; it refuses existing duplicates for manual resolution instead of silently choosing a role. This closes the old member-management path that would otherwise let a low-privilege member assign a review role.

## Authorization and mutation share a transaction

`HttpTaskFlow.execute` starts a PostgreSQL transaction, reloads and takes shared row locks on the case, member and user, verifies capability, and constructs the trusted Actor. `PgTaskFlow(cursor=cur)` then performs the domain operation in that same transaction. Concurrent deletion/role updates wait or are observed after the lock wait; an earlier dependency snapshot does not authorize a later mutation by itself.

Expected business conflicts are caught inside the authorization transaction so conflict audit events commit before mapping to HTTP 409. SQL failures roll back. A short shared task lock keeps detail state/hash and artifact consistent across worker completion; review acquires its task update lock without first taking a competing shared task lock.

The data-store methods, not a caller-provided status, select the current immutable output. Concurrent different review decisions serialize; one succeeds and the other conflicts. Identical repeated decisions produce one audit record. Every query and pagination request rechecks current membership; an old JWT or cursor cannot retain revoked access.

Revocation governs subsequent HTTP access and review. It does not retroactively cancel a previously authorized background computation. No public publish/resolve endpoint is added in this change.

## Validation and boundaries

The course runs a real Uvicorn TCP server, PostgreSQL 16.10, Redis 7.2.11, Celery 5.4.0 prefork workers and Beat. The new 35-test HTTP suite registers/logs in users through the actual endpoints and does not override authentication dependencies or use an in-process ASGI transport. It tests cross-case access within one tenant, token types/expiry, current role revocation, self-review, competing decisions, strict inputs, pagination, redaction and owner-only membership management.

Two live-HTTP mutations remove the role check or the same-tenant case binding. The corresponding tests must fail because an unauthorized request returns 200 instead of 403/404, not because an import or SQL statement fails. Two published exercise answers run separately.

Previous 69 task-flow reference checks run separately. Ten selected existing auth/database tests use their original ASGITransport fixtures and are counted separately from the live HTTP suite. A fresh lab database runs the actual Alembic chain 001–016; this is not a production upgrade/rollback validation on existing data. The full legacy suite and frontend are not validated here.

The local lab uses an owner database connection; application-level case checks are tested, not tenant RLS enforcement or least-privilege database roles. A production rollout requires a separate database-role/RLS design matching the real organization model, operational secret configuration and deployment review. This candidate does not certify the security of unrelated existing routes.

The lab creates synthetic users and a private JWT secret, excludes inherited provider keys, and keeps session credentials in mode-0600 local files omitted from packages. Its Python socket guard permits loopback only and is not OS/libpq isolation. The original AuditAI working directory is untouched; this course candidate is not deployed.

References: [FastAPI dependencies](https://fastapi.tiangolo.com/tutorial/dependencies/), [FastAPI JWT tutorial](https://fastapi.tiangolo.com/tutorial/security/oauth2-jwt/), [PostgreSQL row locks](https://www.postgresql.org/docs/16/explicit-locking.html).
