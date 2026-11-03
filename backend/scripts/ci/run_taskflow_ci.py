#!/usr/bin/env python3
"""Selected unit/live checks with owned processes, strict counts and clean evidence.

Native local mode owns temporary PostgreSQL/Redis. GitHub mode attaches only to
fresh dedicated loopback services and owns its worker, Beat and Uvicorn children.
"""

import argparse
from datetime import datetime, timezone
import importlib.metadata
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

import lab


HERE = Path(__file__).resolve().parent
BACKEND = HERE.parents[1]
PROJECT = BACKEND.parent
PRODUCT = {"sqlite": 35, "postgres": 26, "legacy-auth-db": 10, "celery": 8, "http": 35}


def check_junit(path, expected):
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    counts = {key: sum(int(suite.get(key, "0")) for suite in suites)
              for key in ["tests", "errors", "failures", "skipped"]}
    if counts != {"tests": expected, "errors": 0, "failures": 0, "skipped": 0}:
        raise RuntimeError(f"JUnit gate failed: expected {expected} clean methods; observed {counts}")
    return counts


def postgres_params(value):
    import psycopg2.extensions

    params = psycopg2.extensions.parse_dsn(value)
    if (params.get("host") != "127.0.0.1" or params.get("dbname") != "postgres"
            or params.get("hostaddr") not in {None, "127.0.0.1"}
            or params.get("service") or not params.get("user")):
        raise ValueError("Use a dedicated loopback PostgreSQL admin URL with database postgres")
    return params


def redis_parts(value):
    parsed = urlsplit(value)
    if (parsed.scheme != "redis" or parsed.hostname != "127.0.0.1"
            or parsed.path not in {"", "/0"} or parsed.query or parsed.fragment):
        raise ValueError("Use a fresh dedicated loopback Redis instance, DB 0 URL")
    return parsed


def scrub(value, state):
    import psycopg2.extensions

    for secret in [state.get("jwt_secret"), urlsplit(state.get("broker", "")).password,
                   psycopg2.extensions.parse_dsn(state["dsn"]).get("password") if state.get("dsn") else None]:
        if secret:
            value = value.replace(secret, "[redacted]")
    return value


def execute(argv, cwd, env, timeout=180):
    process = subprocess.Popen(list(map(str, argv)), cwd=cwd, env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, start_new_session=True)
    try:
        text, _ = process.communicate(timeout=timeout)
        return process.returncode, text
    except BaseException:
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)
        except ProcessLookupError:
            pass
        raise


