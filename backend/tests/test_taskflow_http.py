"""Live Uvicorn -> existing login -> PostgreSQL/Celery -> content review tests."""

from concurrent.futures import ThreadPoolExecutor
import os
import time
import unittest
import uuid

from jose import jwt

from app.services.task_flow import fingerprint
from app.taskflow.store import PgTaskFlow
from taskflow_http_support import HttpLab


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.api = HttpLab()
        for name in [
            "maker",
            "reviewer",
            "reviewer2",
            "associate",
            "client",
            "outsider",
        ]:
            cls.api.register(name)
        cls.store = PgTaskFlow(os.environ["AUDIT_FLOW_DSN"])

    @classmethod
    def tearDownClass(cls):
        cls.api.client.close()

    def setUp(self):
        self.case = self.api.case()
        for name, role in [
            ("reviewer", "lead_lawyer"),
            ("associate", "associate"),
            ("client", "client"),
        ]:
            r = self.api.add(self.case, name, role)
            self.assertEqual(r.status_code, 201, r.text)
        self.path = self.api.path(self.case)

    def new(self, **kwargs):
        r = self.api.submit(self.case, **kwargs)
        self.assertIn(r.status_code, [200, 202], r.text)
        return r.json()["id"]

    def ready(self):
        task = self.new()
        return task, self.api.ready(self.case, task)

    def signed(self, **changes):
        payload = {
            "sub": self.api.users["maker"]["id"],
            "exp": int(time.time()) + 120,
            "type": "access",
            **changes,
        }
        return {
            "token": jwt.encode(payload, os.environ["SECRET_KEY"], algorithm="HS256")
        }

    def event_items(self, task):
        r = self.api.request("GET", self.api.path(self.case, task) + "/events")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["items"]

    def test_missing_bearer_is_401_and_not_cached(self):
        r = self.api.request("GET", self.path, None)
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.headers["www-authenticate"], "Bearer")
        self.assertEqual(r.headers["cache-control"], "no-store")

    def test_refresh_token_is_not_an_access_token(self):
        r = self.api.request(
            "GET", self.path, {"token": self.api.users["maker"]["refresh"]}
        )
        self.assertEqual(r.status_code, 401)

    def test_expired_token_is_rejected(self):
        self.assertEqual(
            self.api.request(
                "GET", self.path, self.signed(exp=int(time.time()) - 10)
            ).status_code,
            401,
        )

    def test_malformed_subject_does_not_become_500(self):
        for value in ["not-a-uuid", 123, None]:
            with self.subTest(value=value):
                self.assertEqual(
                    self.api.request(
                        "GET", self.path, self.signed(sub=value)
                    ).status_code,
                    401,
                )

    def test_missing_expiry_is_rejected(self):
        token = jwt.encode(
            {"sub": self.api.users["maker"]["id"], "type": "access"},
            os.environ["SECRET_KEY"],
            algorithm="HS256",
        )
        self.assertEqual(
            self.api.request("GET", self.path, {"token": token}).status_code, 401
        )

    def test_bad_signature_is_rejected(self):
        token = jwt.encode(
            {
                "sub": self.api.users["maker"]["id"],
                "exp": int(time.time()) + 60,
                "type": "access",
            },
            "synthetic-wrong-secret",
            algorithm="HS256",
        )
        self.assertEqual(
            self.api.request("GET", self.path, {"token": token}).status_code, 401
        )

    def test_inactive_user_cannot_use_old_access_token(self):
        user = self.api.users["maker"]["id"]
        try:
            with self.store.tx() as cur:
                cur.execute("UPDATE users SET is_active=false WHERE id=%s", (user,))
            self.assertEqual(self.api.request("GET", self.path).status_code, 401)
        finally:
            with self.store.tx() as cur:
                cur.execute("UPDATE users SET is_active=true WHERE id=%s", (user,))

    def test_extra_jwt_roles_and_tenant_do_not_grant_access(self):
        token = self.signed(
            sub=self.api.users["outsider"]["id"],
            role="lead_lawyer",
            tenant="forged",
            case_id=self.case,
        )
        self.assertEqual(self.api.request("GET", self.path, token).status_code, 404)

    def test_nonmember_cannot_list_read_history_or_review(self):
        task, row = self.ready()
        for suffix in ["", "/" + task, "/" + task + "/events"]:
            self.assertEqual(
                self.api.request("GET", self.path + suffix, "outsider").status_code, 404
            )
        self.assertEqual(
            self.api.review(
                self.case, task, row["output_hash"], who="outsider"
            ).status_code,
            404,
        )

    def test_client_cannot_read_internal_tasks_or_submit(self):
        task, row = self.ready()
        for suffix in ["", "/" + task, "/" + task + "/events"]:
            self.assertEqual(
                self.api.request("GET", self.path + suffix, "client").status_code, 403
            )
        self.assertEqual(self.api.submit(self.case, who="client").status_code, 403)

    def test_associate_can_read_but_cannot_review(self):
        task, row = self.ready()
        self.assertEqual(
            self.api.request("GET", self.path + "/" + task, "associate").status_code,
            200,
        )
        self.assertEqual(
            self.api.review(
                self.case, task, row["output_hash"], who="associate"
            ).status_code,
            403,
        )
        self.assertEqual(self.api.submit(self.case, who="associate").status_code, 202)

    def test_submitter_cannot_review_own_output(self):
        task, row = self.ready()
        self.assertEqual(
            self.api.review(
                self.case, task, row["output_hash"], who="maker"
            ).status_code,
            403,
        )

    def test_independent_review_records_real_identity_and_hash(self):
        task, row = self.ready()
        r = self.api.review(self.case, task, row["output_hash"])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["task"]["state"], "approved")
        self.assertEqual(
            r.json()["task"]["reviewer_id"], self.api.users["reviewer"]["id"]
        )
        events = [e for e in self.event_items(task) if e["kind"] == "reviewed"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["body"]["hash"], row["output_hash"])
        self.assertEqual(events[0]["actor_id"], self.api.users["reviewer"]["id"])

    def test_wrong_content_hash_is_409_without_approval(self):
        task, row = self.ready()
        wrong = "0" * 64
        self.assertNotEqual(row["output_hash"], wrong)
        self.assertEqual(self.api.review(self.case, task, wrong).status_code, 409)
        self.assertEqual(
            self.api.request("GET", self.path + "/" + task).json()["state"],
            "review_pending",
        )

    def test_repeated_review_does_not_append_a_second_decision(self):
        task, row = self.ready()
        for expected in ["accepted", "duplicate"]:
            r = self.api.review(self.case, task, row["output_hash"])
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["outcome"], expected)
        self.assertEqual(
            sum(e["kind"] == "reviewed" for e in self.event_items(task)), 1
        )

    def test_changed_review_reason_conflicts(self):
        task, row = self.ready()
        self.api.review(self.case, task, row["output_hash"])
        self.assertEqual(
            self.api.review(
                self.case, task, row["output_hash"], reason="changed"
            ).status_code,
            409,
        )
        decision = next(e for e in self.event_items(task) if e["kind"] == "reviewed")
        self.assertEqual(decision["body"]["reason"], "Synthetic evidence checked")

    def test_rejection_cannot_be_overwritten_by_approval(self):
        task, row = self.ready()
        r = self.api.review(self.case, task, row["output_hash"], decision="reject")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["task"]["state"], "rejected")
        self.assertEqual(
            self.api.review(self.case, task, row["output_hash"]).status_code, 409
        )

    def test_competing_reviewers_commit_one_decision(self):
        self.assertEqual(
            self.api.add(self.case, "reviewer2", "lead_lawyer").status_code, 201
        )
        task, row = self.ready()

        def review(pair):
            return self.api.review(
                self.case, task, row["output_hash"], who=pair[0], decision=pair[1]
            ).status_code

        with ThreadPoolExecutor(2) as pool:
            statuses = list(
                pool.map(review, [("reviewer", "approve"), ("reviewer2", "reject")])
            )
        self.assertEqual(sorted(statuses), [200, 409])
        self.assertEqual(
            sum(e["kind"] == "reviewed" for e in self.event_items(task)), 1
        )

    def test_http_submit_reuses_key_and_retains_conflict_event(self):
        one = self.api.submit(self.case, key="stable-key")
        two = self.api.submit(self.case, key="stable-key")
        self.assertEqual(one.status_code, 202, one.text)
        self.assertEqual(two.status_code, 200, two.text)
        self.assertEqual(one.json()["id"], two.json()["id"])
        self.assertTrue(two.json()["reused"])
        changed = self.api.submit(
            self.case,
            key="stable-key",
            payload={**self.api.payload, "delta_raw": "2000000"},
        )
        self.assertEqual(changed.status_code, 409, changed.text)
        self.assertIn(
            "submit_conflict", [e["kind"] for e in self.event_items(one.json()["id"])]
        )
        row = self.api.ready(self.case, one.json()["id"])
        self.assertEqual(row["artifact"]["body"]["amount"], "1.250000")

    def test_concurrent_http_duplicate_submissions_create_one_task(self):
        with ThreadPoolExecutor(4) as pool:
            responses = list(
                pool.map(lambda _: self.api.submit(self.case, key="race-key"), range(4))
            )
        self.assertEqual(sorted(r.status_code for r in responses), [200, 200, 200, 202])
        self.assertEqual(len({r.json()["id"] for r in responses}), 1)
        self.assertEqual(len(self.api.request("GET", self.path).json()["items"]), 1)

    def test_foreign_task_in_same_org_case_is_hidden(self):
        other = self.api.case()
        r = self.api.submit(other)
        self.assertEqual(r.status_code, 202, r.text)
        foreign = r.json()["id"]
        # Reviewer belongs only to A. B shares A's tenant but not its members.
        self.assertEqual(
            self.api.request(
                "GET", self.api.path(other, foreign), "reviewer"
            ).status_code,
            404,
        )
        self.assertEqual(
            self.api.request("GET", self.path + "/" + foreign, "reviewer").status_code,
            404,
        )
        self.assertEqual(
            self.api.request(
                "GET", self.path + "/" + foreign + "/events", "reviewer"
            ).status_code,
            404,
        )
        self.assertEqual(
            self.api.request(
                "GET", self.path + "?after=" + foreign, "reviewer"
            ).status_code,
            404,
        )
        self.assertEqual(
            self.api.review(self.case, foreign, "0" * 64, who="reviewer").status_code,
            404,
        )

    def test_task_keyset_pagination_is_bounded_and_case_scoped(self):
        expected = {self.new() for _ in range(3)}
        seen = []
        cursor = None
        while True:
            r = self.api.request(
                "GET",
                self.path,
                params={"limit": 1, **({"after": cursor} if cursor else {})},
            )
            self.assertEqual(r.status_code, 200, r.text)
            page = r.json()
            seen.extend(i["id"] for i in page["items"])
            cursor = page["next_cursor"]
            if not cursor:
                break
        self.assertEqual(set(seen), expected)
        self.assertEqual(len(seen), 3)
        self.assertEqual(
            self.api.request("GET", self.path, params={"limit": 51}).status_code, 422
        )

    def test_event_pagination_is_monotonic_without_duplicates(self):
        task, row = self.ready()
        after = 0
        sequences = []
        while True:
            r = self.api.request(
                "GET",
                self.path + "/" + task + "/events",
                params={"limit": 1, "after": after},
            )
            self.assertEqual(r.status_code, 200, r.text)
            page = r.json()
            sequences.extend(e["sequence"] for e in page["items"])
            if page["next_cursor"] is None:
                break
            after = page["next_cursor"]
        self.assertGreaterEqual(len(sequences), 3)
        self.assertEqual(sequences, sorted(set(sequences)))

    def test_revoked_membership_invalidates_old_jwt_immediately(self):
        task, row = self.ready()
        removed = self.api.request(
            "DELETE",
            f"/api/v1/cases/{self.case}/members/{self.api.users['reviewer']['id']}",
        )
        self.assertEqual(removed.status_code, 204, removed.text)
        self.assertEqual(
            self.api.review(self.case, task, row["output_hash"]).status_code, 404
        )

    def test_role_downgrade_is_read_from_database(self):
        task, row = self.ready()
        with self.store.tx() as cur:
            cur.execute(
                "UPDATE case_members SET role='associate' WHERE case_id=%s AND user_id=%s",
                (self.case, self.api.users["reviewer"]["id"]),
            )
        self.assertEqual(
            self.api.review(self.case, task, row["output_hash"]).status_code, 403
        )

    def test_permission_is_rechecked_after_concurrent_lock_wait(self):
        task, row = self.ready()
        with ThreadPoolExecutor(1) as pool:
            with self.store.tx() as cur:
                cur.execute(
                    "UPDATE case_members SET role='associate' WHERE case_id=%s AND user_id=%s",
                    (self.case, self.api.users["reviewer"]["id"]),
                )
                future = pool.submit(
                    self.api.review, self.case, task, row["output_hash"]
                )
                time.sleep(0.2)
                self.assertFalse(future.done())
            response = future.result(timeout=5)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertFalse(any(e["kind"] == "reviewed" for e in self.event_items(task)))

    def test_associate_cannot_grant_roles_or_remove_members(self):
        r = self.api.add(self.case, "outsider", "lead_lawyer", who="associate")
        self.assertEqual(r.status_code, 403, r.text)
        r = self.api.request(
            "DELETE",
            f"/api/v1/cases/{self.case}/members/{self.api.users['reviewer']['id']}",
            "associate",
        )
        self.assertEqual(r.status_code, 403, r.text)

    def test_owner_cannot_remove_self_and_duplicate_membership_is_409(self):
        r = self.api.add(self.case, "reviewer", "lead_lawyer")
        self.assertEqual(r.status_code, 409, r.text)
        r = self.api.request(
            "DELETE",
            f"/api/v1/cases/{self.case}/members/{self.api.users['maker']['id']}",
        )
        self.assertEqual(r.status_code, 409, r.text)

    def test_deleted_case_is_hidden(self):
        task, row = self.ready()
        with self.store.tx() as cur:
            cur.execute("UPDATE cases SET is_deleted=true WHERE id=%s", (self.case,))
        self.assertEqual(self.api.request("GET", self.path).status_code, 404)
        self.assertEqual(
            self.api.review(self.case, task, row["output_hash"]).status_code, 404
        )

    def test_strict_input_rejects_identity_and_fault_injection_fields(self):
        for extra in [
            {"tenant": "FORGED_SECRET"},
            {"actor_id": "FORGED_SECRET"},
            {"role": "lead_lawyer"},
            {"operation": "other"},
        ]:
            r = self.api.submit(self.case, body={"payload": self.api.payload, **extra})
            self.assertEqual(r.status_code, 422, r.text)
            self.assertNotIn("FORGED_SECRET", r.text)
        r = self.api.submit(
            self.case, payload={**self.api.payload, "fixture_mode": "crash_once"}
        )
        self.assertEqual(r.status_code, 422, r.text)

    def test_invalid_amount_units_and_review_reason_are_422(self):
        for payload in [
            {"delta_raw": "+1"},
            {"delta_raw": "1\n"},
            {"delta_raw": 1.25},
            {"delta_raw": str(2**64)},
            {"decimals": True},
            {"decimals": 19},
        ]:
            r = self.api.submit(self.case, payload={**self.api.payload, **payload})
            self.assertEqual(r.status_code, 422, r.text)
        task, row = self.ready()
        self.assertEqual(
            self.api.review(
                self.case, task, row["output_hash"], reason="   "
            ).status_code,
            422,
        )

    def test_response_is_redacted_and_content_hash_matches(self):
        task, row = self.ready()
        self.assertEqual(row["artifact"]["hash"], row["output_hash"])
        self.assertEqual(fingerprint(row["artifact"]["body"]), row["output_hash"])
        banned = {
            "lease_token",
            "pub_token",
            "pub_key",
            "input_json",
            "worker_id",
            "dispatch_token",
        }

        def inspect(value):
            if isinstance(value, dict):
                self.assertFalse(banned.intersection(value))
                for child in value.values():
                    inspect(child)
            elif isinstance(value, list):
                for child in value:
                    inspect(child)

        inspect(row)
        inspect(self.event_items(task))
        r = self.api.request("GET", self.path + "/" + task)
        self.assertEqual(r.headers["cache-control"], "no-store")

    def test_system_admin_has_no_implicit_case_access(self):
        user = self.api.users["outsider"]["id"]
        try:
            with self.store.tx() as cur:
                cur.execute(
                    "UPDATE users SET is_system_admin=true WHERE id=%s", (user,)
                )
            self.assertEqual(
                self.api.request("GET", self.path, "outsider").status_code, 404
            )
        finally:
            with self.store.tx() as cur:
                cur.execute(
                    "UPDATE users SET is_system_admin=false WHERE id=%s", (user,)
                )

    def test_schema_chain_and_openapi_document_real_routes(self):
        with self.store.tx() as cur:
            cur.execute("SELECT version_num FROM alembic_version")
            self.assertEqual(cur.fetchone()["version_num"], "016_case_member_identity")
        schema = self.api.client.get("/api/openapi.json").json()
        self.assertIn(
            "/api/v1/cases/{case_id}/task-flow/{task_id}/reviews", schema["paths"]
        )

    def test_unknown_task_and_bad_uuid_are_controlled_errors(self):
        self.assertEqual(
            self.api.request("GET", self.path + "/" + str(uuid.uuid4())).status_code,
            404,
        )
        self.assertEqual(
            self.api.request("GET", self.path + "/not-a-uuid").status_code, 422
        )


if __name__ == "__main__":
    unittest.main()
