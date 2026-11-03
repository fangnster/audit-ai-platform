"""CI selection and evidence gates; no PostgreSQL, Redis, HTTP or model call."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/ci"))
from run_taskflow_ci import check_junit, postgres_params, redis_parts  # noqa: E402


class CiGateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="audit-ci-gate-")
        self.path = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def collect(self, args, env_extra=None):
        shutil.copy2(Path(__file__).with_name("conftest.py"), self.path / "conftest.py")
        (self.path / "test_unit.py").write_text("def test_one(): pass\n")
        for name in ["test_taskflow_pg.py", "test_taskflow_celery.py", "test_taskflow_http.py"]:
            (self.path / name).write_text("raise AssertionError('live module imported without selection')\n")
        env = {key: os.environ[key] for key in ["PATH", "TMPDIR", "PYTHONPATH"] if key in os.environ}
        env.update(env_extra or {})
        return subprocess.run([sys.executable, "-m", "pytest", *args, "--collect-only", "-q"],
                              cwd=self.path, env=env, text=True, capture_output=True, timeout=20)

    def test_default_discovery_never_imports_live_modules(self):
        result = self.collect([])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("1 test collected", result.stdout)
        self.assertNotIn("live module imported", result.stdout + result.stderr)

    def test_explicit_live_file_without_flag_is_an_error(self):
        result = self.collect(["test_taskflow_pg.py"])
        self.assertEqual(result.returncode, 4)
        self.assertIn("require --taskflow-live", result.stderr)

    def test_live_flag_with_missing_configuration_is_an_error(self):
        result = self.collect(["--taskflow-live"])
        self.assertEqual(result.returncode, 4)
        self.assertIn("configuration missing", result.stderr)

    def test_remote_or_non_admin_postgres_targets_are_rejected(self):
        for dsn in ["host=example.com dbname=postgres user=ci",
                    "host=127.0.0.1 dbname=customer_db user=ci",
                    "host=127.0.0.1 hostaddr=192.0.2.2 dbname=postgres user=ci"]:
            with self.subTest(dsn=dsn), self.assertRaises(ValueError):
                postgres_params(dsn)

    def test_redis_non_loopback_or_existing_db_selection_is_rejected(self):
        for url in ["redis://example.com/0", "redis://127.0.0.1/1", "rediss://127.0.0.1/0"]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                redis_parts(url)
        self.assertEqual(redis_parts("redis://127.0.0.1:63790/0")._replace(path="/1").geturl(),
                         "redis://127.0.0.1:63790/1")

    def report(self, tests=35, skipped=0, failures=0):
        path = self.path / "result.xml"
        path.write_text(f'<testsuites><testsuite tests="{tests}" skipped="{skipped}" '
                        f'failures="{failures}" errors="0"/></testsuites>')
        return path

    def test_exit_zero_with_skipped_methods_is_not_green_evidence(self):
        with self.assertRaisesRegex(RuntimeError, "JUnit gate failed"):
            check_junit(self.report(skipped=1), 35)

    def test_reduced_collection_count_is_not_green_evidence(self):
        with self.assertRaisesRegex(RuntimeError, "JUnit gate failed"):
            check_junit(self.report(tests=34), 35)

    def test_exact_clean_count_is_accepted(self):
        self.assertEqual(check_junit(self.report(), 35),
                         {"tests": 35, "errors": 0, "failures": 0, "skipped": 0})


if __name__ == "__main__":
    unittest.main()