def external_start(out, postgres_url, redis_url):
    import psycopg2
    import redis
    from sqlalchemy.engine import URL

    params = postgres_params(postgres_url)
    parsed = redis_parts(redis_url)
    out.mkdir(mode=0o700)
    # Do not reuse or reset application databases. The two fixed names must not exist.
    admin = psycopg2.connect(postgres_url)
    try:
        admin.autocommit = True
        with admin.cursor() as cursor:
            cursor.execute("SELECT datname FROM pg_database WHERE datname IN ('audit_flow_lab','audit_flow_test')")
            if cursor.fetchall():
                raise RuntimeError("CI databases already exist; require fresh disposable services")
            cursor.execute("CREATE DATABASE audit_flow_lab")
            cursor.execute("CREATE DATABASE audit_flow_test")
    finally:
        admin.close()
    # Do not flush existing data. The broker must be a dedicated empty instance.
    client = redis.Redis.from_url(redis_url, socket_timeout=2)
    try:
        databases = int(client.config_get("databases")["databases"])
        if databases != 16:
            raise RuntimeError("CI Redis requires its dedicated default 16 databases")
        for number in range(databases):
            check = redis.Redis(host="127.0.0.1", port=parsed.port or 6379,
                                username=parsed.username, password=parsed.password,
                                db=number, socket_timeout=2)
            try:
                if check.dbsize():
                    raise RuntimeError("CI Redis is not empty; refusing to reuse it")
            finally:
                check.close()
    finally:
        client.close()
    dsn = psycopg2.extensions.make_dsn(**(params | {"dbname": "audit_flow_lab"}))
    db_url = URL.create("postgresql+asyncpg", username=params["user"],
                        password=params.get("password"), host="127.0.0.1",
                        port=int(params.get("port", 5432)), database="audit_flow_lab")
    state = {"out": str(out), "project": str(PROJECT), "external_services": True,
             "pids": {}, "pg_port": int(params.get("port", 5432)),
             "redis_port": parsed.port or 6379, "dsn": dsn,
             "test_dsn": psycopg2.extensions.make_dsn(**(params | {"dbname": "audit_flow_test"})),
             "database_url": db_url.render_as_string(hide_password=False),
             "broker": parsed._replace(path="/1").geturl(),
             "result_backend": parsed._replace(path="/2").geturl(),
             "jwt_secret": secrets.token_hex(32), "http_port": lab.free_port()}
    state["base_url"] = f"http://127.0.0.1:{state['http_port']}"
    lab.save(out, state)
    env = lab.environment(state)
    code, body = execute([sys.executable, "-m", "alembic", "upgrade", "head"], BACKEND, env)
    (out / "alembic.log").write_text(scrub(body, state))
    if code:
        raise RuntimeError("Alembic failed; inspect evidence/service-alembic.log")
    lab.start_http(out)
    return lab.load(out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["unit", "live", "all"], default="all")
    parser.add_argument("--out", type=Path, required=True, help="New directory, never a prior run")
    parser.add_argument("--pg-bin", type=Path)
    parser.add_argument("--redis-bin", type=Path)
    parser.add_argument("--external-services", action="store_true")
    parser.add_argument("--postgres-url", default=os.environ.get("AUDIT_CI_POSTGRES_URL"))
    parser.add_argument("--redis-url", default=os.environ.get("AUDIT_CI_REDIS_URL"))
    args = parser.parse_args()
    if sys.version_info[:2] != (3, 11) or sys.version_info < (3, 11, 8):
        parser.error("Use Python 3.11.8 or newer within the 3.11 series")
    if any((path / ".env").exists() for path in [BACKEND, PROJECT]):
        parser.error("Run a clean checkout without backend/.env or project/.env")
    if args.mode != "unit":
        if args.external_services:
            if not args.postgres_url or not args.redis_url:
                parser.error("external mode requires AUDIT_CI_POSTGRES_URL and AUDIT_CI_REDIS_URL")
        elif not args.pg_bin or not args.redis_bin:
            parser.error("native mode requires --pg-bin and --redis-bin")
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    evidence, private = out / "evidence", out / "private"
    evidence.mkdir()
    private.mkdir(mode=0o700)
    state, phases = {}, []
    lab_dir = private / "lab"
    report = {"verified": False, "mode": args.mode, "phases": phases,
              "external_services": args.external_services, "model_calls": 0,
              "live_orders": 0, "project_suite_scope": "selected methods, not full backend suite"}

    def interrupt(signum, frame):
        raise InterruptedError("CI runner interrupted")

    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGINT, interrupt)

    def phase(name, files, expected, env, live=False):
        junit = private / (name + ".xml")
        argv = [sys.executable, "-m", "pytest", *files, "-q", "--tb=short",
                "--strict-config", "--strict-markers", "--junitxml=" + str(junit)]
        if live:
            argv.append("--taskflow-live")
        code, body = execute(argv, BACKEND, env)
        (evidence / (name + ".log")).write_text(scrub(body, state))
        if junit.exists():
            (evidence / junit.name).write_text(scrub(junit.read_text(), state))
        entry = {"name": name, "expected": expected, "exit_code": code}
        phases.append(entry)
        if code:
            raise RuntimeError(f"{name}: pytest exited {code}; inspect evidence/{name}.log")
        entry["counts"] = check_junit(junit, expected)
        print(f"{name}: {expected} passed, 0 skipped", flush=True)

    try:
        if args.mode in {"unit", "all"}:
            env = {key: os.environ[key] for key in ["PATH", "TMPDIR", "LANG"] if key in os.environ}
            env.update(PYTHONPATH=str(BACKEND) + os.pathsep + str(HERE / "loopback-guard"),
                       PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1")
            phase("sqlite", ["tests/test_task_flow.py"], PRODUCT["sqlite"], env)
            phase("ci-gates", ["tests/test_taskflow_ci.py"], 8, env)
        if args.mode in {"live", "all"}:
            if args.external_services:
                state = external_start(lab_dir, args.postgres_url, args.redis_url)
            else:
                state = lab.start(lab_dir, PROJECT, args.pg_bin.resolve(), args.redis_bin.resolve(), workers=False)
            env = lab.environment(state)
            phase("postgres", ["tests/test_taskflow_pg.py"], PRODUCT["postgres"], env, live=True)
            phase("legacy-auth-db", ["tests/test_auth.py", "tests/test_database.py"], PRODUCT["legacy-auth-db"], env)
            lab.start_workers(lab_dir)
            state = lab.load(lab_dir)
            phase("celery", ["tests/test_taskflow_celery.py"], PRODUCT["celery"], env, live=True)
            phase("http", ["tests/test_taskflow_http.py"], PRODUCT["http"], env, live=True)
            import psycopg2
            import redis

            with psycopg2.connect(state["dsn"]) as connection, connection.cursor() as cursor:
                cursor.execute("SHOW server_version")
                report["postgresql"] = cursor.fetchone()[0]
                cursor.execute("SELECT version_num FROM alembic_version")
                report["alembic_head"] = cursor.fetchone()[0]
            client = redis.Redis.from_url(state["broker"])
            report["redis"] = client.info("server")["redis_version"]
            client.close()
        report["verified"] = True
    except Exception as error:
        report["error"] = scrub(f"{type(error).__name__}: {error}", state)
        print(report["error"], file=sys.stderr)
    finally:
        if (lab_dir / "runtime.json").exists():
            state = lab.load(lab_dir)
            if "error" in report:
                report["error"] = scrub(report["error"], state)
        try:
            lab.stop(lab_dir)
            report["owned_processes_stopped"] = not lab_dir.exists() or not lab.load(lab_dir)["pids"]
        except Exception as error:
            report["verified"] = False
            report["cleanup_error"] = scrub(f"{type(error).__name__}: {error}", state)
        if lab_dir.exists():
            for path in lab_dir.glob("*.log"):
                # Service stdout must never overwrite the pytest phase log of the same name.
                (evidence / ("service-" + path.name)).write_text(scrub(path.read_text(errors="replace"), state))
        report["checked_at_utc"] = datetime.now(timezone.utc).isoformat()
        report["python"] = sys.version.split()[0]
        report["celery"] = importlib.metadata.version("celery")
        report["product_methods"] = sum(p.get("counts", {}).get("tests", 0) for p in phases if p["name"] in PRODUCT)
        report["ci_gate_methods"] = sum(p.get("counts", {}).get("tests", 0) for p in phases if p["name"] == "ci-gates")
        (evidence / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    return 0 if report["verified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
