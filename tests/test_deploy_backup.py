"""Portable backup checks with local SQLite and Git evidence."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from deploy.manage import backup, restore
from factory import demo
from factory.chat import ChatFactory
from factory.engine import Controller
from factory.gitops import git


class PortableBackupTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.source = self.root / "source"
        self.archive = self.root / "backup.tar.gz"
        self.destination = self.root / "restored"
        self.diagnostics = StringIO()
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(self.diagnostics))

    def controller(self, *, live=None):
        controller = Controller(self.source, live)
        controller.demo_delay = 0
        self.addCleanup(controller.telemetry.close)
        return controller

    def archive_fixture(self):
        with tarfile.open(self.archive, "w:gz") as bundle:
            bundle.add(self.source, arcname="factory-data")

    def test_valid_snapshot_retains_exact_candidate_and_internal_workspace_links(self):
        controller = self.controller()
        chat = ChatFactory(controller, "fixture-chat")
        chat.stage({"title": "Orders", "goal": "Preserve totals", "mode": "pr", "tasks": demo.TASKS[:1]})
        project, = chat.state()["projects"]
        chat.action("send", project["id"], project["revision"])
        self.assertTrue(controller.step())
        self.assertTrue(controller.step())
        run = chat.state()["projects"][0]["tasks"][0]["run"]
        self.assertEqual(run["state"], "verify")
        controller.record_worker_runtime("safe-fixture", clean=True)
        workspace = self.source / "workspaces" / "operator"
        workspace.mkdir(parents=True)
        command = workspace / "command"
        command.write_text("fixture\n")
        command.chmod(0o700)
        (workspace / "relative").symlink_to("command")
        os.link(command, workspace / "hard-link")

        backup(self.source, self.archive)
        self.source.rename(self.root / "original-moved")
        restore(self.archive, self.destination)
        self.assertEqual(stat.S_IMODE(self.archive.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.destination.stat().st_mode), 0o700)
        restored_workspace = self.destination / workspace.relative_to(self.source)
        self.assertEqual((restored_workspace / "relative").read_text(), "fixture\n")
        self.assertEqual((restored_workspace / "command").stat().st_ino, (restored_workspace / "hard-link").stat().st_ino)
        self.assertEqual(stat.S_IMODE((restored_workspace / "command").stat().st_mode), 0o700)
        reopened = Controller(self.destination)
        self.addCleanup(reopened.telemetry.close)
        self.assertEqual(git(reopened.repo, "rev-parse", f"refs/factory/plans/{project['id']}/1"), run["base_sha"])
        self.assertTrue(reopened.step())
        self.assertEqual(reopened.detail(run["id"])["run"]["state"], "review")

    def test_bare_repository_is_supported(self):
        controller = self.controller()
        demo_repo = self.root / "demo-repository"
        controller.repo.rename(demo_repo)
        git(self.root, "clone", "--mirror", str(demo_repo), str(controller.repo))
        backup(self.source, self.archive)
        restore(self.archive, self.destination)
        self.assertEqual(git(self.destination / "repository", "rev-parse", "--is-bare-repository"), "true")

    def test_fresh_live_database_backups_can_precede_the_repository(self):
        controller = self.controller(live=SimpleNamespace())
        self.assertFalse(controller.repo.exists())
        backup(self.source, self.archive)
        restore(self.archive, self.destination)
        self.assertFalse((self.destination / "repository").exists())

    def test_legacy_database_without_commit_columns_is_supported(self):
        self.source.mkdir()
        with sqlite3.connect(self.source / "factory.sqlite3") as database:
            database.executescript("CREATE TABLE projects(id); CREATE TABLE runs(id,state); CREATE TABLE events(id);")
        backup(self.source, self.archive)
        restore(self.archive, self.destination)
        self.assertTrue((self.destination / "factory.sqlite3").is_file())

    def test_missing_resumable_candidate_is_rejected_before_backup_or_restore(self):
        controller = self.controller()
        older = self.root / "older"
        shutil.copytree(controller.repo, older)
        project = controller.create({"title": "Orders", "goal": "Preserve totals", "mode": "pr"})
        controller.project_action(project["id"], "approve", 1)
        self.assertTrue(controller.step())
        self.assertTrue(controller.step())
        controller.repo.rename(self.root / "retained-current")
        older.rename(controller.repo)
        git(controller.repo, "fsck", "--no-dangling")
        with self.assertRaisesRegex(ValueError, "missing an exact commit"):
            backup(self.source, self.archive)
        self.assertFalse(self.archive.exists())
        self.archive_fixture()
        with self.assertRaisesRegex(ValueError, "missing an exact commit"):
            restore(self.archive, self.destination)
        self.assertFalse(self.destination.exists())
        controller.repo.rename(older)
        with self.assertRaisesRegex(ValueError, "needs a real repository"):
            backup(self.source, self.root / "missing-repo.tar.gz")

    def test_archive_cannot_depend_on_a_staging_sibling(self):
        controller = self.controller()
        sibling = self.root / "git-evidence"
        controller.repo.rename(sibling)
        controller.repo.symlink_to("../git-evidence", target_is_directory=True)
        with tarfile.open(self.archive, "w:gz") as bundle:
            bundle.add(self.source, arcname="factory-data")
            bundle.add(sibling, arcname="factory-data/../git-evidence")
        with self.assertRaisesRegex(ValueError, "inside factory-data"):
            restore(self.archive, self.destination)
        self.assertFalse(self.destination.exists())

    def test_archive_rejects_repo_alternates_while_original_is_available_and_after_it_is_moved(self):
        controller = self.controller()
        outside = self.root / "shared-objects"
        controller.repo.rename(outside)
        git(self.root, "clone", "--shared", str(outside), str(controller.repo))
        self.archive_fixture()
        with self.assertRaisesRegex(ValueError, "cannot use alternates"):
            restore(self.archive, self.destination)
        outside.rename(self.root / "offline-objects")
        with self.assertRaisesRegex(ValueError, "cannot use alternates"):
            restore(self.archive, self.destination)
        self.assertFalse(self.destination.exists())

    def test_enabled_partial_mirror_configuration_is_rejected(self):
        controller = self.controller()
        git(controller.repo, "config", "--local", "remote.origin.promisor", "true")
        with self.assertRaisesRegex(ValueError, "partial mirrors"):
            backup(self.source, self.archive)
        self.assertFalse(self.archive.exists())

        git(controller.repo, "config", "--local", "remote.origin.promisor", "false")
        backup(self.source, self.archive)
        restore(self.archive, self.destination)
        self.assertTrue((self.destination / "repository").is_dir())

    def test_dirty_wal_is_preserved_without_touching_source_and_warns_on_restore(self):
        controller = self.controller()
        script = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA journal_mode=WAL')
db.execute('PRAGMA wal_autocheckpoint=0')
db.execute('INSERT INTO worker_runtime VALUES(1, ?, 0)', ('original-fixture',))
db.commit()
os._exit(0)
"""
        subprocess.run([sys.executable, "-c", script, str(controller.database)], check=True, timeout=10)
        names = [controller.database.with_name(controller.database.name + suffix) for suffix in ("", "-wal", "-shm")]
        source_bytes = [path.read_bytes() for path in names]
        backup(self.source, self.archive)
        self.assertEqual([path.read_bytes() for path in names], source_bytes)
        with tarfile.open(self.archive, "r:gz") as bundle:
            self.assertNotIn("factory-data/factory.sqlite3-shm", bundle.getnames())
        restore(self.archive, self.destination)
        reopened = Controller(self.destination)
        self.addCleanup(reopened.telemetry.close)
        with self.assertRaisesRegex(RuntimeError, "original|previous runtime"):
            reopened.check_worker_runtime("different-fixture")
        reopened.check_worker_runtime("original-fixture")
        self.assertEqual(self.diagnostics.getvalue().count("original runtime and data path"), 2)
