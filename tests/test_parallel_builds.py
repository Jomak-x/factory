"""Exercise scheduling with real Git and SQLite and synthetic account routes."""
import sys
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from evidence_fixture import write_fixture_evidence

from factory import demo
from factory.accounts import AccountPause, AccountRoutes
from factory.chat import ChatFactory
from factory.engine import Conflict, Controller
from factory.gitops import WorkerFenceError, git
from factory.profiles import Profiles
from test_parallel_verification import OfflineLive


class BuilderGate:
    def __init__(self, error=None):
        self.error = error
        self.started = Event()
        self.release = Event()
        self.cancel = None
        self.route = None


class BuildLive(OfflineLive):
    def __init__(self, repo, *, enabled=True, reservations=False):
        super().__init__(repo, parallel=True)
        self.parallel_builds = enabled
        self.repository_write_reservations = reservations
        self.gates = {}
        self.fixture_edits = {}
        self.scope_replies = {}

    def build(self, work, task, prompt, interrupted, *, account=None, on_session=None, **options):
        gate = self.gates.get(task["key"])
        if gate:
            gate.cancel = interrupted
            gate.route = account.route.id if account else None
            gate.started.set()
            if not gate.release.wait(10):
                raise RuntimeError("Fixture builder release did not arrive")
            if gate.error:
                raise gate.error
        if scope_reply := self.scope_replies.pop(task["key"], None):
            return scope_reply(work)
        if edit := self.fixture_edits.get(task["key"]):
            path = work / edit
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("Fixture edit\n")
            write_fixture_evidence(work, prompt, ui=path.suffix == ".tsx")
            self.built.append(task["key"])
            return {}
        return super().build(work, task, prompt, interrupted, **options)


