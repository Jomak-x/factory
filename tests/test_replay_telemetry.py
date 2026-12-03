"""Regression coverage for clean-control replay and optional tracing."""
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from factory.engine import Controller
from factory.telemetry import Telemetry


class TraceRecorder:
    def __init__(self):
        self.finished = []
        self.active = None

    @contextmanager
    def start_as_current_span(self, name, *, attributes, **_):
        span = TraceSpan(name, attributes)
        self.active = span
        try:
            yield span
        finally:
            self.active = None
            self.finished.append(span)


class TraceSpan:
    def __init__(self, name, attributes):
        self.name = name
        self.attributes = attributes

    def is_recording(self):
        return True

    def set_attribute(self, key, value):
        self.attributes[key] = value

    def set_attributes(self, attributes):
        self.attributes.update(attributes)


class DigestTracingTests(unittest.TestCase):
    def test_stage_and_planning_require_sha256_digests(self):
        with patch.dict("os.environ", clear=True):
            telemetry = Telemetry()
        recorder = TraceRecorder()
        telemetry.tracer = recorder
        repository = "owner/repo"
        for value, is_object_id, is_digest in (
            ("a" * 40, True, False),
            ("b" * 64, True, True),
            ("g" * 64, False, False),
        ):
            with self.subTest(value=value):
                project = {
                    "chat_snapshot": {"label": repository, "checks_sha256": value},
                    "profile_signature": value,
                }
                run = {
                    "project_id": "project", "id": "run", "attempt": 1, "round": 1,
                    "state": "build", "base_sha": value, "candidate_sha": value,
                    "pr": {"commit": value},
                }
                with telemetry.stage(run, project) as stage:
                    telemetry.stage_result(stage, run, project, "recorded")
                with telemetry.planning(repository, value, value) as planning:
                    pass
                for span in (stage, planning):
                    self.assertEqual(span.attributes["factory.repository"], repository)
                    self.assertEqual(span.attributes.get("factory.commit.base_sha"), value if is_object_id else None)
                    self.assertEqual(span.attributes.get("factory.plan.profile_sha256"), value if is_digest else None)
                self.assertEqual(
                    stage.attributes.get("factory.plan.checks_sha256"), value if is_digest else None,
                )
                for attribute in ("factory.commit.candidate_sha", "factory.pull_request.head_sha"):
                    self.assertEqual(stage.attributes.get(attribute), value if is_object_id else None)


class ReplayTracingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.engine = Controller(self.temp.name)

    def draft(self):
        create = self.engine.create({
            "title": "Protect order totals", "goal": "Handle missing lists", "mode": "pr",
        }, "chat-456", snapshot=self.engine.repository_receipt())
        self.engine.project_action(create["id"], "approve", 1)
        for _ in range(20):
            if not self.engine.step():
                break
        else:
            self.fail("Fixture run did not settle")
        run = self.engine.state()["projects"][0]["tasks"][0]["run"]
        self.assertEqual(run["state"], "draft")
        return run

    def test_pinned_clean_control_guards_replay_proposal(self):
        run = self.draft()
        replay = self.engine.replay(run["id"])
        control = replay["control"]
        self.assertEqual(control["status"], "passed")
        self.assertEqual(control["base_sha"], run["base_sha"])
        self.assertEqual([check["name"] for check in control["checks"]], ["preserve non-empty totals"])
        self.assertEqual(replay["provenance"]["approved_revision"], 1)
        self.assertEqual(replay["provenance"]["source_session"], "chat-456")
        self.assertEqual(replay["proposed"]["candidate_sha"], run["pr"]["commit"])
        self.assertEqual(Controller(self.temp.name).state()["replays"][0], replay)

        protected_checks = self.engine.demo_checks

        def broken_control(work, task, cancel):
            checks = protected_checks(work, task, cancel)
            if work.name == "control":
                checks[1]["code"] = 1
            return checks

        with patch.object(self.engine, "demo_checks", broken_control):
            failed_control = self.engine.replay(run["id"])
        self.assertEqual(failed_control["control"]["status"], "failed")
        proposal = self.engine.propose_improvement(failed_control["id"])
        project = next(p for p in self.engine.state()["projects"] if p["id"] == proposal["id"])
        self.assertEqual(project["title"], "Investigate the replay results")
        self.assertIn("Clean control: failed", project["goal"])
        self.assertIsNone(project["approved_revision"])

    def test_migration_preserves_replays_without_a_control(self):
        database = self.engine.database
        with sqlite3.connect(database) as connection:
            connection.execute("DROP TABLE replays")
            connection.execute("""CREATE TABLE replays (
                id TEXT PRIMARY KEY, case_name TEXT NOT NULL, created_at TEXT NOT NULL,
                baseline TEXT NOT NULL, proposed TEXT NOT NULL
            )""")
            failure = {"passed": 0, "checks": [{"name": "fixture", "code": 1}]}
            fixed = {"passed": 1, "checks": [{"name": "fixture", "code": 0}]}
            connection.execute("INSERT INTO replays VALUES(?,?,?,?,?)", (
                "legacy-comparison", "Legacy replay", "2026-01-01",
                json.dumps(failure), json.dumps(fixed),
            ))
        reopened = Controller(Path(self.temp.name))
        legacy = reopened.state()["replays"][0]
        self.assertEqual(legacy["baseline"], failure)
        self.assertEqual(legacy["proposed"], fixed)
        self.assertIsNone(legacy["control"])
        self.assertIsNone(legacy["provenance"])
        proposal = reopened.propose_improvement(legacy["id"])
        self.assertEqual(reopened.state()["projects"][0]["id"], proposal["id"])
        self.assertEqual(reopened.state()["projects"][0]["title"], "Investigate the replay results")

    def test_trace_links_chat_plan_reported_usage_commit_draft_and_replay(self):
        recorder = TraceRecorder()
        self.engine.telemetry.tracer = recorder
        self.engine.telemetry.current_span = lambda: recorder.active
        advance = self.engine.advance

        def advance_with_reported_usage(run, project, task, dependencies):
            if run["state"] == "build":
                self.engine.telemetry.record_model("codex-fixture", {
                    "input_tokens": 90, "output_tokens": 12, "total_tokens": 102,
                    "prompt": "must never appear in telemetry", "billed_amount": 0.01,
                })
            advance(run, project, task, dependencies)

        with patch.object(self.engine, "advance", advance_with_reported_usage):
            run = self.draft()
        replay = self.engine.replay(run["id"])
        stages = [span.attributes for span in recorder.finished if span.name == "factory.stage"]
        build = next(attributes for attributes in stages if attributes["factory.stage.name"] == "build")
        publish = next(attributes for attributes in stages if attributes["factory.stage.name"] == "publish")
        self.assertEqual(build["factory.model.route_id"], "codex-fixture")
        self.assertEqual(build["gen_ai.usage.input_tokens"], 90)
        self.assertEqual(build["gen_ai.usage.output_tokens"], 12)
        self.assertEqual(build["factory.model.usage.total_tokens"], 102)
        self.assertNotIn("must never appear", str(build))
        self.assertEqual(publish["factory.chat.session_id"], "chat-456")
        self.assertEqual(publish["factory.plan.revision"], 1)
        self.assertEqual(publish["factory.commit.base_sha"], run["base_sha"])
        self.assertEqual(publish["factory.commit.candidate_sha"], run["candidate_sha"])
        self.assertEqual(publish["factory.pull_request.number"], run["pr"]["number"])
        self.assertEqual(publish["factory.pull_request.head_sha"], run["pr"]["commit"])
        self.assertEqual(publish["factory.stage.outcome"], "recorded")
        comparison = next(span.attributes for span in recorder.finished if span.name == "factory.replay")
        self.assertEqual(comparison["factory.run.id"], run["id"])
        self.assertEqual(comparison["factory.replay.id"], replay["id"])
        self.assertEqual(comparison["factory.replay.control.status"], "passed")

