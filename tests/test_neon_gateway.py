from concurrent.futures import ThreadPoolExecutor
import json
from tempfile import TemporaryDirectory
import time
import unittest

from fastapi.testclient import TestClient
import httpx

from factory.neon_budget import BudgetDenied, NeonBudget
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
                self.assertEqual(self.budget.remaining("plan:1", 1), 9380)
            self.assertEqual(client.post(path, json=payload, headers=headers).status_code, 429)
            self.assertEqual(len(calls), 1)