class ParallelBuildTests(TestCase):
    def start(self, *, enabled=True, reservations=False, workers=None):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        seed = Controller(root)
        seed.telemetry.close()
        self.live = BuildLive(seed.repo, enabled=enabled, reservations=reservations)
        self.live.parallel_workers = workers
        profiles = Profiles({"profiles": {"primary": {}, "backup": {}, "unbound": {}}})
        self.controller = Controller(root, self.live, profiles=profiles)
        self.controller.prepare_verification_storage()
        self.callers = ThreadPoolExecutor(max_workers=2)
        self.addCleanup(self.shutdown)
        routes = [
            {
                "id": route, "label": route, "kind": "subscription", "agent_id": "shared-split-agent",
                "user_id": f"user-{route}", "workspace_id": f"workspace-{route}",
                "codex_broker": {
                    "credential_directory": str(root / f"credentials-{route}"),
                    "image": "sha256:" + "a" * 64, "network": f"fixture-{route}",
                    "egress_proxy": f"http://10.213.{index}.2:3128", "overage_disabled": True,
                },
            }
            for index, route in enumerate(("primary", "backup"), start=77)
        ]
        self.controller.accounts = AccountRoutes(
            {"default": "primary", "routes": routes}, broker_probe=lambda *_: None,
        )
        self.controller.routing_receipt = lambda profile: (
            None if profile == "unbound" else {"roles": {"builder": {"route": profile}}}
        )

        def bind(run):
            with self.controller.connect() as db:
                project = self.controller.row(db, "projects", run["project_id"])
            routing = project["routing"]
            if routing:
                route_id = routing["roles"]["builder"]["route"]
                return SimpleNamespace(route=self.controller.accounts.routes[route_id])
            return None

        self.controller.account_binding = bind

    def shutdown(self):
        self.controller.halt.set()
        for gate in self.live.gates.values():
            gate.release.set()
        self.callers.shutdown(wait=True)
        self.controller.close_verification()
        self.controller.telemetry.close()

    def approve(self, index, profile, source="shared-source-chat", paths=None):
        tasks = [{**demo.TASKS[index], "depends": []}]
        if paths:
            tasks[0]["write_paths"] = paths
        project = self.controller.create(
            {"title": "Fixture plan", "goal": "Exercise the approved route", "mode": "pr",
             "profile": profile, "tasks": tasks},
            source_session=source,
        )
        self.controller.project_action(project["id"], "approve", 1)
        with self.controller.connect() as db:
            return db.execute("SELECT id FROM runs WHERE project_id=?", (project["id"],)).fetchone()[0]

    def row(self, run_id):
        return self.controller.detail(run_id)["run"]

    def advance_until(self, predicate):
        deadline = monotonic() + 8
        while not predicate():
            if monotonic() >= deadline:
                self.fail(f"Pooled runs did not settle: {self.controller.state()}")
            if not self.controller.step():
                self.controller.wakeup.wait(0.05)
                self.controller.wakeup.clear()

    def test_pool_overlaps_same_login_builders_and_reviews_from_one_orbit(self):
        self.start(reservations=True, workers=3)
        chat = ChatFactory(self.controller, "shared-source-chat")
        scopes = {
            "orders": "orders/total.txt", "labels": "labels/trim.txt", "cart": "cart/sum.txt",
            "held": "index/order.txt", "overlap": "orders/total.txt", "capacity": "users/name.txt",
        }
        self.live.fixture_edits.update(scopes)
        self.live.verify_checks = [
            {"name": f"Check {key}", "task_keys": [key],
             "command": [sys.executable, "-c", f"assert open({path!r}).read() == 'Fixture edit\\n'"]}
            for key, path in scopes.items()
        ]

        def send(key, *, hold=False):
            chat.stage({"title": f"Update {key}", "goal": "Verify one scoped change", "mode": "pr", "profile": "primary",
                        "tasks": [{"key": key, "title": f"Update {key}",
                                   "description": "Exercise the approved checks", "depends": [],
                                   "write_paths": [scopes[key]]}]})
            current = next(project for project in chat.state()["projects"] if project["title"] == f"Update {key}")
            chat.action("queue" if hold else "send", current["id"], current["revision"])
            return chat.project(current["id"])["id"]

        def run_ids():
            return {task["key"]: task["run"]["id"] for project in chat.state()["projects"]
                    for task in project["tasks"] if task["run"]}

        for key in ("orders", "labels", "cart", "capacity", "review"):
            self.live.gates[key] = BuilderGate()
        orders, labels, cart = (self.live.gates[key] for key in ("orders", "labels", "cart"))
        review = self.live.gates["review"]
        critique = self.live.critique

        def verify_findings(work, task, prompt, interrupted, **options):
            if task["key"] == "cart":
                review.started.set()
                if not review.release.wait(8):
                    raise RuntimeError("Fixture reviewer release did not arrive")
            return critique(work, task, prompt, interrupted, **options)

        self.live.critique = verify_findings
        for key in ("orders", "labels", "cart"):
            send(key)
        self.advance_until(lambda: all(gate.started.is_set() for gate in (orders, labels, cart)))
        self.assertEqual([gate.route for gate in (orders, labels, cart)], ["primary"] * 3)
        self.assertEqual(len(self.controller.side_stages), 3)
        held_project = send("held", hold=True)
        send("overlap")
        send("capacity")
        ids = run_ids()
        self.assertTrue(self.row(ids["overlap"])["repository_wait"])
        self.assertTrue(self.row(ids["capacity"])["capacity_wait"])
        self.assertEqual(len(self.controller.state()["repository_writers"]), 3)

        cart.release.set()
        self.advance_until(review.started.is_set)
        self.assertEqual(self.controller.side_stages[ids["cart"]].state, "review")
        self.assertFalse(orders.release.is_set() or labels.release.is_set())
        review.release.set()
        self.advance_until(self.live.gates["capacity"].started.is_set)
        self.assertEqual(chat.project(held_project)["status"], "queued")
        self.assertEqual(self.row(ids["overlap"])["repository_blocker_run_ids"], [ids["orders"]])

        for gate in self.live.gates.values():
            gate.release.set()
        self.advance_until(lambda: all(self.row(run_id)["state"] == "draft" for run_id in ids.values()))
        for key, run_id in ids.items():
            record = self.controller.detail(run_id)
            run = record["run"]
            self.assertEqual(run["candidate_sha"], run["pr"]["commit"])
            accepted, = [event["data"] for event in record["events"] if event["kind"] == "review"]
            self.assertEqual(accepted["candidate_sha"], run["candidate_sha"])
            self.assertEqual(git(self.controller.repo, "show", f"{run['candidate_sha']}:{scopes[key]}"), "Fixture edit")

    def test_pool_retries_a_busy_account_without_pausing_sendoff(self):
        self.start(reservations=True, workers=3)
        run_id = self.approve(0, "primary", paths=["orders.py"])
        busy = self.live.gates["totals"] = BuilderGate(AccountPause("account_busy", {"id": "primary"}))
        busy.release.set()
        self.advance_until(lambda: self.row(run_id)["capacity_wait"])
        self.assertEqual(self.row(run_id)["state"], "build")
        self.assertEqual(self.row(run_id)["attempt"], 0)
        self.assertFalse(any(event["kind"] == "account_pause"
                             for event in self.controller.detail(run_id)["events"]))
        self.live.gates.pop("totals")
        with self.controller.connect(True) as db:
            db.execute("UPDATE runs SET retry_after=0 WHERE id=?", (run_id,))
        self.advance_until(lambda: self.row(run_id)["state"] == "draft")
        self.assertEqual(self.row(run_id)["attempt"], 0)

    def test_pool_skips_paused_direct_build_when_other_sendoff_can_run(self):
        self.start(reservations=True, workers=3)
        paused = self.approve(0, "primary", paths=["orders.py"])
        self.assertTrue(self.controller.step())
        self.controller.project_action(self.row(paused)["project_id"], "pause")
        healthy = self.approve(1, "primary", paths=["orders.py"])
        self.advance_until(lambda: self.row(healthy)["state"] == "draft")
        self.assertEqual(self.live.built, ["names"])
        self.assertEqual(self.row(paused)["state"], "build")
        self.assertEqual(self.row(paused)["attempt"], 0)

    def test_pool_discards_a_review_verdict_after_the_operator_pauses(self):
        self.start(reservations=True, workers=3)
        run_id = self.approve(0, "primary", paths=["orders.py"])
        entered, released = Event(), Event()
        self.addCleanup(released.set)

        def late_verdict(*args, **kwargs):
            entered.set()
            self.assertTrue(released.wait(5))
            return {"verdict": "accept", "finding": "Completed just before cancellation"}

        with patch.object(self.live, "critique", side_effect=late_verdict):
            self.advance_until(entered.is_set)
            admitted = self.row(run_id)
            self.controller.project_action(admitted["project_id"], "pause")
            released.set()
            self.controller.side_stages[run_id].future.result(timeout=5)
        self.assertEqual(self.row(run_id)["state"], "review")
        self.assertFalse(any(event["kind"] == "review" for event in self.controller.detail(run_id)["events"]))
        self.controller.project_action(admitted["project_id"], "resume")
        self.advance_until(lambda: self.row(run_id)["state"] == "draft")
        self.assertEqual(self.row(run_id)["pr"]["commit"], admitted["candidate_sha"])

    def started_side(self, *, error=None, paths=None):
        gate = self.live.gates["totals"] = BuilderGate(error)
        first = self.approve(0, "primary", paths=paths)
        self.assertTrue(self.controller.step())  # Pin.
        dispatch = self.callers.submit(self.controller.step)
        self.assertTrue(gate.started.wait(3))
        self.assertTrue(dispatch.result(timeout=3))
        self.assertEqual(gate.route, "primary")
        return first, gate, self.controller.side_stage.future

    def started_primary(self, *, paths=None, source="shared-source-chat"):
        gate = self.live.gates["names"] = BuilderGate()
        second = self.approve(1, "backup", source, paths)
        self.assertTrue(self.controller.step())  # Pin.
        dispatch = self.callers.submit(self.controller.step)
        self.assertTrue(gate.started.wait(3))
        self.assertEqual(gate.route, "backup")
        return second, gate, dispatch

    def test_two_approved_builds_overlap_on_distinct_routes_in_the_same_chat(self):
        self.start()
        first, side_gate, side = self.started_side()
        rejected = self.approve(2, "unbound")
        second, primary_gate, primary = self.started_primary()
        self.assertFalse(self.controller.step())
        primary_gate.release.set()
        self.assertTrue(primary.result(timeout=3))
        self.assertEqual(self.row(second)["state"], "verify")
        self.assertFalse(self.controller.step())  # Side build owns the verification slot.
        self.assertEqual(self.row(rejected)["state"], "queued")
        with self.assertRaisesRegex(Conflict, "active build"):
            self.controller.replay(second)
        with self.assertRaisesRegex(Conflict, "active build"):
            self.controller.suggest({"profile": "backup"})
        self.assertEqual(self.live.checked, [])
        self.assertEqual(self.live.published, [])
        side_gate.release.set()
        side.result(timeout=3)
        self.assertEqual(self.row(first)["state"], "verify")

    def test_reservation_blocks_builders_in_another_chat_until_the_writer_exits(self):
        self.start(reservations=True)
        first, gate, future = self.started_side()
        second = self.approve(1, "backup", "another-source-chat")
        self.assertFalse(self.controller.step())
        self.assertEqual(self.controller.state()["repository_writers"],
                         [{"kind": "builder", "run_id": first, "paths": ["."]}])
        self.assertEqual(self.row(second)["state"], "queued")
        self.assertTrue(self.row(second)["repository_wait"])
        self.assertEqual(self.live.built, [])
        gate.release.set()
        future.result(timeout=3)
        self.assertNotIn("repository_wait", self.row(second))
        for _ in range(8):
            self.controller.step()
            if self.controller.side_stage:
                self.controller.side_stage.future.result(timeout=3)
            if "names" in self.live.built:
                break
        self.assertEqual(self.live.built, ["totals", "names"])

    def test_disjoint_paths_build_in_parallel_and_overlapping_paths_wait(self):
        self.start(reservations=True)
        self.live.fixture_edits = {"totals": "web/card.tsx", "names": "api/records.py"}
        first, web_gate, web = self.started_side(paths=["web/", "café"])
        overlap = self.approve(2, "backup", "overlapping-chat",
                               ["WEB/card.tsx", "cafe\u0301/tab.tsx", "API/records.py", "web-old/file.tsx"])
        second, api_gate, api = self.started_primary(paths=["api"], source="backend-chat")
        snapshot = self.controller.state()
        writers = snapshot["repository_writers"]
        self.assertEqual({writer["run_id"]: writer["paths"] for writer in writers},
                         {first: ["web", "café"], second: ["api"]})
        snapshot_run = next(task["run"] for project in snapshot["projects"] for task in project["tasks"]
                            if task["run"]["id"] == overlap)
        self.assertEqual(snapshot_run["repository_blocked_paths"], ["WEB/card.tsx", "cafe\u0301/tab.tsx", "API/records.py"])
        self.assertEqual(snapshot_run["repository_blocker_run_ids"], [first, second])
        scoped, = ChatFactory(self.controller, "overlapping-chat").state()["projects"]
        self.assertNotIn("repository_blocker_run_ids", scoped["tasks"][0]["run"])
        self.assertNotIn("repository_wait", self.row(second))
        api_gate.release.set()
        self.assertTrue(api.result(timeout=3))
        self.assertEqual(self.row(second)["state"], "verify")
        self.assertEqual(self.row(overlap)["repository_blocker_run_ids"], [first])
        web_gate.release.set()
        web.result(timeout=3)
        self.assertEqual(self.row(first)["state"], "verify")
        self.assertNotIn("repository_wait", self.row(overlap))
        for run_id, path in ((first, "web/card.tsx"), (second, "api/records.py")):
            run = self.row(run_id)
            files = git(self.controller.repo, "diff", "--name-only", run["base_sha"], run["candidate_sha"]).splitlines()
            attachment = "after.png" if path.endswith(".tsx") else "architecture.mmd"
            self.assertCountEqual(files, [path, f"docs/factory-evidence/{run_id}/{attachment}"])

    def test_builder_cannot_submit_changes_outside_approved_paths(self):
        self.start(reservations=True)
        self.live.fixture_edits = {"totals": "api/outside.py"}
        run_id, gate, future = self.started_side(paths=["web"])
        gate.release.set()
        future.result(timeout=3)
        run = self.row(run_id)
        self.assertEqual(run["state"], "needs_you")
        self.assertIn("Changes outside approved edit paths", run["error"])
        self.assertIsNone(run["candidate_sha"])
        self.assertEqual(self.controller.state()["repository_writers"], [])

    def test_orbit_send_off_releases_unused_path_and_both_runs_publish_drafts(self):
        self.start(reservations=True)
        self.live.fixture_edits["names"] = "web/button.tsx"
        self.live.verify_checks = [
            *[check for check in self.live.verify_checks if check["task_keys"] != ["names"]],
            {"name": "Adds the button", "command": [sys.executable, "-c",
                "from pathlib import Path; assert Path('web/button.tsx').is_file()"], "task_keys": ["names"]},
        ]
        backend = ChatFactory(self.controller, "conv_backend")
        frontend = ChatFactory(self.controller, "conv_frontend")

        def send(chat, index, profile, paths):
            task = {**demo.TASKS[index], "write_paths": paths}
            plan = chat.stage({"title": task["title"], "goal": task["description"], "mode": "pr",
                               "profile": profile, "tasks": [task]})
            chat.action("send", plan["id"], plan["revision"])
            return chat.state()["projects"][0]["tasks"][0]["run"]["id"]

        inspected = Event()

        def inspect_and_release(work):
            source = work / "orders.py"
            source.write_text(source.read_text() + "\n# Keep this work through the scope change.\n")
            inspected.set()
            return {"reply": {"keep_write_paths": ["orders.py"]}}

        self.live.scope_replies["totals"] = inspect_and_release
        original_gate = self.live.gates["totals"] = BuilderGate()
        first = send(backend, 0, "primary", ["orders.py", "web"])
        self.assertTrue(self.controller.step())
        self.assertTrue(self.controller.step())
        self.assertTrue(original_gate.started.wait(5))
        second = send(frontend, 1, "backup", ["web"])
        self.assertEqual(self.row(second)["repository_blocked_paths"], ["web"])
        self.assertFalse(self.controller.step())
        original_gate.release.set()
        self.controller.side_stage.future.result(timeout=5)
        self.assertTrue(inspected.is_set())
        self.assertEqual(self.row(first)["write_paths"], ["orders.py"])
        self.assertEqual(self.controller.state()["repository_writers"][0]["paths"], ["orders.py"])
        self.assertNotIn("repository_wait", self.row(second))
        scope_event, = [event for event in self.controller.detail(first)["events"]
                        if event["kind"] == "repository_narrowed"]
        self.assertEqual((scope_event["data"]["previous_paths"], scope_event["data"]["kept_paths"]),
                         (["orders.py", "web"], ["orders.py"]))
        release, = self.controller.state()["repository_releases"]
        self.assertEqual((release["run_id"], release["kept_paths"]), (first, ["orders.py"]))

        continuing = self.live.gates["totals"] = BuilderGate()
        frontend_gate = self.live.gates["names"] = BuilderGate()
        self.assertTrue(self.controller.step())
        self.assertTrue(continuing.started.wait(5))
        backend_future = self.controller.side_stage.future
        self.assertTrue(self.controller.step())
        frontend_future = self.callers.submit(self.controller.step)
        self.assertTrue(frontend_gate.started.wait(5))
        self.assertEqual({tuple(writer["paths"]) for writer in self.controller.state()["repository_writers"]},
                         {("orders.py",), ("web",)})
        frontend_gate.release.set()
        self.assertTrue(frontend_future.result(timeout=5))
        continuing.release.set()
        backend_future.result(timeout=5)

        for _ in range(18):
            self.controller.step()
            if self.controller.side_stage:
                self.controller.side_stage.future.result(timeout=5)
            if all(self.row(run_id)["state"] == "draft" for run_id in (first, second)):
                break
        self.assertCountEqual(self.live.published, [first, second])
        self.assertIn("Keep this work through the scope change",
                      git(self.controller.repo, "show", f"{self.row(first)['candidate_sha']}:orders.py"))
        for run_id, expected in ((first, "orders.py"), (second, "web/button.tsx")):
            run = self.row(run_id)
            self.assertEqual(run["pr"]["commit"], run["candidate_sha"])
            files = git(self.controller.repo, "diff", "--name-only", run["base_sha"], run["candidate_sha"]).splitlines()
            attachment = "after.png" if expected.endswith(".tsx") else "architecture.mmd"
            self.assertCountEqual(files, [expected, f"docs/factory-evidence/{run_id}/{attachment}"])

    def test_cannot_release_a_path_with_retained_edits(self):
        self.start(reservations=True)

        def request(work):
            (work / "unused.txt").write_text("Keep these edits available for operator review")
            return {"reply": {"keep_write_paths": ["orders.py"]}}

        self.live.scope_replies["totals"] = request
        run_id, gate, future = self.started_side(paths=["orders.py", "unused.txt"])
        gate.release.set()
        future.result(timeout=5)
        self.assertEqual(self.row(run_id)["state"], "needs_you")
        self.assertEqual(self.row(run_id)["write_paths"], ["orders.py", "unused.txt"])
        self.assertIn("Changes outside approved edit paths", self.row(run_id)["error"])
        self.controller.run_action(run_id, "takeover")
        self.assertTrue(self.controller.step())
        self.assertTrue((self.controller.takeover_path(run_id) / "unused.txt").is_file())

    def test_repair_narrowing_keeps_files_from_the_previous_candidate(self):
        self.start(reservations=True)
        run_id = self.approve(0, "primary", paths=["orders.py", "tests", "web"])
        self.assertTrue(self.controller.step())
        run = self.row(run_id)
        with TemporaryDirectory() as scratch:
            work = Path(scratch) / "repair"
            self.controller.worktree(work, run["base_sha"])
            (work / "orders.py").write_text("# Existing candidate implementation\n")
            (work / "web").mkdir(exist_ok=True)
            (work / "web" / "[id].tsx").write_text("// Existing route parameter\n")
            git(work, "add", "orders.py", "web/[id].tsx")
            git(work, "commit", "-m", "First candidate")
            previous = git(work, "rev-parse", "HEAD")
            with self.controller.connect(True) as db:
                db.execute("UPDATE runs SET candidate_sha=?,round=1 WHERE id=?", (previous, run_id))
                db.execute("INSERT INTO repository_reservations VALUES (?,0,'builder',?)",
                           (run_id, '["orders.py","tests","web"]'))
                run = self.controller.row(db, "runs", run_id)
            self.assertTrue(self.controller.narrow_edit_claim(
                work, run, ["orders.py", "tests", "web"], ["tests"], None,
            ))
        self.assertEqual(self.row(run_id)["write_paths"], ["tests", "orders.py", "web"])

    def test_takeover_keeps_checkpoint_when_it_wins_a_claim_change(self):
        self.start(reservations=True)
        self.live.omnigent = SimpleNamespace()

        def request(work):
            (work / "orders.py").write_text("# User needs this saved edit\n")
            return {"reply": {"keep_write_paths": ["orders.py"]}}

        self.live.scope_replies["totals"] = request
        save = self.controller.save_checkpoint

        def take_over_after_checkpoint(work, run, name, **options):
            checkpoint = save(work, run, name, **options)
            if name == "scope":
                self.controller.run_action(run["id"], "takeover")
            return checkpoint

        with patch.object(self.controller, "save_checkpoint", side_effect=take_over_after_checkpoint):
            run_id, gate, future = self.started_side(paths=["orders.py", "web"])
            gate.release.set()
            future.result(timeout=5)
        events = self.controller.detail(run_id)["events"]
        saved = next(event for event in events if event["kind"] == "takeover_saved")
        self.assertNotIn("repository_narrowed", [event["kind"] for event in events])
        self.assertEqual(git(self.controller.repo, "show", f"{saved['data']['workspace_sha']}:orders.py"),
                         "# User needs this saved edit")
        self.assertTrue(self.controller.step())
        self.assertEqual((self.controller.takeover_path(run_id) / "orders.py").read_text(),
                         "# User needs this saved edit\n")

    def test_expired_claim_expansion_resumes_the_exact_saved_checkpoint(self):
        self.start(reservations=True)
        self.live.scope_replies["totals"] = lambda _: {"reply": {"keep_write_paths": ["orders.py"]}}
        run_id, gate, first = self.started_side(paths=["orders.py", "web"])
        gate.release.set()
        first.result(timeout=5)
        self.assertEqual(self.row(run_id)["write_paths"], ["orders.py"])
        self.live.gates.pop("totals")
        project_id = self.row(run_id)["project_id"]
        changed = "# Keep this edit when the claim expires\n"

        def request(work):
            (work / "orders.py").write_text(changed)
            return {"reply": {"request_write_paths": ["web"]}}

        self.live.scope_replies["totals"] = request
        save = self.controller.save_checkpoint
        checkpoint = []

        def expire_after_save(work, run, name, **options):
            saved = save(work, run, name, **options)
            if name == "scope":
                checkpoint.append(saved)
                with self.controller.connect(True) as db:
                    db.execute("UPDATE projects SET approved_at=0,max_minutes=5 WHERE id=?", (project_id,))
            return saved

        with patch.object(self.controller, "save_checkpoint", side_effect=expire_after_save):
            self.assertTrue(self.controller.step())
            self.controller.side_stage.future.result(timeout=5)
        events = self.controller.detail(run_id)["events"]
        budget, = [event["data"] for event in events if event["kind"] == "budget_checkpoint"]
        self.assertEqual(budget["workspace_sha"], checkpoint[0])
        self.assertNotIn("repository_expanded", [event["kind"] for event in events])
        self.assertEqual(self.row(run_id)["write_paths"], ["orders.py"])
        self.advance_until(lambda: self.row(run_id)["state"] == "needs_you")
        self.controller.project_action(project_id, "renew", minutes=20)

        def request_after_renewal(work):
            self.assertEqual((work / "orders.py").read_text(), changed)
            return {"reply": {"request_write_paths": ["web"]}}

        self.live.scope_replies["totals"] = request_after_renewal
        self.advance_until(lambda: self.row(run_id)["write_paths"] == ["orders.py", "web"])

    def test_worker_can_request_a_released_path_within_the_approved_plan(self):
        self.start(reservations=True)
        self.live.fixture_edits["names"] = "web/held.tsx"
        self.live.scope_replies["totals"] = lambda _: {"reply": {"keep_write_paths": ["orders.py"]}}
        run_id, gate, future = self.started_side(paths=["orders.py", "web"])
        gate.release.set()
        future.result(timeout=5)
        self.assertEqual(self.row(run_id)["write_paths"], ["orders.py"])
        self.live.scope_replies["totals"] = lambda _: {"reply": {"request_write_paths": ["web"]}}
        requesting = self.live.gates["totals"] = BuilderGate()
        self.assertTrue(self.controller.step())
        self.assertTrue(requesting.started.wait(5))
        requester = self.controller.side_stage.future
        holder_id, holding, holder = self.started_primary(paths=["web"], source="other-source-chat")
        requesting.release.set()
        requester.result(timeout=5)
        self.assertEqual(self.row(run_id)["write_paths"], ["orders.py", "web"])
        self.assertEqual(self.row(run_id)["state"], "build")
        self.assertEqual(self.row(run_id)["repository_blocked_paths"], ["web"])
        self.assertEqual(self.controller.state()["repository_writers"], [
            {"kind": "builder", "run_id": holder_id, "paths": ["web"]},
        ])
        holding.release.set()
        self.assertTrue(holder.result(timeout=5))
        self.assertNotIn("repository_wait", self.row(run_id))

    def test_expansion_does_not_retain_edits_to_an_unclaimed_path(self):
        self.start(reservations=True)
        self.live.scope_replies["totals"] = lambda _: {"reply": {"keep_write_paths": ["orders.py"]}}
        run_id, gate, future = self.started_side(paths=["orders.py", "web"])
        gate.release.set()
        future.result(timeout=5)

        def edit_and_request(work):
            (work / "web").mkdir()
            (work / "web" / "unclaimed.tsx").write_text("Edit before asking for the path\n")
            return {"reply": {"request_write_paths": ["web"]}}

        self.live.gates.pop("totals")
        self.live.scope_replies["totals"] = edit_and_request
        self.assertTrue(self.controller.step())
        self.controller.side_stage.future.result(timeout=5)
        details = self.controller.detail(run_id)
        self.assertEqual(details["run"]["state"], "needs_you")
        self.assertEqual(details["run"]["write_paths"], ["orders.py"])
        self.assertIn("web/unclaimed.tsx", details["run"]["error"])
        self.assertNotIn("Approve a revised Send off plan", details["run"]["error"])
        rejection = next(event for event in reversed(details["events"]) if event["kind"] == "error")
        self.assertEqual(rejection["data"]["stage"], "build")
        checkpoint = rejection["data"]["workspace_sha"]
        self.assertEqual(git(self.controller.repo, "ls-tree", checkpoint, "--", "web/unclaimed.tsx"), "")
        self.assertNotIn("repository_expanded", [event["kind"] for event in details["events"]])

    def test_repair_edit_rejection_retries_from_the_last_approved_candidate(self):
        self.start(reservations=True)
        self.live.fixture_edits["totals"] = "orders.py"
        run_id, gate, future = self.started_side(paths=["orders.py", "web"])
        gate.release.set()
        future.result(timeout=5)
        run = self.row(run_id)
        candidate = run["candidate_sha"]
        self.assertIsNotNone(candidate)
        with self.controller.connect(True) as db:
            db.execute("""UPDATE runs SET state='build',round=1,repair_round=1,repair_attempt=attempt,
                edit_paths='["orders.py"]' WHERE id=?""", (run_id,))
        self.live.gates.pop("totals")
        self.live.fixture_edits["totals"] = "web/released.tsx"
        self.assertTrue(self.controller.step())
        rejected = self.row(run_id)
        self.assertEqual(rejected["state"], "needs_you")
        self.assertEqual(rejected["candidate_sha"], candidate)
        self.assertIn("web/released.tsx", rejected["error"])
        chat = ChatFactory(self.controller, "shared-source-chat")
        self.assertTrue(chat.state()["projects"][0]["tasks"][0]["run"]["retry_claim"])
        chat.action("retry_claim", run["project_id"], run_id=run_id, attempt=run["attempt"], candidate_sha=candidate)

        def repair(work):
            self.assertEqual(git(work, "rev-parse", "HEAD"), candidate)
            self.assertFalse((work / "web" / "released.tsx").exists())
            (work / "orders.py").write_text("Recovered approved workspace\n")
            return {}

        self.live.scope_replies["totals"] = repair
        self.assertTrue(self.controller.step())
        resumed = self.row(run_id)
        self.assertEqual(resumed["state"], "verify")
        self.assertEqual(resumed["round"], 1)
        self.assertNotEqual(resumed["candidate_sha"], candidate)
        self.assertEqual(git(self.controller.repo, "show", f"{resumed['candidate_sha']}:orders.py"),
                         "Recovered approved workspace")

    def test_retry_claim_binds_the_saved_candidate_and_attempt(self):
        self.start(reservations=True)
        self.live.fixture_edits["totals"] = "orders.py"
        run_id, gate, future = self.started_side(paths=["orders.py", "tests"])
        gate.release.set()
        future.result(timeout=5)
        run = self.row(run_id)
        candidate = run["candidate_sha"]
        self.assertIsNotNone(candidate)
        error = "Changes outside approved edit paths: 'orders.py'"
        with self.controller.connect(True) as db:
            db.execute("""UPDATE runs SET state='needs_you',round=1,repair_round=1,repair_attempt=attempt,
                error=? WHERE id=?""", (error, run_id))
            self.controller.event(db, run_id, "error", error, stage="build", attempt=run["attempt"], round=1,
                                  candidate_sha=candidate, base_sha=run["base_sha"], workspace_sha=None)
        chat = ChatFactory(self.controller, "shared-source-chat")
        status = chat.state()["projects"][0]["tasks"][0]["run"]
        self.assertTrue(status["retry_claim"])
        for attempt, sha in ((run["attempt"] + 1, candidate), (run["attempt"], run["base_sha"])):
            with self.subTest(attempt=attempt, candidate=sha), self.assertRaises(Conflict):
                chat.action("retry_claim", run["project_id"], run_id=run_id, attempt=attempt, candidate_sha=sha)
        self.assertEqual(self.row(run_id)["state"], "needs_you")

        chat.action("retry_claim", run["project_id"], run_id=run_id, attempt=run["attempt"], candidate_sha=candidate)
        resumed = self.row(run_id)
        self.assertEqual(resumed["state"], "build")
        for key in ("attempt", "base_sha", "candidate_sha", "write_paths"):
            self.assertEqual(resumed[key], run[key])
        self.assertEqual((resumed["round"], resumed["repair_round"], resumed["repair_attempt"]), (1, 1, run["attempt"]))
        self.assertNotIn("retry_claim", chat.state()["projects"][0]["tasks"][0]["run"])
        with self.assertRaises(Conflict):
            chat.action("retry_claim", run["project_id"], run_id=run_id, attempt=run["attempt"], candidate_sha=candidate)

    def test_resumed_worker_cannot_include_a_released_path(self):
        self.start(reservations=True)
        self.live.scope_replies["totals"] = lambda _: {"reply": {"keep_write_paths": ["orders.py"]}}
        first, gate, future = self.started_side(paths=["orders.py", "web"])
        gate.release.set()
        future.result(timeout=5)
        self.live.fixture_edits["totals"] = "web/released.tsx"
        self.assertTrue(self.controller.step())
        self.controller.side_stage.future.result(timeout=5)
        run = self.row(first)
        self.assertEqual(run["state"], "needs_you")
        self.assertIn("web/released.tsx", run["error"])
        self.assertIsNone(run["candidate_sha"])

    def test_unconfirmed_cleanup_holds_the_reservation_until_recovery(self):
        self.start(reservations=True)
        first, gate, future = self.started_side(error=WorkerFenceError("Unconfirmed teardown"))
        second = self.approve(1, "backup", "another-source-chat")
        gate.release.set()
        future.result(timeout=3)
        self.assertEqual(self.row(first)["worker_fence"], "docker")
        self.assertFalse(self.controller.step())
        self.controller.recover_repository_writer()
        self.assertTrue(self.row(second)["repository_wait"])
        self.assertEqual(self.row(second)["repository_blocker_run_ids"], [first])
        self.controller.recover_fences(("docker",))
        self.controller.recover_repository_writer()
        self.assertEqual(self.controller.state()["repository_writers"], [])
        self.assertNotIn("repository_blocker_run_ids", self.row(second))
        self.assertTrue(self.controller.step())

    def test_shared_user_workspace_or_credentials_cannot_open_a_second_slot(self):
        self.start()
        _, gate, side = self.started_side()
        second = self.approve(1, "backup")
        routes = self.controller.accounts.routes
        primary, backup = routes["primary"], routes["backup"]
        for alias in (
            replace(backup, user_id=primary.user_id),
            replace(backup, workspace_id=primary.workspace_id),
            replace(backup, broker=replace(backup.broker, credential_directory=primary.broker.credential_directory)),
        ):
            with self.subTest(alias=alias):
                routes["backup"] = alias
                self.assertFalse(self.controller.step())
                self.assertEqual(self.row(second)["state"], "queued")
        gate.release.set()
        side.result(timeout=3)

    def test_removed_profile_pauses_its_build_and_does_not_block_other_plans(self):
        self.start()
        first = self.approve(0, "primary")
        second = self.approve(1, "backup")
        self.assertTrue(self.controller.step())
        self.assertEqual(self.row(first)["state"], "build")
        self.controller.profiles.items.pop("primary")
        self.assertTrue(self.controller.step())
        self.assertEqual(self.row(first)["state"], "needs_you")
        self.assertIn("available Factory profile", self.row(first)["error"])
        self.assertTrue(self.controller.step())
        self.assertEqual(self.row(second)["state"], "build")
        self.assertTrue(self.controller.step())
        self.controller.side_stage.future.result(timeout=3)
        self.assertEqual(self.row(second)["state"], "verify")

    def test_stop_waits_for_side_builder_and_shutdown_joins_it(self):
        self.start()
        first, gate, side = self.started_side()
        self.controller.project_action(self.row(first)["project_id"], "stop")
        self.assertTrue(gate.cancel())
        self.assertFalse(self.controller.step())
        self.assertEqual(self.row(first)["state"], "stopping")
        close = self.callers.submit(self.controller.close_verification)
        with self.assertRaises(TimeoutError):
            close.result(timeout=0.2)
        gate.release.set()
        close.result(timeout=3)
        side.result(timeout=3)
        self.assertTrue(self.controller.step())
        self.assertEqual(self.row(first)["state"], "cancelled")
        self.assertIsNone(self.row(first)["candidate_sha"])

    def test_known_side_fence_blocks_already_active_primary_before_durable_recording(self):
        self.start()
        first, side_gate, side = self.started_side(error=WorkerFenceError("fixture teardown was not confirmed"))
        second, primary_gate, primary = self.started_primary()
        recording = Event()
        connect = self.controller.connect

        def observe_fence_write(*args):
            if args == (True,) and self.controller.fence_recording.locked():
                recording.set()
            return connect(*args)

        with connect(True), patch.object(self.controller, "connect", observe_fence_write):
            side_gate.release.set()
            self.assertTrue(recording.wait(3))
            self.assertTrue(primary_gate.cancel())
            primary_gate.release.set()
        side.result(timeout=3)
        self.assertTrue(primary.result(timeout=3))
        self.assertEqual(self.row(first)["worker_fence"], "docker")
        self.assertEqual(self.row(second)["state"], "build")
        self.assertIsNone(self.row(second)["candidate_sha"])
        self.assertEqual(git(self.controller.repo, "for-each-ref", f"refs/heads/evidence/{second}"), "")
        self.assertFalse(self.controller.step())
        self.assertEqual(self.live.published, [])
