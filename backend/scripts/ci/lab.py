"""Own a loopback-only PostgreSQL/Redis/Celery lab with explicit startup/cleanup."""

import json
import os
from pathlib import Path
import shlex
import signal
import socket
import subprocess
import sys
import time
import secrets

DAY = Path(__file__).resolve().parent


def free_port():
    with socket.socket() as connection:
        connection.bind(("127.0.0.1", 0))
        return connection.getsockname()[1]


def wait_for(check, seconds=20):
    end = time.monotonic() + seconds
    last = None
    while time.monotonic() < end:
        try:
            result = check()
            if result:
                return result
        except Exception as error:
            last = type(error).__name__
        time.sleep(0.2)
    raise RuntimeError(f"Lab readiness timeout ({last}); inspect lab logs")


def environment(state):
    env = {
        k: os.environ[k]
        for k in ["PATH", "TMPDIR", "LANG", "SYSTEMROOT"]
        if k in os.environ
    }
    env.update(
        {
            "PYTHONPATH": str(Path(state["project"]) / "backend")
            + os.pathsep
            + str(DAY / "loopback-guard"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "AUDIT_FLOW_ENABLED": "1",
            "AUDIT_FLOW_DEMO": "1",
            "AUDIT_FLOW_DSN": state["dsn"],
            "AUDIT_FLOW_TEST_DSN": state["test_dsn"],
            "AUDIT_FLOW_WORK_LEASE": "2",
            "AUDIT_FLOW_DISPATCH_LEASE": "2",
            "AUDIT_FLOW_REARM_SECONDS": "2",
            "CELERY_BROKER_URL": state["broker"],
            "CELERY_RESULT_BACKEND": state["result_backend"],
            "REDIS_URL": state["broker"],
            "DATABASE_URL": state.get("database_url", "postgresql+asyncpg://course@127.0.0.1:%d/audit_flow_lab" % state["pg_port"]),
            "APP_LOAD_DOTENV": "false",
            "OBJC_DISABLE_INITIALIZE_FORK_SAFETY": "YES",
            "LOG_LEVEL": "INFO",
        }
    )
    if "jwt_secret" in state:
        env["SECRET_KEY"] = state["jwt_secret"]
    if "base_url" in state:
        env["AUDIT_FLOW_BASE_URL"] = state["base_url"]
    return env


def load(out):
    return json.loads((out / "runtime.json").read_text())


def save(out, state):
    (out / "runtime.json").write_text(json.dumps(state, indent=2) + "\n")
    (out / "runtime.json").chmod(0o600)


def logged(args, out, name, *, cwd=None, env=None):
    result = subprocess.run(
        args, cwd=cwd, env=env, capture_output=True, text=True, timeout=30
    )
    (out / (name + ".log")).write_text(result.stdout + result.stderr)
    if result.returncode:
        raise RuntimeError(f"{name} failed; see {out/(name+'.log')}")
    return result.stdout


def background(args, out, name, env, cwd):
    with (out / (name + ".log")).open("a") as log:
        process = subprocess.Popen(
            args,
            cwd=cwd,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    return process.pid


def process_running(pid):
    result = subprocess.run(
        ["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True
    )
    return result.returncode == 0 and "Z" not in result.stdout


def start_redis(out):
    import redis

    state = load(out)
    if "redis" in state["pids"]:
        raise RuntimeError("Redis is already recorded; stop it before restarting")
    (out / "redis").mkdir(exist_ok=True)
    state["pids"]["redis"] = background(
        [
            state["redis_bin"],
            "--bind",
            "127.0.0.1",
            "--protected-mode",
            "yes",
            "--port",
            str(state["redis_port"]),
            "--save",
            "",
            "--appendonly",
            "yes",
            "--appendfsync",
            "always",
            "--dir",
            str(out / "redis"),
        ],
        out,
        "redis",
        environment(state),
        Path(state["project"]) / "backend",
    )
    save(out, state)
    wait_for(lambda: redis.Redis.from_url(state["broker"]).ping())


def start(out, project, pg_bin, redis_bin, *, workers=True):
    import psycopg2

    out.mkdir(parents=True, exist_ok=False, mode=0o700)
    state = {
        "out": str(out),
        "project": str(project),
        "pg_bin": str(pg_bin),
        "redis_bin": str(redis_bin),
        "pg_port": free_port(),
        "redis_port": free_port(),
        "pids": {},
        "jwt_secret": secrets.token_hex(32),
    }
    state["dsn"] = (
        f"host=127.0.0.1 port={state['pg_port']} dbname=audit_flow_lab user=course"
    )
    state["test_dsn"] = state["dsn"].replace("audit_flow_lab", "audit_flow_test")
    state["broker"] = f"redis://127.0.0.1:{state['redis_port']}/1"
    state["result_backend"] = f"redis://127.0.0.1:{state['redis_port']}/2"
    save(out, state)
    try:
        env = environment(state)
        logged(
            [
                str(pg_bin / "initdb"),
                "-D",
                str(out / "postgres"),
                "--username=course",
                "--auth=trust",
                "--no-locale",
                "--encoding=UTF8",
            ],
            out,
            "initdb",
            env=env,
        )
        options = shlex.join(
            [
                "-h",
                "127.0.0.1",
                "-p",
                str(state["pg_port"]),
                "-c",
                "unix_socket_directories=",
                "-c",
                "max_connections=40",
            ]
        )
        logged(
            [
                str(pg_bin / "pg_ctl"),
                "-D",
                str(out / "postgres"),
                "-l",
                str(out / "postgres.log"),
                "-o",
                options,
                "-w",
                "start",
            ],
            out,
            "postgres-start",
            env=env,
        )
        admin = psycopg2.connect(state["dsn"].replace("audit_flow_lab", "postgres"))
        admin.autocommit = True
        with admin.cursor() as cur:
            cur.execute("CREATE DATABASE audit_flow_lab")
            cur.execute("CREATE DATABASE audit_flow_test")
        admin.close()
        start_redis(out)
        state = load(out)
        env = environment(state)
        # Exercise the actual existing Alembic chain on the fresh lab database,
        # not ORM create_all or a fixture-only replacement schema.
        env["DATABASE_URL_SYNC"] = (
            "postgresql+psycopg2://course@127.0.0.1:%d/audit_flow_lab"
            % state["pg_port"]
        )
        logged(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            out,
            "alembic",
            cwd=project / "backend",
            env=env,
        )
        state["http_port"] = free_port()
        state["base_url"] = f"http://127.0.0.1:{state['http_port']}"
        save(out, state)
        start_http(out)
        state = load(out)
        if workers:
            start_workers(out)
        else:
            save(out, state)
        print(
            json.dumps(
                {
                    "lab": str(out),
                    "postgres_port": state["pg_port"],
                    "redis_port": state["redis_port"],
                },
                indent=2,
            )
        )
        return load(out)
    except BaseException:
        stop(out)
        raise


def start_workers(out):
    state = load(out)
    if "worker" in state["pids"]:
        pid = state["pids"]["worker"]
        running = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True
        )
        if running.returncode == 0 and "Z" not in running.stdout:
            raise RuntimeError("Worker already running")
        state["pids"].pop("worker")
    env = environment(state)
    cwd = Path(state["project"]) / "backend"
    base = [sys.executable, "-m", "celery", "-A", "app.workers.celery_app:celery_app"]
    state["pids"]["worker"] = background(
        base
        + [
            "worker",
            "--pool=prefork",
            "--concurrency=2",
            "-Q",
            "audit_flow,audit_flow_maintenance",
            "--without-gossip",
            "--without-mingle",
            "--without-heartbeat",
            "--hostname=course-flow@localhost",
            "--pidfile=" + str(out / "worker.pid"),
            "--loglevel=INFO",
        ],
        out,
        "worker",
        env,
        cwd,
    )
    save(out, state)

    # Import the actual AuditAI Celery app in a clean child; no eager execution.
    code = "from app.workers.celery_app import celery_app as a; import time; end=time.monotonic()+20\nwhile time.monotonic()<end:\n r=a.control.ping(timeout=0.5)\n if r: break\nelse: raise SystemExit('worker readiness timeout')\nprint(r)"
    logged([sys.executable, "-c", code], out, "worker-ready", cwd=cwd, env=env)
    state["pids"]["beat"] = background(
        base
        + [
            "beat",
            "--schedule",
            str(out / "beat-state"),
            "--pidfile",
            str(out / "beat.pid"),
            "--max-interval=1",
            "--loglevel=INFO",
        ],
        out,
        "beat",
        env,
        cwd,
    )
    save(out, state)


def start_http(out, *, require_ready=True):
    import httpx

    state = load(out)
    state["pids"]["http"] = background(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(state["http_port"]),
            "--no-access-log",
        ],
        out,
        "http",
        environment(state),
        Path(state["project"]) / "backend",
    )
    save(out, state)

    def ready():
        with httpx.Client(trust_env=False, timeout=1) as client:
            r = client.get(
                state["base_url"] + ("/health/ready" if require_ready else "/health")
            )
            return r.status_code == 200 and r.json().get("status") == "ok"

    wait_for(ready)


def stop(out, *, names=None, stop_database=True):
    if not (out / "runtime.json").exists():
        return
    state = load(out)
    # Only PIDs and the cluster directory created by this controller are used.
    selected = names or ["http", "beat", "worker", "redis"]
    for name in selected:
        pid = state["pids"].get(name)
        if not pid:
            continue
        identity = subprocess.run(
            ["ps", "-p", str(pid), "-o", "args="], capture_output=True, text=True
        )
        if identity.returncode != 0:
            continue
        owns_process = str(out) in identity.stdout
        if name == "http":
            owns_process = (
                "uvicorn app.main:app" in identity.stdout
                and f"--port {state['http_port']}" in identity.stdout
            )
        if name == "redis":
            # Redis rewrites argv to its listening address. Verify its own
            # process ID AND configured data directory, not only a stale PID.
            try:
                import redis

                client = redis.Redis.from_url(state["broker"], socket_timeout=1)
                directory = client.config_get("dir").get("dir", b"")
                if isinstance(directory, bytes):
                    directory = directory.decode()
                owns_process = client.info("server")["process_id"] == pid and Path(
                    directory
                ).resolve() in {
                    (Path(state["out"]) / "redis").resolve(),
                    (out / "redis").resolve(),
                }
                client.close()
            except (redis.RedisError, OSError):
                owns_process = False
        if not owns_process:
            # A stale PID file must never kill an unrelated process.
            continue
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            continue
        end = time.monotonic() + 5
        while time.monotonic() < end:
            try:
                if os.waitpid(pid, os.WNOHANG)[0] == pid:
                    break
            except ChildProcessError:
                pass
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    for name in selected:
        pid = state["pids"].get(name)
        if pid and process_running(pid):
            raise RuntimeError(f"Owned component did not stop: {name}")
        state["pids"].pop(name, None)
    if stop_database and not state.get("external_services") and (out / "postgres/postmaster.pid").exists():
        logged(
            [
                str(Path(state["pg_bin"]) / "pg_ctl"),
                "-D",
                str(out / "postgres"),
                "-m",
                "fast",
                "-w",
                "stop",
            ],
            out,
            "postgres-stop",
            env=environment(state),
        )
    state["stopped"] = stop_database
    save(out, state)
