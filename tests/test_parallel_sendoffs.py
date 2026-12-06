"""Exercise independent approvals and a review handback against real Git and SQLite."""
from dataclasses import replace
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
from unittest import TestCase

from evidence_fixture import write_fixture_evidence
from test_parallel_verification import OfflineLive
from test_send_off_routing import configuration

from factory import demo
from factory.accounts import AccountRoutes
from factory.chat import ChatFactory
from factory.engine import Controller
from factory.gitops import git
from factory.omnigent_runner import OmnigentRunner


class HandoffFixture(OfflineLive):
    parallel_builds = True
    parallel_workers = 3
    repository_write_reservations = True
    verify_checks = [check for check in OfflineLive.verify_checks if check["task_keys"] == ["totals"]] + [
        {"name": "Customer label", "task_keys": ["names"], "command": [
            sys.executable, "-c", "from pathlib import Path; assert Path('customer.txt').read_text() == 'AL\\n'",
        ]},
    ]

    def __init__(self, repo):
        super().__init__(repo, parallel=True)
        self.other_builder_started = Event()
        self.release_other_builder = Event()
        self.sessions = {}
        self.omnigent = object.__new__(OmnigentRunner)
        self.omnigent.split_codex = True
        self.omnigent.url = "https://worker.fixture.example"

    def open_worker(self, task, account, on_session, options):
        scope = options["worker_context"]
        role = scope[-1]
        sessions = self.sessions.setdefault((task["key"], role), [])
        url = f"https://worker.fixture.example/c/{task['key']}-{role}-{len(sessions)}"
        on_session(url)
        if sessions and scope == sessions[-1][0]:
            options["on_context_resume"](url)
        sessions.append((scope, account.route.id, account.model))
        return len(sessions)

    def build(self, work, task, prompt, interrupted, *, account, on_session, **options):
        stage = self.open_worker(task, account, on_session, options)
        if task["key"] == "names":
            self.other_builder_started.set()
            if not self.release_other_builder.wait(20):
                raise RuntimeError("The other builder never received its release")
            (work / "customer.txt").write_text("AL\n")
        else:
            path = work / "orders.py"
            previous = "return sum(items)" if stage == 1 else "return 0 if not items else 1"
            current = "return 0 if not items else 1" if stage == 1 else "return sum(items or [])"
            original = path.read_text()
            if previous not in original:
                raise RuntimeError("The builder did not receive the previous candidate")
            path.write_text(original.replace(previous, current, 1))
            write_fixture_evidence(work, prompt)
        return {}

    def critique(self, work, task, _prompt, _interrupted, *, account, on_session, **options):
        stage = self.open_worker(task, account, on_session, options)
        if task["key"] == "totals" and stage == 1:
            return {"verdict": "challenge", "check": 1, "finding": "A two-item order must still total five."}
        return {"verdict": "accept", "finding": "The candidate meets the checked behavior."}


