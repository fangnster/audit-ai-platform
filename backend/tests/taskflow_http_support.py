"""Synthetic live-HTTP fixtures. No dependency overrides or in-process transport."""

import os
import secrets
import time
import uuid

import httpx

from app.services.task_flow import fingerprint


class HttpLab:
    def __init__(self):
        self.client = httpx.Client(
            base_url=os.environ["AUDIT_FLOW_BASE_URL"], trust_env=False, timeout=6
        )
        self.users = {}
        self.payload = {
            "evidence_sha256": fingerprint("synthetic control evidence"),
            "delta_raw": "1250000",
            "decimals": 6,
            "policy_version": "p1",
            "template_version": "t1",
            "model_config_version": "fixture-no-model-v1",
        }

    def register(self, name):
        email = f"flow-{uuid.uuid4().hex}@example.com"
        password = secrets.token_hex(12)
        response = self.client.post(
            "/api/v1/auth/register",
            json={
                "email": email,
                "name": "Synthetic " + name,
                "password": password,
                "password_confirm": password,
            },
        )
        response.raise_for_status()
        user = response.json()
        login = self.client.post(
            "/api/v1/auth/login", data={"username": email, "password": password}
        )
        login.raise_for_status()
        tokens = login.json()
        self.users[name] = {
            "id": user["id"],
            "email": email,
            "password": password,
            "token": tokens["access_token"],
            "refresh": tokens["refresh_token"],
        }
        return self.users[name]

    def request(self, method, path, who="maker", **kwargs):
        headers = kwargs.pop("headers", {})
        if who is not None:
            user = self.users[who] if isinstance(who, str) else who
            headers = {"Authorization": "Bearer " + user["token"], **headers}
        return self.client.request(method, path, headers=headers, **kwargs)

    def case(self, who="maker"):
        response = self.request(
            "POST",
            "/api/v1/cases",
            who,
            json={
                "title": "Synthetic daily control",
                "case_type": "EB1A",
                "client_email": "synthetic@example.com",
            },
        )
        response.raise_for_status()
        return response.json()["id"]

    def add(self, case, name, role, who="maker"):
        return self.request(
            "POST",
            f"/api/v1/cases/{case}/members",
            who,
            json={"user_id": self.users[name]["id"], "role": role},
        )

    @staticmethod
    def path(case, task=None):
        return f"/api/v1/cases/{case}/task-flow" + ("/" + task if task else "")

    def submit(self, case, *, who="maker", key=None, payload=None, body=None):
        return self.request(
            "POST",
            self.path(case),
            who,
            headers={"Idempotency-Key": key or uuid.uuid4().hex},
            json=body or {"payload": payload or self.payload},
        )

    def ready(self, case, task, who="maker"):
        end = time.monotonic() + 20
        while time.monotonic() < end:
            response = self.request("GET", self.path(case, task), who)
            response.raise_for_status()
            row = response.json()
            if row["state"] == "review_pending":
                return row
            if row["state"] == "failed":
                raise AssertionError("Synthetic task failed")
            time.sleep(0.1)
        raise AssertionError("Live worker did not produce a draft")

    def review(
        self,
        case,
        task,
        digest,
        *,
        who="reviewer",
        decision="approve",
        reason="Synthetic evidence checked",
    ):
        return self.request(
            "POST",
            self.path(case, task) + "/reviews",
            who,
            json={"artifact_hash": digest, "decision": decision, "reason": reason},
        )
