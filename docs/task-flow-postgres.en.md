# PostgreSQL and Celery task-flow integration

This opt-in AuditAI integration replaces the course reference's SQLite persistence with native PostgreSQL transactions and connects a deterministic synthetic handler to the **existing AuditAI Celery application**. It does not redirect the legacy draft/document routes or call an LLM. It is an AI-assisted engineering candidate, not a production bank deployment.

## Run

Install `backend/requirements-taskflow-lock.txt` into a dedicated Python 3.11.8+ environment. The course package supplies a complete tested dependency lock and native PostgreSQL/Redis bootstrap scripts. A C compiler and Make are required for that bootstrap; the course source archives are included. Initial Python dependency installation uses package-network access.

The backend reads these explicit environment values:

```text
AUDIT_FLOW_ENABLED=1
AUDIT_FLOW_DSN=host=127.0.0.1 port=<lab-port> dbname=audit_flow_lab user=course
CELERY_BROKER_URL=redis://127.0.0.1:<lab-port>/1
CELERY_RESULT_BACKEND=redis://127.0.0.1:<lab-port>/2
```

Use the course controller for concrete dynamic ports and cleanup. Do not copy these trust-authenticated local settings into a shared service. From `backend`, after configuring a dedicated database:

```bash
python -m app.taskflow.cli migrate
python -m celery -A app.workers.celery_app:celery_app worker \
  --pool=prefork --concurrency=2 -Q audit_flow,audit_flow_maintenance
python -m celery -A app.workers.celery_app:celery_app beat
```

Worker and Beat are separate long-running processes. In the full application, Alembic revision `015_audit_task_flow` follows `014_document_blob_fallback`; the standalone bootstrap initializes only the namespaced flow schema. The tests execute revision 015's upgrade function with a real Alembic operations context, but do not claim to validate the complete historical 001–015 upgrade chain.

`AUDIT_FLOW_DEMO=1` enables synthetic transient/child-exit fault modes. It is set only by the lab controller. Default worker lease is 20 seconds; the synthetic compute task has an 8-second soft and 10-second hard time limit. The lab deliberately shortens the lease to two seconds. Longer real handlers require a suitable lease/heartbeat, provider deadline and total-work budget policy.

## Contracts

- PostgreSQL enforces the unique business key. Concurrent INSERT ON CONFLICT requests compare the winner's input fingerprint; changed input never replaces it.
- Task, outbox and audit creation commit together. Dispatch claims use a CTE with `FOR UPDATE OF o SKIP LOCKED`, a private dispatch token, and a short lease. Network publication happens after that transaction commits. The acknowledgement is fenced by token and time.
- Delivery can repeat, including messages sharing one Celery task ID. Work claims acquire a row lock; accepted completion checks tenant, task, state, worker, token, attempt and database time again in an UPDATE/RETURNING. The artifact and event share its transaction.
- `clock_timestamp()` is read after row-lock acquisition. A transaction-start timestamp must not make a delayed worker appear current. SQL acceptance checks the current database clock again.
- PostgreSQL owns business retries and total budgets. Celery `self.retry()` is not also used. Existing `acks_late`, `reject_on_worker_lost` and prefetch settings remain relevant transport controls, not business deduplication guarantees.
- Beat schedules outbox dispatch and expiry sweeps. Still-ready queued tasks can be reawakened after an interval even when a previously accepted broker message has disappeared. Final task state prevents further work claims.
- Accepted artifacts and semantic audit records reject ordinary updates/deletes through triggers. A privileged database owner can still change schema/data; this is not tamper-proof regulatory storage.
- Output stops at `review_pending`. Review binds the exact output hash and cannot be performed by its submitter or producer. Publication persists an intent before the external call. An unknown outcome enters `uncertain`, requires independent validated evidence, and does not auto-resend. The demo archive is simulated, not a real provider.

The canonical payload contract and input dependency versions carry over from the reference. Amounts are validated unsigned integer strings with explicit decimals; the synthetic handler formats them using integer arithmetic in the fixed unit `DEMO_CASH`.

## Validation

The course runner uses actual PostgreSQL 16.10, Redis 7.2.11, Celery 5.4.0, Kombu 5.4.2 and prefork children. It runs 26 PostgreSQL contract tests and 8 live Celery tests, plus the previous 35 SQLite reference tests separately. Two new exercise answers run separately. Fault tests include:

- four concurrent submitters and independent-process claims;
- database rollback after a process exits before completion commit;
- broker delivery duplicates and outbox acknowledgement loss;
- real prefork-child exit code 73 and recovery through lease expiry;
- deletion of a queue in the private Redis lab followed by database reawakening;
- content-bound review and uncertain archive resolution.

The full demo reports execution attempts `[1, 2, 2]`, one normal final `completed` task, and one fake archive write. The verifier also removes the review hash guard in a copy and expects a semantic test failure. Original AuditAI HTTP/auth/UI/model integration tests are not included in these counts. Redis queue loss is deliberately injected only in the controller's private instance; whole-machine failure and managed broker failover are not claimed.

## Integration boundaries

The new module is registered on `app.workers.celery_app.celery_app` only when explicitly enabled. Existing routes, `AgentTask` states and domain models remain on their legacy paths. The new `audit_flow` tables are a separate persistence model; no automatic projection to the old UI/AgentTask rows is implemented. Linking a real case to a revision, authorizing tenant/case access and calling real business handlers remain application work.

The operator CLI is a trusted local entry point, not JWT authentication. Real request adapters must derive actor/tenant/case access from authenticated server context, enforce review capabilities, validate all evidence versions and archive receipts, and use scoped runtime DB/broker credentials. Approval expiry, notification/escalation, telemetry retention and migration rollback planning are separate policies. The tests use a dedicated loopback test database and synthetic records.

The course launcher does not inherit provider credentials or load the original project's dotenv. Its Python socket guard permits loopback and blocks other connections; this is not an OS sandbox and does not govern libpq's native connection code. All supplied DSNs target the dedicated loopback cluster. No model or external archive calls are made.

Sources: [PostgreSQL row locking](https://www.postgresql.org/docs/16/sql-select.html), [PostgreSQL time functions](https://www.postgresql.org/docs/16/functions-datetime.html), [Celery 5.4 configuration](https://docs.celeryq.dev/en/v5.4.0/userguide/configuration.html), [Celery Redis transport](https://docs.celeryq.dev/en/v5.4.0/getting-started/backends-and-brokers/redis.html).
