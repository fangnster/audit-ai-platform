"""Version 1 schema shared by the lab bootstrap and AuditAI Alembic revision."""

SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS audit_flow;
CREATE TABLE IF NOT EXISTS audit_flow.schema_version(version integer PRIMARY KEY);
INSERT INTO audit_flow.schema_version VALUES(1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS audit_flow.tasks(
 id uuid PRIMARY KEY, tenant text NOT NULL, case_id text NOT NULL,
 operation text NOT NULL, request_key text NOT NULL, input_hash text NOT NULL,
 input_json jsonb NOT NULL, submitter text NOT NULL,
 state text NOT NULL CHECK(state IN ('queued','running','retry_wait','failed',
 'review_pending','approved','rejected','publishing','uncertain','completed')),
 attempt integer NOT NULL DEFAULT 0 CHECK(attempt>=0),
 max_attempts integer NOT NULL CHECK(max_attempts BETWEEN 1 AND 10),
 work_deadline timestamptz NOT NULL, next_run timestamptz NOT NULL,
 worker_id text, lease_token uuid, lease_until timestamptz,
 output_hash text, reviewed_hash text, reviewer_id text,
 pub_token uuid, pub_key text, pub_until timestamptz, pub_actor text,
 pub_attempt integer NOT NULL DEFAULT 0 CHECK(pub_attempt>=0),
 ack_ref text, last_error text,
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 UNIQUE(tenant,case_id,operation,request_key));
CREATE TABLE IF NOT EXISTS audit_flow.artifacts(
 task_id uuid PRIMARY KEY REFERENCES audit_flow.tasks(id),
 hash text NOT NULL, body jsonb NOT NULL, producer text NOT NULL,
 produced_at timestamptz NOT NULL DEFAULT clock_timestamp());
CREATE TABLE IF NOT EXISTS audit_flow.events(
 sequence bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
 event_id text PRIMARY KEY, task_id uuid NOT NULL REFERENCES audit_flow.tasks(id),
 tenant text NOT NULL, actor text NOT NULL, kind text NOT NULL, body jsonb NOT NULL,
 recorded_at timestamptz NOT NULL DEFAULT clock_timestamp());
CREATE TABLE IF NOT EXISTS audit_flow.outbox(
 event_id text PRIMARY KEY, task_id uuid NOT NULL REFERENCES audit_flow.tasks(id),
 tenant text NOT NULL, generation integer NOT NULL,
 available_at timestamptz NOT NULL, delivered_at timestamptz,
 dispatch_token uuid, dispatch_until timestamptz,
 deliveries integer NOT NULL DEFAULT 0,
 UNIQUE(task_id,generation));
CREATE INDEX IF NOT EXISTS flow_due_tasks ON audit_flow.tasks(state,next_run);
CREATE INDEX IF NOT EXISTS flow_due_outbox ON audit_flow.outbox(available_at)
 WHERE delivered_at IS NULL;
CREATE INDEX IF NOT EXISTS flow_task_events ON audit_flow.events(task_id,sequence);
CREATE OR REPLACE FUNCTION audit_flow.reject_mutation() RETURNS trigger
 LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'immutable flow record'; END $$;
DO $$ BEGIN
 IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname='flow_artifacts_immutable'
 AND tgrelid='audit_flow.artifacts'::regclass) THEN
 CREATE TRIGGER flow_artifacts_immutable BEFORE UPDATE OR DELETE ON audit_flow.artifacts
 FOR EACH ROW EXECUTE FUNCTION audit_flow.reject_mutation();
 END IF;
 IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname='flow_events_immutable'
 AND tgrelid='audit_flow.events'::regclass) THEN
 CREATE TRIGGER flow_events_immutable BEFORE UPDATE OR DELETE ON audit_flow.events
 FOR EACH ROW EXECUTE FUNCTION audit_flow.reject_mutation();
 END IF;
END $$;
"""
