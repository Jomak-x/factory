import asyncio
from io import BytesIO
from concurrent.futures import ThreadPoolExecutor
from email.utils import formatdate
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

from fastapi.testclient import TestClient
import httpx
from starlette.requests import ClientDisconnect

from factory.accounts import AccountPause, AccountRoutes
from factory.neon_budget import BudgetDenied, Lease, NeonBudget, NeonGatewayUnavailable, SETTLEMENT_GRACE_SECONDS
from factory.neon_gateway import NeonStream, create_gateway
from factory.omnigent_runner import OmnigentRunner


CONFIG = {
    "worker_origin": "http://10.55.1.2:8783",
    "upstream_origin": "https://br-example-api.ai.us-east-2.neon.tech",
    "models": {"fixture": {"context_tokens": 1024, "output_tokens": 128,
                           "input_microdollars_per_million": 6_000_000,
                           "output_microdollars_per_million": 1_000_000}},
}
REQUEST = {"model": "fixture", "stream": True, "max_tokens": 128,
           "messages": [{"role": "user", "content": "A test request"}]}
PROXY_PATH = "/v1/chat/completions"


async def post_gateway(app, key):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        return await client.post(PROXY_PATH, json=REQUEST, headers={"Authorization": f"Bearer {key}"})


async def post_until_disconnect(app, key, disconnect, *, send=None):
    scope = {"type": "http", "method": "POST", "path": PROXY_PATH, "query_string": b"", "headers": [
        (b"authorization", f"Bearer {key}".encode()),
        (b"content-type", b"application/json"),
    ]}
    if send is not None:
        scope["asgi"] = {"spec_version": "2.4"}
    body = json.dumps(REQUEST).encode()

    async def receive():
        nonlocal body
        if body:
            message = {"type": "http.request", "body": body, "more_body": False}
            body = b""
            return message
        await disconnect.wait()
        return {"type": "http.disconnect"}

    await asyncio.wait_for(app(scope, receive, send or AsyncMock()), timeout=2)


class NeonGatewayTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.budget = NeonBudget(root.name, CONFIG)

    def test_matching_socket_health_attests_capabilities_independently(self):
        budget = NeonBudget(self.budget.path.parent, {**CONFIG, "socket_path": "/private/tmp/neon-test.sock"})
        app = create_gateway(budget, "fictional-neon-token")
        with TestClient(app) as client:
            health = client.get("/healthz")
        self.assertEqual(health.status_code, 204)
        config = b"x-factory-neon-config: " + health.headers["x-factory-neon-config"].encode()
        capability = b"x-factory-neon-retry: " + health.headers["x-factory-neon-retry"].encode()
        self.assertEqual(capability, b"x-factory-neon-retry: pre-stream-429-v1")
        extension = b"x-factory-neon-cap-extension: " + health.headers["x-factory-neon-cap-extension"].encode()
        self.assertEqual(extension, b"x-factory-neon-cap-extension: per-lease-v1")
        for headers, expected, extended in (
            ([config, capability, extension], True, True),
            ([extension, capability, config], True, True),
            ([config, capability], True, False),
            ([config, b"x-factory-neon-cap-extension: unknown"], False, False),
            ([config], False, False),
            ([extension, capability, b"x-factory-neon-config: wrong"], None, False),
        ):
            with self.subTest(headers=headers), patch("factory.neon_budget.socket.socket") as sock:
                connection = sock.return_value.__enter__.return_value
                wire = b"HTTP/1.0 204 No Content\r\n" + b"\r\n".join(headers) + b"\r\n\r\n"
                connection.makefile.side_effect = lambda *_: BytesIO(wire)
                self.assertEqual(budget.supports_cap_extension(), extended)
                if expected is None:
                    with self.assertRaises(BudgetDenied), budget.lease("health", "neon/fixture", 1, time.time() + 30):
                        self.fail("Mismatched gateway configuration admitted a lease")
                else:
                    with budget.lease("health", "neon/fixture", 1, time.time() + 30) as lease:
                        if expected:
                            self.assertIs(lease.worker_config()["gateway_retries_429"], True)
                        else:
                            self.assertNotIn("gateway_retries_429", lease.worker_config())
                connection.connect.assert_called_with(budget.config.socket_path)

    def test_older_gateway_allows_base_budget_but_pauses_before_minting_raised_lease(self):
        budget = NeonBudget(self.budget.path.parent, {**CONFIG, "socket_path": "/private/tmp/neon-test.sock"})
        wire = (f"HTTP/1.0 204 No Content\r\nx-factory-neon-config: {budget.config_digest}\r\n"
                "x-factory-neon-retry: pre-stream-429-v1\r\n\r\n").encode()
        account = SimpleNamespace(route=SimpleNamespace(provider="neon"), policy=SimpleNamespace(neon_budget=budget),
                                  budget_scope="plan:1", model="neon/fixture", neon_cap_cents=2,
                                  original_neon_cap_cents=1, snapshot={})
        runner = object.__new__(OmnigentRunner)
        runner.split_codex = runner.subscription_split = False
        runner.timeout = 10
        with patch("factory.neon_budget.socket.socket") as sock:
            sock.return_value.__enter__.return_value.makefile.side_effect = lambda *_: BytesIO(wire)
            self.assertTrue(budget.ready())
            self.assertFalse(budget.supports_cap_extension())
            with budget.lease("plan:1", account.model, 1, time.time() + 30) as original:
                budget.reserve(original.key, "fixture", 128)
                self.assertTrue(budget.affords("plan:1", account.model, 2, original_cap_cents=1))
                with self.assertRaises(NeonGatewayUnavailable), budget.lease(
                    "plan:1", account.model, 2, time.time() + 30, original_cap_cents=1,
                ):
                    self.fail("An older gateway admitted a raised lease")
                with patch.object(runner, "_build") as build, self.assertRaises(AccountPause) as paused:
                    runner.build(None, "Approved task", lambda: False, account=account)
                self.assertEqual(paused.exception.reason, "neon_gateway")
                build.assert_not_called()
                with budget.write() as db:
                    self.assertEqual(db.execute("SELECT cap, reserved FROM budget").fetchall(), [(10_000, 6_272)])
                    self.assertEqual(db.execute("SELECT approved_cap FROM leases").fetchall(), [(10_000,)])

    def test_raised_lease_worker_failure_checks_current_gateway_capability(self):
        budget = self.budget
        account = SimpleNamespace(route=SimpleNamespace(provider="neon"), policy=SimpleNamespace(neon_budget=budget),
                                  budget_scope="plan:1", model="neon/fixture", neon_cap_cents=2,
                                  original_neon_cap_cents=1, snapshot={"route_id": "paid"})
        runner = object.__new__(OmnigentRunner)
        runner.split_codex = runner.subscription_split = False
        runner.timeout = 10
        runner.control = Mock()
        runner.control.state.return_value = {"state": "fenced"}
        runner.fence = Mock()
        runner.cancellable = AsyncMock(side_effect=RuntimeError("worker request failed"))
        root = budget.path.parent
        workspace = root / "candidate"
        workspace.mkdir()
        (workspace / "verified").write_text("same candidate")
        with budget.lease("plan:1", account.model, 1, time.time() + 30) as original:
            budget.reserve(original.key, "fixture", 128)
        for supports_raise in (False, True):
            with self.subTest(supports_raise=supports_raise):
                job = root / "job"
                job.mkdir()
                runner.control.create.return_value = job
                with patch.object(budget, "gateway_health", side_effect=[
                    (True, True, True), (True, True, supports_raise),
                ]):
                    if supports_raise:
                        error = self.assertRaisesRegex(RuntimeError, "reviewer failed")
                    else:
                        error = self.assertRaises(AccountPause)
                    with error as caught:
                        runner.build(workspace, "Review", lambda: False, account=account,
                                     role="reviewer", read_only=True)
                if not supports_raise:
                    self.assertEqual(caught.exception.reason, "neon_gateway")
                    self.assertEqual(caught.exception.snapshot, account.snapshot)
                self.assertEqual((workspace / "verified").read_text(), "same candidate")
                self.assertFalse(job.exists())
        self.assertEqual(runner.fence.call_count, 2)

    def test_legacy_gateway_binds_original_affordable_sibling_and_recovers_the_raised_receipt(self):
        models = CONFIG["models"]
        budget = NeonBudget(self.budget.path.parent, {
            **CONFIG, "socket_path": "/private/tmp/neon-test.sock", "models": {
                **models, "costly": {**models["fixture"], "input_microdollars_per_million": 12_000_000},
            },
        })
        accounts = AccountRoutes({"routes": [
            {"id": "codex", "label": "Included", "kind": "subscription", "agent_id": "codex",
             "codex_socket": "/private/tmp/test-codex.sock"},
            {"id": "neon", "label": "Paid", "kind": "paid", "agent_id": "pi", "provider": "neon"},
        ]})
        accounts.neon_budget = budget
        fixture = {"route": "neon", "model": "neon/fixture"}
        costly = {"route": "neon", "model": "neon/costly"}
        receipt = {"neon_cap_cents": 2, "original_neon_cap_cents": 1, "roles": {"builder": fixture},
                   "model_tiers": {"neon/costly": "routine"}, "candidates": {"builder": [costly, fixture]}}
        context = {"project_id": "plan", "revision": 1, "run_id": "sibling"}
        wire = f"HTTP/1.0 204 No Content\r\nx-factory-neon-config: {budget.config_digest}\r\n".encode()
        with patch("factory.neon_budget.socket.socket") as sock:
            response = wire + b"\r\n"
            sock.return_value.__enter__.return_value.makefile.side_effect = lambda *_: BytesIO(response)
            with patch.object(budget, "gateway_health", side_effect=[(True, False, False), (False, False, False)]) as health:
                original = accounts.bind_approved_role(receipt, "builder", **context)
                self.assertEqual((original.neon_cap_cents, original.original_neon_cap_cents), (1, None))
                health.assert_called_once_with()
                with self.assertRaises(AccountPause) as offline:
                    accounts.bind_approved_role(receipt, "builder", **context)
                self.assertEqual((offline.exception.reason, offline.exception.snapshot["status"]),
                                 ("neon_gateway", "unavailable"))
            with self.assertRaises(AccountPause) as explicit:
                accounts.bind_approved_role(receipt, "builder", require_raised=True, **context)
            self.assertEqual(explicit.exception.reason, "neon_gateway")
            fallback, _ = accounts.bind_smart_role(receipt, "builder", {"title": "Fix the label"}, **context)
            self.assertEqual((fallback.model, fallback.budget_scope, fallback.neon_cap_cents,
                              fallback.original_neon_cap_cents), ("neon/fixture", "plan:1", 1, None))
            with budget.lease(fallback.budget_scope, fallback.model, fallback.neon_cap_cents, time.time() + 30) as lease:
                budget.reserve(lease.key, "fixture", 128)
                with self.assertRaises(AccountPause) as exhausted:
                    accounts.bind_approved_role(receipt, "builder", **context)
                self.assertEqual(exhausted.exception.reason, "neon_gateway")
                with budget.write() as db:
                    self.assertEqual(db.execute("SELECT cap, reserved FROM budget").fetchall(), [(10_000, 6_272)])
                    self.assertEqual(db.execute("SELECT approved_cap FROM leases").fetchall(), [(10_000,)])
                response = wire + b"x-factory-neon-cap-extension: per-lease-v1\r\n\r\n"
                raised = accounts.bind_approved_role(receipt, "builder", **context)
                self.assertEqual((raised.budget_scope, raised.neon_cap_cents, raised.original_neon_cap_cents),
                                 (fallback.budget_scope, 2, 1))
                self.assertEqual(budget.remaining(raised.budget_scope, 2), 20_000 - 6_272)
                with budget.lease(raised.budget_scope, raised.model, raised.neon_cap_cents, time.time() + 30,
                                  **OmnigentRunner.neon_grant(raised)) as approved:
                    budget.reserve(approved.key, "fixture", 128)
                    with self.assertRaises(BudgetDenied):
                        budget.reserve(lease.key, "fixture", 128)
            self.assertEqual(budget.remaining(raised.budget_scope, 2), 20_000 - 2 * 6_272)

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

    def test_required_cap_rounds_up_against_the_original_scope_without_reserving(self):
        budget = self.budget
        model = "neon/fixture"
        with budget.lease("plan:1", model, 2, time.time() + 30) as lease:
            for _ in range(2):
                budget.reserve(lease.key, "fixture", 128)
            self.assertEqual(budget.required_cap_cents("plan:1", model, original_cap_cents=2), 2)

            # Another request fits under the ceiling but raises the following quote above it.
            budget.reserve(lease.key, "fixture", 128)
            self.assertEqual(budget.required_cap_cents("plan:1", model, original_cap_cents=2), 3)
            self.assertFalse(budget.affords("plan:1", model, 2))
            self.assertTrue(budget.affords("plan:1", model, 3, original_cap_cents=2))
            self.assertIsNone(budget.required_cap_cents("plan:1", model, original_cap_cents=3))
            self.assertEqual(budget.required_cap_cents("plan:2", model, original_cap_cents=2), 1)
            with budget.write() as db:
                self.assertEqual(db.execute("SELECT scope,cap,reserved FROM budget").fetchall(),
                                 [("plan:1", 20_000, 18_816)])
                self.assertEqual(db.execute("SELECT requests FROM leases").fetchall(), [(3,)])

    def test_one_balance_prices_multiple_models_after_the_ledger_changes(self):
        budget = self.budget
        spec = budget.config.models["fixture"]
        costly = spec.model_copy(update={"input_microdollars_per_million": 18_000_000})
        with budget.lease("plan:1", "neon/fixture", 2, time.time() + 30) as lease:
            snapshot = budget.balance_snapshot("plan:1", original_cap_cents=2)
            self.assertEqual(snapshot.cap_requirements(spec), (1, 1))
            budget.reserve(lease.key, "fixture", 128)
            self.assertEqual(snapshot.cap_requirements(costly), (2, 2))
            later = budget.balance_snapshot("plan:1", original_cap_cents=2)
            self.assertEqual(later.cap_requirements(spec), (2, 1))
            self.assertEqual(later.cap_requirements(costly), (3, 2))

    def test_only_active_upstream_requests_show_as_refundable_holds(self):
        budget = self.budget
        for case, upstream_reply, expected_status, final_required in (
            ("reported", 'data: {"usage":{"prompt_tokens":100,"completion_tokens":20}}\n\ndata: [DONE]\n\n', 200, 1),
            ("missing", "data: [DONE]\n\n", 200, 2),
            ("invalid", 'data: {"usage":{"prompt_tokens":1025,"completion_tokens":20}}\n\ndata: [DONE]\n\n', 200, 2),
            ("rate-limited", None, 429, 2),
            ("unreachable", None, 502, 2),
        ):
            def upstream(request):
                self.assertEqual(budget.cap_requirements(case, "neon/fixture", original_cap_cents=1), (2, 1))
                if expected_status == 429:
                    return httpx.Response(429, headers={"Retry-After": "120"})
                if expected_status == 502:
                    raise httpx.ConnectError("fixture offline", request=request)
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=upstream_reply)

            with self.subTest(case=case), budget.lease(case, "neon/fixture", 1, time.time() + 30) as lease:
                app = create_gateway(budget, "fictional-neon-token", transport=httpx.MockTransport(upstream))
                response = asyncio.run(post_gateway(app, lease.key))
                self.assertEqual(response.status_code, expected_status)
                self.assertEqual(budget.cap_requirements(case, "neon/fixture", original_cap_cents=1),
                                 (final_required, final_required))
                self.assertEqual(budget.remaining(case, 1), 9_380 if case == "reported" else 3_728)

    def test_disconnect_before_settlement_dispatch_preserves_reported_refund(self):
        budget = self.budget
        def upstream(_request):
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=(
                'data: {"usage":{"prompt_tokens":100,"completion_tokens":20}}\n\ndata: [DONE]\n\n'
            ))
        app = create_gateway(budget, "fictional-neon-token", transport=httpx.MockTransport(upstream))

        async def exercise(lease):
            loop = asyncio.get_running_loop()
            with ThreadPoolExecutor(max_workers=1) as pool:
                loop.set_default_executor(pool)
                release = Event()
                busy = pool.submit(release.wait)
                queued = asyncio.Event()
                submit = pool.submit
                def queue_settlement(*args, **kwargs):
                    future = submit(*args, **kwargs)
                    queued.set()
                    return future

                closing = asyncio.Event()
                init_stream = NeonStream.__init__
                def watch_cleanup(stream, content, close):
                    async def cleanup():
                        closing.set()
                        await close()
                    init_stream(stream, content, cleanup)

                with (patch.object(NeonStream, "__init__", watch_cleanup),
                      patch.object(pool, "submit", side_effect=queue_settlement),
                      patch.object(budget, "settle", wraps=budget.settle) as settle):
                    turn = asyncio.create_task(post_gateway(app, lease.key))
                    try:
                        await asyncio.wait_for(queued.wait(), 2)
                        turn.cancel()
                        await asyncio.wait_for(closing.wait(), 2)
                        settle.assert_not_called()
                    finally:
                        release.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await turn
                    await asyncio.wrap_future(busy)
                    settle.assert_called_once()
                    self.assertEqual(settle.call_args.args[4], {"prompt_tokens": 100, "completion_tokens": 20})

        with budget.lease("cancelled", "neon/fixture", 1, time.time() + 30) as lease:
            asyncio.run(exercise(lease))
        self.assertEqual(budget.remaining("cancelled", 1), 9_380)

    def test_gateway_health_responds_while_settlement_waits_for_sqlite(self):
        budget = self.budget

        async def exercise(lease):
            settling = asyncio.Event()
            loop = asyncio.get_running_loop()
            settle = budget.settle
            def record_settlement(*args, **kwargs):
                loop.call_soon_threadsafe(settling.set)
                return settle(*args, **kwargs)

            lock = sqlite3.connect(budget.path)
            def upstream(_request):
                lock.execute("BEGIN IMMEDIATE")
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=(
                    'data: {"usage":{"prompt_tokens":100,"completion_tokens":20}}\n\ndata: [DONE]\n\n'
                ))

            app = create_gateway(budget, "fictional-neon-token", transport=httpx.MockTransport(upstream))
            with patch.object(budget, "settle", side_effect=record_settlement) as attempted:
                turn = asyncio.create_task(post_gateway(app, lease.key))
                try:
                    await asyncio.wait_for(settling.wait(), 2)
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
                        health = await asyncio.wait_for(client.get("/healthz"), 2)
                    self.assertEqual(health.status_code, 204)
                    self.assertFalse(turn.done())
                finally:
                    lock.close()
                    response = await turn
                self.assertIn("data: [DONE]", response.text)
                attempted.assert_called_once()

        with budget.lease("plan", "neon/fixture", 1, time.time() + 30) as lease:
            asyncio.run(exercise(lease))
        self.assertEqual(budget.remaining("plan", 1), 9_380)

    def test_sqlite_settlement_failure_preserves_gateway_status_and_booked_charge(self):
        budget = self.budget
        with budget.write() as db:
            db.execute("""CREATE TRIGGER fail_settlement BEFORE UPDATE OF pending ON leases
                          WHEN NEW.pending<OLD.pending BEGIN SELECT RAISE(ABORT,'private fixture detail'); END""")
        for upstream_status, expected in ((429, 429), (503, 502), (200, 200)):
            def upstream(_request):
                if upstream_status == 429:
                    return httpx.Response(429, headers={"Retry-After": "120"})
                if upstream_status == 503:
                    return httpx.Response(503)
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=(
                    'data: {"usage":{"prompt_tokens":100,"completion_tokens":20}}\n\ndata: [DONE]\n\n'
                ))

            scope = f"plan:{upstream_status}"
            with self.subTest(status=upstream_status), budget.lease(scope, "neon/fixture", 1, time.time() + 30) as lease:
                app = create_gateway(budget, "fictional-neon-token", transport=httpx.MockTransport(upstream))
                with self.assertLogs("factory.neon_gateway", "WARNING") as logs:
                    response = asyncio.run(post_gateway(app, lease.key))
                self.assertEqual(response.status_code, expected)
                if expected == 429:
                    self.assertEqual(response.headers.get("X-Should-Retry"), "false")
                if expected == 200:
                    self.assertIn("data: [DONE]", response.text)
                self.assertEqual(logs.output, ["WARNING:factory.neon_gateway:Could not record Neon request settlement"])
                self.assertNotIn("private fixture detail", response.text)
                self.assertEqual(budget.remaining(scope, 1), 3_728)
            with patch("factory.neon_budget.time.time", return_value=time.time() + SETTLEMENT_GRACE_SECONDS + 1):
                self.assertEqual(budget.cap_requirements(scope, "neon/fixture", original_cap_cents=1), (2, 2))

    def test_late_settlement_after_close_or_expiry_preserves_quote_and_revocation(self):
        budget = self.budget
        for case in ("closed", "expired"):
            with self.subTest(case=case), patch("factory.neon_budget.time.time", return_value=100) as clock:
                with budget.lease(case, "neon/fixture", 1, 130) as lease:
                    scope, charge, maximum = budget.reserve(lease.key, "fixture", 128)
                    if case == "expired":
                        clock.return_value = 135
                with budget.lease("other", "neon/fixture", 1, 200):
                    self.assertFalse(budget.lease_is_active(lease.key, "fixture"))
                    with self.assertRaises(BudgetDenied):
                        budget.reserve(lease.key, "fixture", 128)
                    self.assertEqual(budget.cap_requirements(case, "neon/fixture", original_cap_cents=1), (2, 1))
                    self.assertFalse(budget.affords(case, "neon/fixture", 1))
                    if case == "expired":
                        clock.return_value += SETTLEMENT_GRACE_SECONDS
                        self.assertEqual(budget.cap_requirements(case, "neon/fixture", original_cap_cents=1), (2, 2))
                    budget.settle(scope, charge, "fixture", maximum, {"prompt_tokens": 100, "completion_tokens": 20},
                                  lease_key=lease.key)
                    self.assertEqual(budget.cap_requirements(case, "neon/fixture", original_cap_cents=1), (1, 1))
                    self.assertEqual(budget.remaining(case, 1), 9_380)

    def test_only_recent_outstanding_holds_count_as_refundable(self):
        budget = self.budget
        with budget.lease("plan:1", "neon/fixture", 2, time.time() + 30) as first, (
            budget.lease("plan:1", "neon/fixture", 2, time.time() + 30)
        ) as second:
            for lease in (first, second):
                budget.reserve(lease.key, "fixture", 128)
            self.assertEqual(budget.cap_requirements("plan:1", "neon/fixture", original_cap_cents=2), (2, 1))
            with budget.write() as db:
                db.execute("UPDATE leases SET expires=0 WHERE token=?", (sha256(first.key.encode()).hexdigest(),))
            self.assertEqual(budget.cap_requirements("plan:1", "neon/fixture", original_cap_cents=2), (2, 2))
        self.assertEqual(budget.cap_requirements("plan:1", "neon/fixture", original_cap_cents=2), (2, 2))
        self.assertEqual(budget.remaining("plan:1", 2), 7_456)

    def test_finishing_one_request_keeps_concurrent_holds_on_the_same_lease(self):
        budget = self.budget
        with budget.lease("plan:1", "neon/fixture", 2, time.time() + 30) as lease:
            scope, charge, maximum = budget.reserve(lease.key, "fixture", 128)
            budget.reserve(lease.key, "fixture", 128)
            budget.settle(scope, charge, "fixture", maximum, {"prompt_tokens": 100, "completion_tokens": 20},
                          lease_key=lease.key)
            self.assertEqual(budget.cap_requirements(scope, "neon/fixture", original_cap_cents=2), (2, 1))
            budget.settle(scope, charge, "fixture", maximum, None, lease_key=lease.key)
            self.assertEqual(budget.cap_requirements(scope, "neon/fixture", original_cap_cents=2), (2, 2))

    def test_extended_lease_admits_requests_only_within_its_own_ceiling(self):
        calls = []
        def upstream(request):
            calls.append(request)
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content="data: [DONE]\n\n")

        budget = NeonBudget(self.budget.path.parent, {**CONFIG, "socket_path": "/private/tmp/neon-test.sock"})
        app = create_gateway(budget, "fictional-neon-token", transport=httpx.MockTransport(upstream))
        scope = "plan:1"
        expires = time.time() + 30
        with TestClient(app) as client:
            health = client.get("/healthz")
            wire = b"HTTP/1.0 204 No Content\r\n" + b"".join(
                name + b": " + value + b"\r\n" for name, value in health.headers.raw
            ) + b"\r\n"
            with patch("factory.neon_budget.socket.socket") as sock:
                sock.return_value.__enter__.return_value.makefile.side_effect = lambda *_: BytesIO(wire)

                def request(key):
                    return client.post(PROXY_PATH, json=REQUEST, headers={"Authorization": "Bearer " + key}).status_code

                with budget.lease(scope, "neon/fixture", 1, expires) as original:
                    # A live lease issued by the previous controller lacks the new column.
                    with budget.write() as db:
                        db.execute("UPDATE leases SET approved_cap=NULL")
                    self.assertEqual(request(original.key), 200)
                    with budget.lease(scope, "neon/fixture", 2, expires, original_cap_cents=1) as raised:
                        self.assertEqual(request(original.key), 429)
                        with ThreadPoolExecutor(3) as pool:
                            results = list(pool.map(request, [raised.key] * 3))
                        self.assertEqual(sorted(results), [200, 200, 429])
                        self.assertEqual(request(original.key), 429)
        self.assertEqual(budget.remaining(scope, 1), 0)
        self.assertEqual(budget.remaining(scope, 2), 20_000 - 3 * 6_272)
        self.assertEqual(len(calls), 3)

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

    def test_upstream_rate_limit_retries_same_request_on_one_reservation(self):
        responses = iter((
            httpx.Response(429, headers={"Retry-After": "10"}, text="private provider detail"),
            httpx.Response(429, text="private provider detail"),
            httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                           content='data: {"usage":{"prompt_tokens":100,"completion_tokens":20}}\n\ndata: [DONE]\n\n'),
        ))
        requests = []
        elapsed = 0

        async def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        def upstream(request):
            requests.append(request.content)
            self.assertEqual(request.headers["Authorization"], "Bearer fictional-neon-token")
            self.assertEqual(self.budget.lease_usage(lease), {"model_requests": 1, "usage_reports": 0})
            return next(responses)

        app = create_gateway(self.budget, "fictional-neon-token", transport=httpx.MockTransport(upstream))
        clock = SimpleNamespace(monotonic=lambda: elapsed, time=time.time)
        with (
            self.budget.lease("plan:1", "neon/fixture", 1, time.time() + 30) as lease,
            patch("factory.neon_gateway.time", clock),
            patch("factory.neon_gateway.sleep", side_effect=advance) as sleep,
        ):
            response = asyncio.run(post_gateway(app, lease.key))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(requests), 3)
            self.assertTrue(all(body == requests[0] for body in requests))
            self.assertEqual(sleep.await_args_list, [call(10), call(2)])
            self.assertEqual(self.budget.lease_usage(lease), {
                "model_requests": 1, "usage_reports": 1, "input_tokens": 100, "output_tokens": 20, "total_tokens": 120,
            })
            self.assertEqual(self.budget.remaining("plan:1", 1), 9380)

    def test_exhausted_or_long_retry_is_safe_and_keeps_the_full_reservation(self):
        for headers, delays in (
            ((None, None, None), [call(1), call(2)]),
            (("120",), []),
            ((formatdate(time.time() + 120, usegmt=True),), []),
            (("59", "2"), [call(59)]),
        ):
            with self.subTest(headers=headers):
                elapsed = 0

                async def advance(seconds):
                    nonlocal elapsed
                    elapsed += seconds

                upstream = unittest.mock.Mock(side_effect=[
                    httpx.Response(429, headers={"Retry-After": header} if header else {},
                                   text="private provider detail") for header in headers
                ])
                scope = f"plan:{headers[0]}"
                app = create_gateway(self.budget, "fictional-neon-token", transport=httpx.MockTransport(upstream))
                clock = SimpleNamespace(monotonic=lambda: elapsed, time=time.time)
                with (
                    self.budget.lease(scope, "neon/fixture", 1, time.time() + 90) as lease,
                    patch("factory.neon_gateway.time", clock),
                    patch("factory.neon_gateway.sleep", side_effect=advance) as sleep,
                ):
                    response = asyncio.run(post_gateway(app, lease.key))
                    self.assertEqual(response.status_code, 429)
                    self.assertEqual(response.headers.get("X-Should-Retry"), "false")
                    self.assertEqual(response.json(), {
                        "detail": "Neon temporarily rate limited this request. Try again shortly.",
                    })
                    self.assertEqual(upstream.call_count, len(headers))
                    self.assertEqual(sleep.await_args_list, delays)
                    self.assertEqual(self.budget.lease_usage(lease), {"model_requests": 1, "usage_reports": 0})
                    self.assertEqual(self.budget.remaining(scope, 1), 3728)

    def test_retry_admitted_before_window_keeps_normal_response_timeout(self):
        calls = []

        async def post_with_virtual_time(lease):
            loop = asyncio.get_running_loop()
            wall_clock = loop.time
            elapsed = 0

            def monotonic():
                return wall_clock() + elapsed

            async def advance(seconds):
                nonlocal elapsed
                elapsed += seconds
                await asyncio.sleep(0)
                await asyncio.sleep(0)

            async def upstream(request):
                calls.append(request)
                if len(calls) == 1:
                    return httpx.Response(429, headers={"Retry-After": "59"})
                await advance(5)
                return httpx.Response(
                    200, headers={"Content-Type": "text/event-stream"},
                    content='data: {"usage":{"prompt_tokens":100,"completion_tokens":20}}\n\ndata: [DONE]\n\n',
                )

            app = create_gateway(self.budget, "fictional-neon-token", transport=httpx.MockTransport(upstream))
            clock = SimpleNamespace(monotonic=monotonic, time=time.time)
            with patch.object(loop, "time", monotonic), patch("factory.neon_gateway.time", clock), (
                patch("factory.neon_gateway.sleep", advance)
            ):
                return await post_gateway(app, lease.key)

        with self.budget.lease("plan:1", "neon/fixture", 1, time.time() + 120) as lease:
            response = asyncio.run(post_with_virtual_time(lease))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[-1].extensions["timeout"]["read"], 45)
            self.assertEqual(self.budget.lease_usage(lease), {
                "model_requests": 1, "usage_reports": 1, "input_tokens": 100, "output_tokens": 20, "total_tokens": 120,
            })
            self.assertEqual(self.budget.remaining("plan:1", 1), 9380)

    def test_transport_failure_after_retry_is_not_retried(self):
        upstream = unittest.mock.Mock(side_effect=[
            httpx.Response(429, headers={"Retry-After": "0"}),
            httpx.ReadTimeout("private transport detail"),
        ])
        app = create_gateway(self.budget, "fictional-neon-token", transport=httpx.MockTransport(upstream))
        with self.budget.lease("plan:1", "neon/fixture", 1, time.time() + 30) as lease:
            response = asyncio.run(post_gateway(app, lease.key))
            self.assertEqual(response.status_code, 502)
            self.assertEqual(response.json(), {"detail": "Neon could not be reached"})
            self.assertEqual(upstream.call_count, 2)
            self.assertEqual(self.budget.lease_usage(lease), {"model_requests": 1, "usage_reports": 0})
            self.assertEqual(self.budget.remaining("plan:1", 1), 3728)

    def test_disconnected_rate_limit_body_preserves_safe_429_without_retry(self):
        class BrokenBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'{"message":"private provider detail'
                raise httpx.ReadError("private transport detail")

        upstream = unittest.mock.Mock(return_value=httpx.Response(
            429, headers={"Content-Type": "application/json", "Retry-After": "0"}, stream=BrokenBody(),
        ))
        app = create_gateway(self.budget, "fictional-neon-token", transport=httpx.MockTransport(upstream))
        with self.budget.lease("plan:1", "neon/fixture", 1, time.time() + 30) as lease:
            response = asyncio.run(post_gateway(app, lease.key))
            self.assertEqual(response.status_code, 429)
            self.assertEqual(response.headers.get("X-Should-Retry"), "false")
            self.assertNotIn("private", response.text)
            upstream.assert_called_once()
            self.assertEqual(self.budget.remaining("plan:1", 1), 3728)

    def test_explicit_upstream_blocks_do_not_retry_or_expose_provider_details(self):
        cases = (
            ({"X-Should-Retry": "false", "Retry-After": "0"}, {}),
            ({}, {"error_code": "REQUEST_LIMIT_EXCEEDED"}),
            ({"Retry-After": "0"}, {"unavailable_reason": "credits_required"}),
        )
        for index, (headers, error) in enumerate(cases):
            with self.subTest(headers=headers, error=error):
                upstream = unittest.mock.Mock(return_value=httpx.Response(
                    429, headers=headers, json={**error, "message": "private provider detail"},
                ))
                app = create_gateway(self.budget, "fictional-neon-token", transport=httpx.MockTransport(upstream))
                with self.budget.lease(f"plan:{index}", "neon/fixture", 1, time.time() + 30) as lease:
                    response = asyncio.run(post_gateway(app, lease.key))
                    self.assertEqual(response.status_code, 429)
                    self.assertEqual(response.headers.get("X-Should-Retry"), "false")
                    self.assertNotIn("private provider detail", response.text)
                    upstream.assert_called_once()

    def test_expired_lease_stops_retry(self):
        requests = []

        def upstream(request):
            requests.append(request)
            with self.budget.write() as db:
                db.execute("UPDATE leases SET expires=0")
            return httpx.Response(429, headers={"Retry-After": "0"})

        app = create_gateway(self.budget, "fictional-neon-token", transport=httpx.MockTransport(upstream))
        with self.budget.lease("plan:1", "neon/fixture", 1, time.time() + 30) as lease:
            self.assertEqual(asyncio.run(post_gateway(app, lease.key)).status_code, 429)
            self.assertEqual(len(requests), 1)
            self.assertEqual(self.budget.remaining("plan:1", 1), 3728)

    def test_downstream_disconnect_cancels_a_long_retry_wait(self):
        upstream = unittest.mock.Mock(return_value=httpx.Response(429, headers={"Retry-After": "45"}))
        app = create_gateway(self.budget, "fictional-neon-token", transport=httpx.MockTransport(upstream))

        async def disconnect_during_backoff(lease):
            backoff_started = asyncio.Event()
            backoff_cancelled = asyncio.Event()

            async def backoff(delay):
                self.assertEqual(delay, 45)
                backoff_started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    backoff_cancelled.set()

            with patch("factory.neon_gateway.sleep", backoff):
                await post_until_disconnect(app, lease.key, backoff_started)
            self.assertTrue(backoff_cancelled.is_set())

        with self.budget.lease("plan:1", "neon/fixture", 1, time.time() + 90) as lease:
            asyncio.run(disconnect_during_backoff(lease))
            upstream.assert_called_once()
            self.assertEqual(self.budget.lease_usage(lease), {"model_requests": 1, "usage_reports": 0})
            self.assertEqual(self.budget.remaining("plan:1", 1), 3728)
            self.assertEqual(self.budget.cap_requirements("plan:1", "neon/fixture", original_cap_cents=1), (2, 2))

    def test_downstream_disconnect_cancels_pending_upstream_headers(self):
        async def disconnect_with_pending_headers(lease, attempts):
            disconnect = asyncio.Event()
            cancelled = asyncio.Event()
            calls = 0

            async def upstream(_request):
                nonlocal calls
                calls += 1
                if calls < attempts:
                    return httpx.Response(429, headers={"Retry-After": "0"})
                disconnect.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()

            app = create_gateway(self.budget, "fictional-neon-token", transport=httpx.MockTransport(upstream))
            await post_until_disconnect(app, lease.key, disconnect)
            self.assertTrue(cancelled.is_set())
            self.assertEqual(calls, attempts)

        for attempts in (1, 2):
            with self.subTest(attempts=attempts):
                scope = f"plan:{attempts}"
                with self.budget.lease(scope, "neon/fixture", 1, time.time() + 30) as lease:
                    asyncio.run(disconnect_with_pending_headers(lease, attempts))
                    self.assertEqual(self.budget.lease_usage(lease), {"model_requests": 1, "usage_reports": 0})
                    self.assertEqual(self.budget.remaining(scope, 1), 3728)

    def test_disconnect_with_completed_headers_discards_and_closes_upstream(self):
        async def disconnect_with_completed_headers(lease):
            disconnect = asyncio.Event()
            closed = asyncio.Event()
            read = asyncio.Event()

            class Stream(httpx.AsyncByteStream):
                async def __aiter__(self):
                    read.set()
                    yield b'data: {"usage":{"prompt_tokens":100,"completion_tokens":20}}\n\ndata: [DONE]\n\n'

                async def aclose(self):
                    closed.set()

            def upstream(_request):
                disconnect.set()
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Stream())

            app = create_gateway(self.budget, "fictional-neon-token", transport=httpx.MockTransport(upstream))
            await post_until_disconnect(app, lease.key, disconnect)
            self.assertTrue(closed.is_set())
            self.assertFalse(read.is_set())

        with self.budget.lease("plan:1", "neon/fixture", 1, time.time() + 30) as lease:
            asyncio.run(disconnect_with_completed_headers(lease))
            self.assertEqual(self.budget.lease_usage(lease), {"model_requests": 1, "usage_reports": 0})
            self.assertEqual(self.budget.remaining("plan:1", 1), 3728)

    def test_disconnect_sending_stream_headers_finishes_the_hold_before_iteration(self):
        async def failed_send(lease):
            read = asyncio.Event()

            class Stream(httpx.AsyncByteStream):
                async def __aiter__(self):
                    read.set()
                    yield b"data: [DONE]\n\n"

            def upstream(_request):
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Stream())

            app = create_gateway(self.budget, "fictional-neon-token", transport=httpx.MockTransport(upstream))
            with self.assertRaises(ClientDisconnect):
                await post_until_disconnect(app, lease.key, asyncio.Event(), send=AsyncMock(side_effect=OSError))
            self.assertFalse(read.is_set())

        with self.budget.lease("plan:1", "neon/fixture", 1, time.time() + 30) as lease:
            asyncio.run(failed_send(lease))
            self.assertEqual(self.budget.cap_requirements("plan:1", "neon/fixture", original_cap_cents=1), (2, 2))
            self.assertEqual(self.budget.remaining("plan:1", 1), 3_728)

    def test_an_incomplete_stream_and_a_local_cap_rejection_do_not_retry(self):
        requests = []

        def upstream(request):
            requests.append(request)
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                  content='data: {"usage":{"prompt_tokens":100,"completion_tokens":20}}\n\n')

        app = create_gateway(self.budget, "fictional-neon-token", transport=httpx.MockTransport(upstream))
        with self.budget.lease("plan:1", "neon/fixture", 1, time.time() + 30) as lease:
            response = asyncio.run(post_gateway(app, lease.key))
            self.assertEqual(response.status_code, 200)
            self.assertIn("prompt_tokens", response.text)
            self.assertEqual(self.budget.lease_usage(lease), {"model_requests": 1, "usage_reports": 0})
            denied = asyncio.run(post_gateway(app, lease.key))
            self.assertEqual(denied.status_code, 429)
            self.assertEqual(denied.headers.get("X-Should-Retry"), "false")
            self.assertIn("approved Neon budget", denied.json()["detail"])
            self.assertEqual(len(requests), 1)
            self.assertEqual(self.budget.remaining("plan:1", 1), 3728)
            self.assertEqual(self.budget.cap_requirements("plan:1", "neon/fixture", original_cap_cents=1), (2, 2))

    def test_migrates_live_lease_without_inventing_historical_usage(self):
        with TemporaryDirectory() as root:
            lease = Lease("fixture", CONFIG["worker_origin"], "fixture-key", 1024, 128)
            with sqlite3.connect(Path(root) / self.budget.path.name) as db:
                db.execute("CREATE TABLE budget(scope TEXT PRIMARY KEY, cap INTEGER, reserved INTEGER DEFAULT 0)")
                db.execute("INSERT INTO budget VALUES ('plan:1',20000,12544)")
                db.execute("""CREATE TABLE leases (
                    token TEXT PRIMARY KEY, scope TEXT, model TEXT, expires REAL, config_digest TEXT,
                    requests INTEGER DEFAULT 0)""")
                db.execute("INSERT INTO leases VALUES (?,?,?,?,?,?)",
                           (sha256(lease.key.encode()).hexdigest(), "plan:1", lease.model, time.time() + 30,
                            self.budget.config_digest, 2))
            migrated = NeonBudget(root, CONFIG)
            self.assertEqual(migrated.lease_usage(lease), {"model_requests": 2, "usage_reports": 0})
            self.assertEqual(migrated.cap_requirements("plan:1", "neon/fixture", original_cap_cents=2), (2, 2))