class ParallelSendoffTest(TestCase):
    def test_reverified_operator_candidate_resumes_only_the_approved_reviewer(self):
        self.check_operator_reverification("resumed")

    def test_reverified_operator_candidate_without_rollout_receives_only_the_prior_finding(self):
        self.check_operator_reverification("fresh")

    def test_completed_review_with_unavailable_context_keeps_its_current_verification(self):
        self.check_operator_reverification("resumed", retention_unavailable=True)

    def test_unretired_snapshot_is_not_reused_after_failed_reviewer_retention(self):
        self.check_operator_reverification("fresh", stale_snapshot_remains=True)

    def test_unretired_snapshot_is_not_reused_when_takeover_preempts_the_finding(self):
        self.check_operator_reverification("fresh", stale_snapshot_remains=True, takeover_during_review=True)

    def check_operator_reverification(self, context_status, *, retention_unavailable=False, stale_snapshot_remains=False,
                                      takeover_during_review=False):
        retained = context_status == "resumed"
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            seed = Controller(root)
            seed.telemetry.close()
            live = HandoffFixture(seed.repo)
            live.parallel_workers = 0
            live.parallel_verification = False
            live.parallel_builds = False
            controller = Controller(root, live)
            self.addCleanup(controller.telemetry.close)
            controller.chat_fixture_model = True
            controller.accounts = AccountRoutes(configuration(), broker_probe=lambda *_: {
                "status": "connected", "observed_at": int(time.time()), "ordinary_usage_allowed": True,
                "limits": [{"name": "primary", "used_percent": 12}], "limit_status": "reported",
            })
            self.addCleanup(controller.accounts.close)
            task = {**demo.TASKS[0], "write_paths": ["orders.py"]}
            chat = ChatFactory(controller, "review-owner")
            project = chat.stage({"title": "Review corrections", "goal": task["description"], "mode": "pr",
                                  "tasks": [task], "max_rounds": 0})
            chat.action("send", project["id"], project["revision"])
            seen = []
            original = live.critique

            def critique(work, task, prompt, interrupted, **options):
                if seen and not retained and not stale_snapshot_remains:
                    # The broker has no rollout to resume. The independent review still runs.
                    live.sessions.pop((task["key"], "reviewer"), None)
                seen.append((work, git(work, "rev-parse", "HEAD"), prompt, options["account"]))
                if len(seen) == 2 and not retained and not stale_snapshot_remains:
                    live.open_worker(task, options["account"], options["on_session"], options)
                    return {"verdict": "accept", "finding": "The corrected candidate passes."}
                result = original(work, task, prompt, interrupted, **options)
                if len(seen) == 1 and takeover_during_review:
                    chat.action("takeover", project["id"], run_id=run()["id"])
                if (len(seen) == 1 and stale_snapshot_remains) or (len(seen) == 2 and retention_unavailable):
                    options["on_context_unavailable"]()
                return result

            live.critique = critique

            def run():
                return chat.state()["projects"][0]["tasks"][0]["run"]

            first_state = "taken_over" if takeover_during_review else "needs_you"
            for _ in range(8):
                if run() and run()["state"] == first_state:
                    break
                controller.step()
            first = run()
            self.assertEqual(first["state"], first_state, first)
            if not takeover_during_review:
                chat.action("takeover", project["id"], run_id=first["id"])
                controller.step()
            work = controller.takeover_path(first["id"], first["attempt"])
            file = work / "orders.py"
            file.write_text(file.read_text().replace("return 0 if not items else 1", "return sum(items or [])"))
            chat.action("reverify", project["id"], run_id=first["id"])
            for _ in range(5):
                if run()["state"] == "draft":
                    break
                controller.step()
            final = run()
            self.assertEqual(final["state"], "draft", final)
            self.assertGreater(final["attempt"], first["attempt"])
            self.assertNotEqual(seen[0][0], seen[1][0])
            self.assertFalse(any(work.exists() for work, _, _, _ in seen))
            self.assertEqual([row[1] for row in seen], [first["candidate_sha"], final["candidate_sha"]])
            events = controller.detail(first["id"])["events"]
            if takeover_during_review:
                self.assertFalse(any(e["kind"] in {"challenge", "check_reproduction_started"} for e in events))
                review, = (e for e in events if e["kind"] == "review")
                self.assertEqual(review["data"]["reviewer_context"], "fresh")
                earlier, later = live.sessions[(task["key"], "reviewer")]
                self.assertNotEqual(earlier[0], later[0])
                self.assertEqual(earlier[1:], later[1:])
                self.assertEqual(review["data"]["reviewed_verification"],
                                 [e["event_id"] for e in events if e["kind"] == "verification"][-1])
                return
            challenge, review = [e for e in events if e["kind"] in ("challenge", "review")]
            self.assertEqual((challenge["data"]["reviewer_context"], review["data"]["reviewer_context"]), ("fresh", context_status))
            self.assertEqual(sum(e["kind"] == "worker_context_resumed" and e["data"]["role"] == "reviewer" for e in events), int(retained))
            self.assertEqual(review["data"]["prior_finding_event"], challenge["event_id"])
            owner_receipt = chat.control_run(project["id"], first["id"], review["event_id"] - 1)["events"][0]["data"]
            for key in ("reviewer_context", "prior_finding_event", "reviewed_verification"):
                self.assertEqual(owner_receipt[key], review["data"][key])
            self.assertEqual(owner_receipt.get("reviewer_retention"), "unavailable" if retention_unavailable else None)
            self.assertNotIn("reviewer_scope", owner_receipt)
            self.assertIn(challenge["data"]["finding"], seen[1][2])
            self.assertEqual([e["data"]["reviewed_verification"] for e in (challenge, review)],
                             [e["event_id"] for e in events if e["kind"] == "verification"])
            with controller.connect() as db:
                approved = controller.row(db, "projects", project["id"])
            account = seen[1][3]
            skills = [e["data"]["skills"] for e in events if e["kind"] == "session" and e["data"]["role"] == "reviewer"][-1]
            identity = controller.reviewer_context_scope(final, approved, account, skills)
            self.assertEqual(identity, review["data"]["reviewer_scope"])
            if stale_snapshot_remains:
                self.assertEqual(challenge["data"]["reviewer_retention"], "unavailable")
                earlier, later = live.sessions[(task["key"], "reviewer")]
                self.assertNotEqual(earlier[0], later[0])
                self.assertEqual(earlier[1:], later[1:])
                self.assertEqual(controller.worker_continuity(
                    final, account, "reviewer", review_context={"reviewer_scope": identity},
                )["worker_context"], later[0])
            for field, value in (("source_session", "other-chat"), ("approved_revision", 12), ("policy_snapshot", {"merge": "manual"})):
                self.assertNotEqual(identity, controller.reviewer_context_scope(final, {**approved, field: value}, account, skills))
            self.assertNotEqual(identity, controller.reviewer_context_scope({**final, "base_sha": "a" * 40}, approved, account, skills))
            self.assertNotEqual(identity, controller.reviewer_context_scope(final, approved, replace(account, model="other"), skills))
            for route in (replace(account.route, id="other"), replace(account.route, user_id="other")):
                self.assertNotEqual(identity, controller.reviewer_context_scope(final, approved, replace(account, route=route), skills))
            self.assertIsNone(controller.reviewer_context_scope(final, approved, replace(account, options={"included_only": True}), skills))
            self.assertNotEqual(identity, controller.reviewer_context_scope(final, approved, account, [*skills, {"digest": "other"}]))

    def test_one_sendoff_repairs_with_its_original_workers_while_another_is_building(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            seed = Controller(root)
            seed.telemetry.close()
            live = HandoffFixture(seed.repo)
            controller = Controller(root, live)
            controller.prepare_verification_storage()
            controller.chat_fixture_model = True
            controller.accounts = AccountRoutes(configuration(), broker_probe=lambda *_: {
                "status": "connected", "observed_at": int(time.time()), "ordinary_usage_allowed": True,
                "limits": [{"name": "primary", "used_percent": 12}], "limit_status": "reported",
            })
            chat = ChatFactory(controller, "same-orbit")
            try:
                for task, path in zip(demo.TASKS[:2], ("orders.py", "customer.txt")):
                    chat.stage({"title": task["title"], "goal": task["description"], "mode": "pr",
                                "tasks": [{**task, "write_paths": [path]}]})
                    project = chat.state()["projects"][0]
                    chat.action("send", project["id"], project["revision"])

                def run_states():
                    return {p["tasks"][0]["key"]: p["tasks"][0]["run"] for p in chat.state()["projects"]}

                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    controller.step()
                    runs = run_states()
                    if runs["totals"]["state"] == "draft" and live.other_builder_started.is_set():
                        break
                    time.sleep(0.01)
                self.assertEqual(runs["totals"]["state"], "draft", runs["totals"].get("events"))
                self.assertTrue(live.other_builder_started.is_set())
                self.assertEqual(runs["names"]["state"], "build")
                for role in ("builder", "reviewer"):
                    first, second = live.sessions["totals", role]
                    self.assertEqual(first, second)
                    self.assertEqual(first[1:], ("codex", f"fixture-{role}"))
                resumed = [event["data"] for event in runs["totals"]["events"]
                           if event["kind"] == "worker_context_resumed"]
                self.assertCountEqual([event["role"] for event in resumed], ["repair", "reviewer"])
                self.assertTrue(all(event["context_resumed"] for event in resumed))

                live.release_other_builder.set()
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    controller.step()
                    runs = run_states()
                    if runs["names"]["state"] == "draft":
                        break
                    time.sleep(0.01)
                for run in runs.values():
                    self.assertEqual(run["state"], "draft", run.get("events"))
                    self.assertEqual(run["candidate_sha"], run["pr"]["commit"])
                    self.assertTrue(any(event["kind"] == "verification" and event["data"]["passed"]
                                        and event["data"]["candidate_sha"] == run["candidate_sha"]
                                        for event in run["events"]))
            finally:
                controller.halt.set()
                live.release_other_builder.set()
                controller.close_verification()
                controller.accounts.close()
                controller.telemetry.close()
