"""Restart ownership stays tied to the runtime that actually fenced the workers."""
import asyncio
import fcntl
import hashlib
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from factory.engine import Controller
from factory.live import FactoryLive


ORIGINAL = "a" * 64
REPLACEMENT = "b" * 64


class RuntimeFingerprintTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.spool = self.root / "spool"
        self.spool.mkdir(mode=0o700)
        self.live = object.__new__(FactoryLive)
        self.live.docker = ["docker", "--host", "unix:///run/user/1000/docker.sock"]
        self.live.container_label = "private-factory=" + "f" * 32
        self.live.omnigent = SimpleNamespace(
            url="http://127.0.0.1:3010", spool=self.spool, control=SimpleNamespace(spool=self.spool),
        )

    def test_daemon_identity_not_socket_alias_identifies_runtime(self):
        with patch("factory.live.execute", return_value=(0, "d3793d7a-e647-4149-9d68-cdd16a486c41\n")) as docker:
            original = self.live.worker_runtime_fingerprint()
            self.live.docker = ["docker", "--host", "unix:///tmp/alias.sock"]
            self.assertEqual(self.live.worker_runtime_fingerprint(), original)
            self.assertEqual(docker.call_args.args[0][-3:], ["info", "--format", "{{.ID}}"])
            docker.return_value = (0, "cca95a59-0117-41fb-af8c-2d3da5d58cab\n")
            self.assertNotEqual(self.live.worker_runtime_fingerprint(), original)

    def test_replaced_spool_and_changed_cleanup_namespace_or_endpoint_change_fingerprint(self):
        with patch("factory.live.execute", return_value=(0, "d3793d7a-e647-4149-9d68-cdd16a486c41")):
            original = self.live.worker_runtime_fingerprint()
            self.spool.rename(self.root / "old-spool")
            self.spool.mkdir(mode=0o700)
            replaced = self.live.worker_runtime_fingerprint()
            self.assertNotEqual(replaced, original)

            with patch.object(self.live, "container_label", "private-factory=" + "c" * 32):
                self.assertNotEqual(self.live.worker_runtime_fingerprint(), replaced)
            with patch.object(self.live.omnigent, "url", "http://127.0.0.1:3012"):
                self.assertNotEqual(self.live.worker_runtime_fingerprint(), replaced)

    def test_unavailable_or_unidentified_daemon_cannot_be_fingerprinted(self):
        for result in ((1, "not connected"), (0, ""), (0, "<no value>")):
            with self.subTest(result=result), patch("factory.live.execute", return_value=result):
                with self.assertRaises(RuntimeError):
                    self.live.worker_runtime_fingerprint()


class RuntimeRecoveryTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        settings = {
            "FACTORY_PASSWORD": "fixture-password-for-recovery-tests", "FACTORY_STAGE_TOKEN": "",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "",
        }
        environment = patch.dict(os.environ, settings)
        environment.start()
        self.addCleanup(environment.stop)
        self.controller = Controller(self.root)
        self.addCleanup(self.controller.telemetry.close)
        project = self.controller.create({"title": "Fixture", "goal": "Check restart", "mode": "pr"})
        self.controller.project_action(project["id"], "approve", project["revision"])
        with self.controller.connect() as database:
            self.run_id = database.execute(
                "SELECT id FROM runs WHERE project_id=?", (project["id"],)
            ).fetchone()[0]

    def set_run(self, state, fence=None):
        with self.controller.connect(True) as database:
            database.execute(
                "UPDATE runs SET state=?, worker_fence=? WHERE id=?", (state, fence, self.run_id)
            )

    def run_fence(self):
        with self.controller.connect() as database:
            return database.execute("SELECT worker_fence FROM runs WHERE id=?", (self.run_id,)).fetchone()[0]

    def app_with_runtime(self, fingerprint, *, cleanup=None):
        from factory.app import make_app

        live = SimpleNamespace(
            omnigent=None, worker_runtime_fingerprint=Mock(return_value=fingerprint),
            clean_orphan_containers=cleanup if cleanup is not None else Mock(),
        )
        app = make_app(self.root, {"live": {"fixture": True}}, worker=False)
        return app, live

    def persisted_sqlite(self):
        return {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in self.root.glob("factory.sqlite3*")}

    def reject_startup(self, fingerprint, message):
        app, live = self.app_with_runtime(fingerprint)

        async def start():
            async with app.router.lifespan_context(app):
                self.fail("Unsafe runtime migration reached application readiness")

        before = self.persisted_sqlite()
        with patch("factory.live.FactoryLive", return_value=live), self.assertRaisesRegex(RuntimeError, message):
            asyncio.run(start())
        live.clean_orphan_containers.assert_not_called()
        self.assertEqual(self.persisted_sqlite(), before)

    def leave_hot_transaction(self, journal_mode):
        # An abrupt local process exit leaves a real hot journal or WAL, with no close/checkpoint.
        program = """
import os
import sqlite3
import sys

db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA journal_mode=" + sys.argv[2])
if sys.argv[2] == "wal":
    db.execute("UPDATE worker_runtime SET clean=0 WHERE id=1")
    db.commit()
else:
    db.execute("CREATE TABLE spill (padding BLOB)")
    db.execute("INSERT INTO spill VALUES (zeroblob(262144))")
    db.commit()
    db.execute("PRAGMA cache_size=2")
    db.execute("UPDATE worker_runtime SET fingerprint=? WHERE id=1", (sys.argv[3],))
    db.execute("UPDATE spill SET padding=randomblob(262144)")
os._exit(0)
"""
        subprocess.run([sys.executable, "-c", program, self.controller.database, journal_mode, REPLACEMENT],
                       check=True, timeout=10)

    def test_rejected_current_startup_preserves_existing_database_and_schema(self):
        self.controller.record_worker_runtime(ORIGINAL, clean=False)
        with self.controller.connect() as db:
            db.execute("ALTER TABLE runs DROP COLUMN repair_attempt")
            db.execute("PRAGMA journal_mode=DELETE")
        self.reject_startup(REPLACEMENT, "runtime changed after an unclean shutdown")

    def test_rejected_legacy_startup_preserves_missing_runtime_table_and_fence_column(self):
        self.set_run("build")
        with self.controller.connect() as db:
            db.execute("DROP TABLE worker_runtime")
            db.execute("ALTER TABLE runs DROP COLUMN worker_fence")
        self.reject_startup(REPLACEMENT, "previous Factory release has interrupted work")

    def test_queued_legacy_database_migrates_after_check(self):
        with self.controller.connect() as db:
            db.execute("DROP TABLE worker_runtime")
            db.execute("ALTER TABLE runs DROP COLUMN worker_fence")
        self.recover_on_original_runtime()

    def test_runtime_check_happens_only_after_the_controller_lock_is_held(self):
        app, live = self.app_with_runtime(ORIGINAL)

        async def start():
            async with app.router.lifespan_context(app):
                self.fail("Controller startup bypassed its data-directory lock")

        before = self.persisted_sqlite()
        with (self.root / "controller.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch("factory.live.FactoryLive", return_value=live), self.assertRaisesRegex(RuntimeError, "already owns"):
                asyncio.run(start())
        live.worker_runtime_fingerprint.assert_not_called()
        self.assertEqual(self.persisted_sqlite(), before)

    def test_hot_rollback_preserves_rejected_source_and_recovers_on_original_runtime(self):
        self.set_run("needs_you", fence="docker")
        self.controller.record_worker_runtime(ORIGINAL, clean=False)
        self.leave_hot_transaction("delete")
        self.assertIn(REPLACEMENT.encode(), self.controller.database.read_bytes())
        self.assertGreater((self.root / "factory.sqlite3-journal").stat().st_size, 512)
        self.reject_startup(REPLACEMENT, "runtime changed after an unclean shutdown")
        self.recover_on_original_runtime()

    def test_committed_wal_preserves_rejected_source_and_recovers_on_original_runtime(self):
        self.set_run("needs_you", fence="docker")
        self.controller.record_worker_runtime(ORIGINAL, clean=True)
        self.leave_hot_transaction("wal")
        self.assertGreater((self.root / "factory.sqlite3-wal").stat().st_size, 32)
        self.reject_startup(REPLACEMENT, "runtime changed after an unclean shutdown")
        self.recover_on_original_runtime()

    def recover_on_original_runtime(self):
        cleanup = Mock()
        app, live = self.app_with_runtime(ORIGINAL, cleanup=cleanup)

        async def start():
            async with app.router.lifespan_context(app):
                self.assertIsNone(self.run_fence())

        with patch("factory.live.FactoryLive", return_value=live):
            asyncio.run(start())
        self.assertEqual(cleanup.call_count, 2)
        with self.controller.connect() as db:
            self.assertEqual(tuple(db.execute("SELECT fingerprint, clean FROM worker_runtime").fetchone()), (ORIGINAL, 1))

    def test_legacy_queue_is_safe_but_legacy_active_stage_or_fence_is_unknown(self):
        self.controller.check_worker_runtime(ORIGINAL)
        for state in ("build", "verify", "review", "publish", "stopping"):
            with self.subTest(state=state):
                self.set_run(state)
                with self.assertRaises(RuntimeError):
                    self.controller.check_worker_runtime(ORIGINAL)
        self.set_run("needs_you", fence="docker")
        with self.assertRaises(RuntimeError):
            self.controller.check_worker_runtime(ORIGINAL)

    def test_dirty_migration_is_rejected_even_without_an_active_run(self):
        self.set_run("draft")
        self.controller.record_worker_runtime(ORIGINAL, clean=False)
        reopened = Controller(self.root)
        self.addCleanup(reopened.telemetry.close)
        reopened.check_worker_runtime(ORIGINAL)
        with self.assertRaises(RuntimeError):
            reopened.check_worker_runtime(REPLACEMENT)
        reopened.check_worker_runtime(ORIGINAL)
        reopened.record_worker_runtime(ORIGINAL, clean=True)
        reopened.check_worker_runtime(REPLACEMENT)

    def test_live_data_cannot_silently_start_in_demo_mode(self):
        self.controller.record_worker_runtime(ORIGINAL, clean=True)
        with self.assertRaises(RuntimeError):
            self.controller.check_worker_runtime(None)

    def test_app_checks_identity_before_cleanup_or_clearing_fences(self):
        self.set_run("needs_you", fence="docker")
        self.controller.record_worker_runtime(ORIGINAL, clean=False)
        app, live = self.app_with_runtime(REPLACEMENT)

        async def start():
            async with app.router.lifespan_context(app):
                self.fail("Unsafe runtime migration reached application readiness")

        with patch("factory.live.FactoryLive", return_value=live), self.assertRaises(RuntimeError):
            asyncio.run(start())
        live.clean_orphan_containers.assert_not_called()
        self.assertEqual(self.run_fence(), "docker")
        self.controller.check_worker_runtime(ORIGINAL)

    def test_same_runtime_sweeps_before_fence_recovery_and_marks_clean_after_drain(self):
        self.set_run("needs_you", fence="docker")
        self.controller.record_worker_runtime(ORIGINAL, clean=False)
        fences_at_cleanup = []
        cleanup = Mock(side_effect=lambda: fences_at_cleanup.append(self.run_fence()))
        app, live = self.app_with_runtime(ORIGINAL, cleanup=cleanup)

        async def run():
            async with app.router.lifespan_context(app):
                self.assertIsNone(self.run_fence())
                with self.assertRaises(RuntimeError):
                    self.controller.check_worker_runtime(REPLACEMENT)

        with patch("factory.live.FactoryLive", return_value=live):
            asyncio.run(run())
        self.assertEqual(fences_at_cleanup, ["docker", None])
        self.controller.check_worker_runtime(REPLACEMENT)

    def test_failed_shutdown_cleanup_cannot_authorize_migration(self):
        cleanup = Mock(side_effect=[None, RuntimeError("fixture cleanup unavailable")])
        app, live = self.app_with_runtime(ORIGINAL, cleanup=cleanup)

        async def run():
            async with app.router.lifespan_context(app):
                self.assertEqual(cleanup.call_count, 1)

        with patch("factory.live.FactoryLive", return_value=live):
            try:
                asyncio.run(run())
            except RuntimeError as error:
                self.assertIn("fixture cleanup unavailable", str(error))
        self.assertEqual(cleanup.call_count, 2)
        self.controller.check_worker_runtime(ORIGINAL)
        with self.assertRaises(RuntimeError):
            self.controller.check_worker_runtime(REPLACEMENT)

    def test_replaced_daemon_cannot_confirm_shutdown_cleanup(self):
        app, live = self.app_with_runtime(ORIGINAL)
        live.worker_runtime_fingerprint.side_effect = [ORIGINAL, REPLACEMENT]

        async def run():
            async with app.router.lifespan_context(app):
                pass

        with patch("factory.live.FactoryLive", return_value=live), self.assertRaises(RuntimeError):
            asyncio.run(run())
        live.clean_orphan_containers.assert_called_once_with()
        with self.assertRaises(RuntimeError):
            self.controller.check_worker_runtime(REPLACEMENT)
