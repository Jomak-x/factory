from unittest import TestCase

from scripts.benchmark_sendoff_runs import delivery_for, usage_totals, workers_for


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
        self.assertEqual((repair["role"], repair["dispatch_ms"], repair["elapsed_ms"]), ("repair", 3000, 4000))
        self.assertEqual(repair["instructions_supplied"], [{"name": "ponytail", "digest": "a" * 64}])
        self.assertEqual((reviewer["route_id"], reviewer["dispatch_ms"]), ("test-pi", 1000))
        self.assertIsNone(rerun["dispatch_ms"])

    def test_uncached_count_requires_a_reported_cache_bucket(self):
        self.assertEqual(usage_totals({"input_tokens": 300}), {"input_tokens": 300})
        self.assertEqual(usage_totals({"input_tokens": 300, "cached_input_tokens": 0})["uncached_input_tokens"], 300)
        self.assertEqual(usage_totals({"input_tokens": 300, "cached_input_tokens": 270})["uncached_input_tokens"], 30)
        self.assertNotIn("uncached_input_tokens", usage_totals({"input_tokens": 1, "cached_input_tokens": 2}))

    def test_delivered_head_has_separate_handoff_and_ci_timings(self):
        run = {"created_at": event("queued", 0)[1], "candidate_sha": "new"}
        events = [
            event("draft", 10, commit="old", ci_required=True),
            event("ci_ready", 15, candidate_sha="old", commit="old"),
            event("candidate", 20, candidate_sha="new"),
            event("verification_started", 25, candidate_sha="new"),
            event("verification", 30, candidate_sha="new", passed=True),
            event("review", 33, candidate_sha="new", verdict="accept"),
            event("draft", 35, commit="new", ci_required=True),
            event("ci_ready", 40, candidate_sha="new", commit="old"),
            event("ci_ready", 50, candidate_sha="new", commit="new"),
            event("ci_ready", 55, candidate_sha="new", commit="new"),
        ]
        self.assertNotIn("ready_at", delivery_for(run, events[:8]))
        timings = delivery_for(run, events)
        self.assertEqual(timings["candidate_to_verifier_ms"], 5000)
        self.assertEqual(timings["verification_to_review_acceptance_ms"], 3000)
        self.assertEqual(timings["draft_to_ready_ms"], 15000)
        self.assertEqual(timings["time_to_ready_ms"], 50000)
