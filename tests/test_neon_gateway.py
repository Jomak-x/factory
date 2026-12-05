from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
import unittest

from fastapi.testclient import TestClient
import httpx

from factory.neon_budget import BudgetDenied, Lease, NeonBudget
from factory.neon_gateway import create_gateway


CONFIG = {
    "worker_origin": "http://10.55.1.2:8783",
    "upstream_origin": "https://br-example-api.ai.us-east-2.neon.tech",
    "models": {"fixture": {"context_tokens": 1024, "output_tokens": 128,
                           "input_microdollars_per_million": 6_000_000,
                           "output_microdollars_per_million": 1_000_000}},
}


class NeonGatewayTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.budget = NeonBudget(root.name, CONFIG)

    def test_parallel_requests_and_restart_share_one_plan_cap(self):
        restarted = NeonBudget(self.budget.path.parent, CONFIG)
        with self.budget.lease("plan:1", "neon/fixture", 1, time.time() + 30) as first:
            with restarted.lease("plan:1", "neon/fixture", 1, time.time() + 30) as second:
                def reserve(owner, key):
                    try:
                        owner.reserve(key, "fixture", 128)
                        return True
                    except BudgetDenied:
                        return False

                with ThreadPoolExecutor(2) as pool:
                    results = [pool.submit(reserve, owner, lease.key)
                               for owner, lease in ((self.budget, first), (restarted, second))]
                    self.assertEqual(sum(result.result() for result in results), 1)
        with self.assertRaises(BudgetDenied):
            restarted.reserve(first.key, "fixture", 128)
        self.assertFalse(restarted.affords("plan:1", "neon/fixture", 1))

    def test_proxy_prevents_extra_models_and_settles_reported_usage(self):
        calls = []

        def upstream(request):
            calls.append(request)
            self.assertEqual(request.headers["Authorization"], "Bearer fictional-neon-token")
            payload = json.loads(request.content)
            self.assertEqual((payload["model"], payload["max_tokens"]), ("fixture", 128))
            self.assertEqual(payload["stream_options"], {"include_usage": True})
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                content='data: {"usage":{"prompt_tokens":100,"completion_tokens":20}}\n\ndata: [DONE]\n\n')

        with TestClient(create_gateway(self.budget, "fictional-neon-token", transport=httpx.MockTransport(upstream))) as client:
            payload = {"model": "fixture", "stream": True, "max_tokens": 65000,
                       "messages": [{"role": "user", "content": "A test request"}]}
            with self.budget.lease("plan:1", "neon/fixture", 1, time.time() + 30) as lease:
                headers = {"Authorization": f"Bearer {lease.key}"}
                path = "/v1/chat/completions"
                self.assertEqual(client.post(path, json=payload).status_code, 401)
                self.assertEqual(client.post(path, json={**payload, "model": "other"}, headers=headers).status_code, 429)
                self.assertEqual(client.post(path, json={**payload, "n": 2}, headers=headers).status_code, 400)
                self.assertEqual(calls, [])
                response = client.post(path, json=payload, headers=headers)
                self.assertEqual(response.status_code, 200)
                self.assertIn("data: [DONE]", response.text)
                self.assertTrue(self.budget.used(lease))
                self.assertEqual(self.budget.lease_usage(lease), {
                    "model_requests": 1, "usage_reports": 1, "input_tokens": 100, "output_tokens": 20, "total_tokens": 120,
                })
                self.assertEqual(self.budget.remaining("plan:1", 1), 9380)
            self.assertEqual(client.post(path, json=payload, headers=headers).status_code, 429)
            self.assertEqual(len(calls), 1)

    def test_worker_usage_groups_parent_and_delegates_without_counting_another_lease(self):
        reports = [
            {"prompt_tokens": 100, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 15}},
            {"prompt_tokens": 30, "completion_tokens": 12, "prompt_tokens_details": {"cached_tokens": 4}},
            None,
            {"prompt_tokens": 70, "completion_tokens": 2},
        ]

        def upstream(_request):
            report = reports.pop(0)
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                content=f'data: {json.dumps({"usage": report})}\n\ndata: [DONE]\n\n')

        with TestClient(create_gateway(self.budget, "fictional-neon-token", transport=httpx.MockTransport(upstream))) as client:
            payload = {"model": "fixture", "stream": True, "max_tokens": 128,
                       "messages": [{"role": "user", "content": "A test request"}]}
            with self.budget.lease("plan:1", "neon/fixture", 10, time.time() + 30) as first, (
                self.budget.lease("plan:1", "neon/fixture", 10, time.time() + 30)
            ) as second:
                for lease in (first, first, first, second):
                    response = client.post("/v1/chat/completions", json=payload,
                                           headers={"Authorization": f"Bearer {lease.key}"})
                    self.assertEqual(response.status_code, 200)
                self.assertEqual(self.budget.lease_usage(first), {
                    "model_requests": 3, "usage_reports": 2, "input_tokens": 130, "output_tokens": 32,
                    "total_tokens": 162, "cached_input_tokens": 19,
                })
                self.assertEqual(self.budget.lease_usage(second), {
                    "model_requests": 1, "usage_reports": 1, "input_tokens": 70, "output_tokens": 2, "total_tokens": 72,
                })
                charge_for_missing_usage = self.budget.config.models["fixture"].price(1024, 128)
                self.assertEqual(self.budget.remaining("plan:1", 10), 100_000 - (1234 + charge_for_missing_usage))

    def test_migrates_live_lease_without_inventing_historical_usage(self):
        with TemporaryDirectory() as root:
            lease = Lease("fixture", CONFIG["worker_origin"], "fixture-key", 1024, 128)
            with sqlite3.connect(Path(root) / self.budget.path.name) as db:
                db.execute("""CREATE TABLE leases (
                    token TEXT PRIMARY KEY, scope TEXT, model TEXT, expires REAL, config_digest TEXT,
                    requests INTEGER DEFAULT 0)""")
                db.execute("INSERT INTO leases VALUES (?,?,?,?,?,?)",
                           (sha256(lease.key.encode()).hexdigest(), "plan:1", lease.model, time.time() + 30,
                            self.budget.config_digest, 2))
            migrated = NeonBudget(root, CONFIG)
            self.assertEqual(migrated.lease_usage(lease), {"model_requests": 2, "usage_reports": 0})
