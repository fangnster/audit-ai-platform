# Task flow CI and local replay

The dedicated `AuditAI Task Flow CI` workflow makes the selected PostgreSQL,
Celery and HTTP authorization checks executable in GitHub Actions. It has two
independent jobs: SQLite/CI selection gates, and real loopback integration.
It does not deploy the application or replace the existing frontend/backend CI.

## Selected scope

| Phase | Methods | Real dependencies |
|---|---:|---|
| SQLite reference | 35 | Temporary SQLite files and independent processes |
| PostgreSQL | 26 | Separate `audit_flow_test` database |
| Existing auth/database checks | 10 | Fresh migrated `audit_flow_lab`; existing ASGI tests |
| Celery integration | 8 | Redis, actual prefork worker and Beat; no eager emulation |
| HTTP authorization | 35 | Real TCP Uvicorn, existing login/case/member routes, PG and worker |
| CI selection/evidence gates | 8 | Local collection fixtures and JUnit/target validation |

The first five rows are 114 selected product methods. The eight CI gates are
separate. This is not the entire historical backend suite, a production
acceptance, a model-quality evaluation, or database RLS certification.

The existing migration bootstrap test now passes its full validated DSN through
the SQLAlchemy connection creator. Its previous passwordless URL worked with
local trust authentication but failed with password-authenticated services.
The test method and assertions remain; PostgreSQL still has 26 selected methods.

## Run without services

Use Python 3.11.8 or newer within the 3.11 series, and a clean checkout without
project/backend `.env` files:

```bash
python3.11 -m venv .venv-taskflow-ci
.venv-taskflow-ci/bin/python -m pip install -r backend/requirements-taskflow-http-lock.txt
.venv-taskflow-ci/bin/python backend/scripts/ci/run_taskflow_ci.py \
  --mode unit --out backend/test_outputs/ci-unit-01
```

Each output directory must be new. Evidence is written under `evidence/`;
`private/` holds temporary databases, runtime configuration and generated test
secrets and must not be uploaded.

## Run with native local PostgreSQL and Redis

```bash
.venv-taskflow-ci/bin/python backend/scripts/ci/run_taskflow_ci.py \
  --mode all \
  --pg-bin /absolute/path/to/postgresql/bin \
  --redis-bin /absolute/path/to/redis-server \
  --out backend/test_outputs/ci-all-01
```

The controller starts fresh loopback services on free ports, runs the actual
Alembic chain through `016_case_member_identity`, then starts Uvicorn. It runs PG
and existing auth checks before starting an actual two-process prefork worker
and Beat. The worker must answer the readiness probe; Celery/HTTP tests then
verify delivery, failure recovery and authorization. Owned processes are stopped
in `finally`, including when a phase fails. PostgreSQL native mode requires a
non-root user, as required by `initdb`.

## Run against disposable service containers

The workflow uses Ubuntu 24.04, PostgreSQL `16.10` and Redis `7.2.11-alpine`
service tags. Tags are not image digests; installed server versions are captured
in the report. An example on a machine with Docker running:

```bash
docker run --rm -d --name audit-ci-postgres \
  -e POSTGRES_USER=postgres -e POSTGRES_PASSWORD=ci-only-password \
  -p 127.0.0.1:55432:5432 postgres:16.10
docker run --rm -d --name audit-ci-redis \
  -p 127.0.0.1:56379:6379 redis:7.2.11-alpine

AUDIT_CI_POSTGRES_URL='postgresql://postgres:ci-only-password@127.0.0.1:55432/postgres' \
AUDIT_CI_REDIS_URL='redis://127.0.0.1:56379/0' \
.venv-taskflow-ci/bin/python backend/scripts/ci/run_taskflow_ci.py \
  --mode live --external-services --out backend/test_outputs/ci-live-01

docker stop audit-ci-redis audit-ci-postgres
```

Wait for `pg_isready` and `redis-cli ping` before the runner. In GitHub Actions,
service health checks provide that wait. External mode refuses non-loopback
targets, existing CI database names, or a nonempty Redis instance. It never
drops application databases or flushes Redis. The runner owns worker, Beat and
HTTP children; GitHub/Docker owns the external service lifecycle. Do not point
this at shared development or production services, including forwarded ones.

## Explicit pytest selection

Ordinary broad discovery excludes the three task-flow live modules and prints
that it does not establish live coverage. It still includes the original
backend tests, some of which have their own database/dependency requirements.
An explicit live filename without `--taskflow-live` is a usage error. The flag
without lab configuration is also a usage error, not a skip.

The runner supplies `AUDIT_FLOW_ENABLED`, separate DSNs, broker/result URLs,
test timing settings, a generated signing secret and `AUDIT_FLOW_BASE_URL` to
its children. These are not production settings. Do not export secrets by
copying the private runtime file into a shell or an artifact.

## What prevents a misleading green run

Every phase requires pytest exit code zero and an exact JUnit method count with
zero errors, failures or skips. Deleting a test or marking a required method
skipped fails the count gate. Adding a test requires an intentional reviewed
update to the expected count. Environment failures do not silently fall back
to SQLite, an in-process HTTP transport or Celery eager mode.

Processes inherit an explicit environment allowlist rather than provider keys.
The clean-checkout guard prevents dotenv loading; a Python socket guard permits
loopback and blocks Python egress during the selected checks. This is not an
OS-level network sandbox; libpq targets are checked separately.

On success or failure, only sanitized JUnit, logs and `report.json` are uploaded
for five days with `if: always()`. JWT secrets and configured service passwords
are redacted; runtime files and DB/Redis files are not artifact paths. A failed
install has no test report and remains a failed job even if artifact upload
only warns about missing files.

## Trigger and review state

The workflow runs on changes in its selected paths for pushes to main, develop
and `codex/auditai-task-ci`, and PRs targeting main/develop. `workflow_dispatch`
is declared, but manual dispatch availability also depends on the workflow
being present on the default branch. It uses read-only repository permissions
and no deployment/provider secrets. The branch remains a review candidate;
check the actual run URL and head SHA before claiming GitHub CI success.

References: [GitHub service containers](https://docs.github.com/en/actions/tutorials/use-containerized-services/create-postgresql-service-containers),
[workflow events](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow),
[Celery testing](https://docs.celeryq.dev/en/v5.4.0/userguide/testing.html).
