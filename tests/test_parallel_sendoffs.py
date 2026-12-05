"""Exercise independent approvals and a review handback against real Git and SQLite."""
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
