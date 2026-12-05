import json
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from factory.engine import Controller
from scripts.benchmark_sendoff_runs import comparison, complete_usage, delivery_for, read_run, usage_totals, workers_for


def event(kind, seconds, **data):
    return kind, f"2026-12-05T14:00:{seconds:02d}+00:00", data


class SendoffRunBenchmarkTests(TestCase):
    def test_worker_dispatch_only_uses_its_approved_route(self):
        attempt = {"attempt": 0, "round": 1}
        repair, reviewer, rerun = workers_for([
            event("account_route", 0, role="repair", route_id="test-codex", **attempt),
            event("session", 3, role="builder", stage="build", **attempt,
                  skills=[{"name": "ponytail", "digest": "a" * 64, "content": "omit this text"}]),
            event("model_usage", 7, stage="build", usage={"input_tokens": 300}, **attempt),
            event("account_route", 9, role="reviewer", route_id="test-pi", **attempt),
            event("session", 10, role="reviewer", stage="review", **attempt),
            event("model_usage", 14, stage="review", usage={"input_tokens": 200}, **attempt),
            event("session", 18, role="reviewer", stage="review", **attempt),
        ])
        self.assertEqual((repair["role"], repair["route_to_session_ms"], repair["elapsed_ms"]), ("repair", 3000, 4000))
        self.assertEqual(repair["instructions_supplied"], [{"name": "ponytail", "digest": "a" * 64}])
        self.assertEqual((reviewer["route_id"], reviewer["route_to_session_ms"]), ("test-pi", 1000))
        self.assertIsNone(rerun["route_to_session_ms"])

    def test_unscoped_legacy_route_does_not_describe_the_researcher(self):
        research, builder = workers_for([
            event("account_route", 1, route_id="test-codex", attempt=0),
            event("session", 2, role="researcher", stage="build", attempt=0),
            event("research", 19),
            event("session", 20, role="builder", stage="build", attempt=0),
        ])
        self.assertIsNone(research["route_to_session_ms"])
        self.assertEqual(builder["route_to_session_ms"], 19000)

    def test_uncached_count_requires_a_reported_cache_bucket(self):
        self.assertEqual(usage_totals({"input_tokens": 300}), {"input_tokens": 300})
        self.assertEqual(usage_totals({"input_tokens": 300, "cached_input_tokens": 0})["uncached_input_tokens"], 300)
        self.assertEqual(usage_totals({"input_tokens": 300, "cached_input_tokens": 270})["uncached_input_tokens"], 30)
        self.assertNotIn("uncached_input_tokens", usage_totals({"input_tokens": 1, "cached_input_tokens": 2}))

    def test_late_final_receipt_does_not_inherit_cache_from_earlier_activity(self):
        worker, stopped = workers_for([
            event("session", 1, role="builder", activity={"input_tokens": 100, "cached_input_tokens": 80}),
            event("model_usage", 2, usage={"input_tokens": 300}),
            event("session", 3, role="reviewer", activity={"input_tokens": 20, "cached_input_tokens": 10}),
            event("error", 4),
        ])
        self.assertEqual(usage_totals(worker["usage"]), {"input_tokens": 300})
        self.assertEqual(usage_totals(stopped["usage"])["uncached_input_tokens"], 10)
        self.assertFalse(complete_usage(stopped))

    def test_gateway_coverage_uses_the_terminal_request_counts(self):
        old = {"model_requests": 1, "usage_reports": 1, "input_tokens": 20}
        final = {"input_tokens": 100}
        for coverage in ({}, {"model_requests": 3, "usage_reports": 2},
                         {"model_requests": 3, "usage_reports": 3}):
            with self.subTest(coverage=coverage):
                worker, = workers_for([
                    event("session", 1, role="builder", activity=old),
                    event("model_usage", 2, usage=final, **coverage),
                ])
                self.assertEqual(complete_usage(worker), coverage.get("usage_reports") == 3)
                self.assertEqual(worker["usage"], final)

    def test_legacy_gateway_activity_cannot_prove_final_coverage(self):
        usage = {"input_tokens": 20, "output_tokens": 10, "total_tokens": 30}
        worker, = workers_for([
            event("session", 1, role="builder", activity={**usage, "model_requests": 1, "usage_reports": 1}),
            event("model_usage", 2, usage=usage),
        ])
        self.assertEqual(worker["usage"], usage)
        self.assertFalse(complete_usage(worker))

    def test_legacy_neon_research_without_activity_has_unknown_coverage(self):
        scope = {"attempt": 0, "round": 1}
        research, = workers_for([
            event("account_route", 0, role="builder", route_id="test-pi", provider="neon", **scope),
            event("session", 1, role="researcher", stage="build", **scope),
            event("model_usage", 2, stage="build", route_id="test-pi", model="neon/fixture",
                  usage={"input_tokens": 20}, **scope),
        ])
        self.assertIsNone(research["route_to_session_ms"])
        self.assertFalse(complete_usage(research))

    def test_gateway_terminal_ledger_receipt_survives_missing_activity(self):
        with TemporaryDirectory() as scratch:
            controller = Controller(scratch)
            project = controller.create({"title": "Fix orders", "goal": "Support empty orders", "mode": "pr"})
            controller.project_action(project["id"], "approve", 1)
            run_id = controller.state()["projects"][0]["tasks"][0]["run"]["id"]
            self.assertTrue(controller.step())
            run = controller.detail(run_id)["run"]
            controller.record_worker_session(run, "session", "Fixture", url="https://fixture.invalid/c/worker",
                                             stage=run["state"], role="builder")
            account = SimpleNamespace(route=SimpleNamespace(id="test-pi", provider="neon"), model="test")
            controller.record_model_usage(run, account, {"input_tokens": 300, "output_tokens": 20,
                                                         "model_requests": 3, "usage_reports": 2})
            report = read_run(controller.database, run_id)
            worker, = report["workers"]
            self.assertEqual((worker["model_requests"], worker["usage_reports"]), (3, 2))
            self.assertEqual(report["usage_tokens"], {"input_tokens": 300, "output_tokens": 20})
            self.assertEqual(report["workers_with_complete_usage"]["input_tokens"], 0)

    def test_partial_gateway_usage_cannot_produce_a_comparative_delta(self):
        worker = {"timing_end": "model_usage", "model_requests": 4, "usage_reports": 1}
        self.assertFalse(complete_usage(worker))
        self.assertTrue(complete_usage({**worker, "usage_reports": 4}))
        self.assertFalse(complete_usage({"timing_end": "model_usage", "provider": "neon"}))
        self.assertFalse(complete_usage({**worker, "model_requests": 0, "usage_reports": 0}))
        self.assertFalse(complete_usage({"timing_end": "error"}))
        before = {"recorded_wall_ms": 1000, "stage_processing": {}, "plan": {}, "workers": [worker],
                  "usage_tokens": {"input_tokens": 100}, "workers_reporting_tokens": {"input_tokens": 1},
                  "workers_with_complete_usage": {"input_tokens": 1}}
        after = {**before, "usage_tokens": {"input_tokens": 40},
                 "workers_with_complete_usage": {"input_tokens": 0}}
        self.assertEqual(comparison(before, after)["reported_token_delta"], {})

    def test_missing_ci_check_does_not_claim_an_observed_head(self):
        with TemporaryDirectory() as scratch:
            controller = Controller(scratch)
            self.addCleanup(controller.telemetry.close)
            project = controller.create({"title": "Fix orders", "goal": "Support empty orders", "mode": "pr"})
            controller.project_action(project["id"], "approve", 1)
            run_id = controller.state()["projects"][0]["tasks"][0]["run"]["id"]
            receipt = {"name": "Checks", "app_id": 1, "state": "missing"}
            for ci, run_check, expected in (("missing", receipt, None),
                                            ("passed", {**receipt, "state": "passed", "run_id": 42}, "a" * 40)):
                draft = {"commit": "a" * 40, "ci": ci, "ci_checks": [run_check]}
                with controller.connect(True) as db:
                    db.execute("UPDATE runs SET candidate_sha=?,pr=? WHERE id=?",
                               (draft["commit"], json.dumps(draft), run_id))
                report = read_run(controller.database, run_id)
                self.assertEqual(report["draft"]["recorded_ci_head_sha"], expected)

    def test_delivered_head_has_separate_handoff_and_ci_timings(self):
        run = {"created_at": event("queued", 0)[1], "candidate_sha": "new"}
        events = [
            event("draft", 10, commit="old", ci_required=True),
            event("ci_ready", 15, candidate_sha="old", commit="old"),
            event("candidate", 20, candidate_sha="new"),
            event("verification_started", 25, candidate_sha="new"),
            event("verification_started", 28, candidate_sha="new"),
            event("verification", 30, candidate_sha="new", passed=True),
            event("review", 33, candidate_sha="new", verdict="accept"),
            event("draft", 35, commit="new", ci_required=True),
            event("ci_ready", 40, candidate_sha="new", commit="old"),
            event("ci_ready", 50, candidate_sha="new", commit="new"),
            event("ci_ready", 55, candidate_sha="new", commit="new"),
        ]
        self.assertNotIn("ready_at", delivery_for(run, events[:9]))
        timings = delivery_for(run, events)
        self.assertEqual(timings["candidate_to_verifier_ms"], 5000)
        self.assertEqual(timings["verification_to_review_acceptance_ms"], 3000)
        self.assertEqual(timings["draft_to_ready_ms"], 15000)
        self.assertEqual(timings["time_to_ready_ms"], 50000)
