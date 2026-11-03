# AuditAI task lifecycle and recovery reference

This AI-assisted, offline reference demonstrates durable task identity, worker leases, content-bound review, and recovery from an uncertain archive write. It is based on a review of AuditAI commit `6f8a3524e3d0019ca1025ee5b9c507c4c4a3b681`. It adds a standalone module; it does not change existing routes or workers.

The teaching repository contains ten reviewed source files rather than a complete AuditAI checkout. The reference uses only Python 3.11.8+ and SQLite. No PostgreSQL, Redis, Celery, model provider, credentials, or real financial records are needed to run its tests.

```bash
python3.11 -m unittest discover -s backend/tests -p test_task_flow.py -v
```

Expected result: 35 tests pass. This is the new reference module's suite, not AuditAI's existing integration suite.

## Contract

The unique business key is `(tenant, case_id, operation, request_key)`. The fingerprint includes the canonical JSON payload and retry policy. Same key and input reuse the persisted task; changed input raises `IdempotencyConflict` without replacing the original. The caller must persist and reuse a request key after a network timeout. A new key denotes a new business request.

Input JSON should contain evidence content hashes and explicit policy, prompt/template, model configuration, and schema versions where they affect the result. The module cannot infer omitted dependencies. Canonicalization is Python JSON serialization with sorted keys, compact separators, UTF-8, finite numbers, and a 64 KiB limit; it is not an RFC 8785 implementation. Financial quantities belong in validated integer strings with explicit units/decimals upstream.

Task creation, its outbox record, and its audit event commit together. A dispatcher publishes due notifications **outside** the database transaction, then acknowledges the outbox. A lost acknowledgement can produce another notification. The database claim, not the queue delivery, decides whether work may start. Undelivered rows must remain available for a scheduled dispatcher scan.

`claim` returns a private lease token and an attempt number. A current worker may heartbeat or finish only while its lease and total work budget are valid. Expiry is `now >= lease_until`. After a sweep, a transient local computation may retry with a fresh token, bounded attempts, and capped exponential backoff. Permanent errors fail immediately. A late worker cannot overwrite a newer attempt or a committed artifact. Model calls may still repeat and incur cost; this module deduplicates accepted local output, not provider billing.

## State flow

```text
queued -> running -> review_pending -> approved -> publishing -> completed
             |             |                         |
             v             v                         v
         retry_wait     rejected                  uncertain
             |                                       |
             +-> running                verified applied -> completed
                                         verified not applied -> approved
```

Attempts or work deadline exhausted lead to `failed`. Review waiting is not execution and never automatically becomes approval when a timer expires. Rejected content needs a new task/revision and a new review; accepted artifacts cannot be edited in place.

Review includes the exact artifact hash, decision, reviewer identity, and reason. The submitter and producing worker cannot review that output. The producing worker cannot publish it. An independent operator verifies an uncertain write. The `Actor` objects are trusted test fixtures, **not authentication**: a production adapter must derive tenant, actor, case access, and capabilities from server authentication, never from client-provided roles.

Before an external archive call, `begin_publication` persists the intent, stable request key, artifact hash, fresh dispatch token, and timeout. The caller then uses that key with an adapter. A timeout means `uncertain`; it does not mean the archive did not write. No automatic resend is scheduled. A verified receipt matching request key and content hash completes the task. Only authoritative evidence that the write was not applied permits a manual retry, using the same external key and a new token. A transient 404 or an eventually consistent empty response is not sufficient negative evidence.

The course fake archive supports lookup by request key. The real archive must support idempotency and authoritative lookup or a separate reconciliation procedure; this module alone cannot guarantee cross-service exactly-once execution. `resolve_publication` trusts the adapter's validated evidence. Identical resolution replays are idempotent; changed evidence conflicts. Publication attempts are capped at three.

## Files and verification

- `backend/app/services/task_flow.py`: durable task state machine, immutable accepted artifacts, outbox and audit records.
- `backend/tests/test_task_flow.py`: 35 tests including two independent claim processes, process exit before commit, lost acknowledgements, tenant scoping, review checks, and uncertain-result recovery.
- `backend/tests/task_flow_child.py`: subprocess helper for the concurrency and crash tests; no provider calls.

SQLite `BEGIN IMMEDIATE` serializes local writers. State transitions and output/audit records share a transaction. The completion crash test calls `os._exit(73)` after the artifact insert and before commit; reopening shows no partial artifact. SQL triggers reject ordinary updates/deletes of artifacts and audit entries. They are not a tamper-proof archive against a privileged database owner. Identical semantic audit events are deduplicated; delivery frequency belongs in separate telemetry.

## Integration work still required

Map the state machine to versioned PostgreSQL migrations and ORM repositories; implement atomic compare-and-set claims and completion inside the same transaction as domain writes. Wire the durable outbox to Celery with a periodic scanner, and verify actual acknowledgement, redelivery and worker-loss settings against the pinned broker/worker version. Add trusted tenant/case authorization, validated request schemas, DB-authoritative time, review permissions, immutable revision references, retention policy, provider evidence verification, monitoring, and service-level recovery tests. Use `SKIP LOCKED` or equivalent claiming where suitable for dispatcher throughput; do not translate SQLite's single-writer behavior into an unsupported multi-node claim.

The existing AuditAI stale-task release and worker status guards remain unchanged. Their presence is useful groundwork; this isolated suite does not prove a production race or validate those existing paths. A business `LawyerTask` approval is distinct from a runtime `AgentTask` and an exact draft-content approval.

Evidence wording: “Built and tested an AI-assisted offline workflow reference for AuditAI, covering task idempotency, stale-worker fencing, content-bound review and uncertain-write recovery.” Do not describe this reference as a deployed bank system or as independently authored by the learner.

References: [Celery 5.4 tasks](https://docs.celeryq.dev/en/v5.4.0/userguide/tasks.html), [SQLite transactions](https://www.sqlite.org/lang_transaction.html), [AuditAI source](https://github.com/fangnster/audit-ai-platform/tree/6f8a3524e3d0019ca1025ee5b9c507c4c4a3b681).
