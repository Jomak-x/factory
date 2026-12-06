import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

from deploy.release import main_release as release


MAIN = "a" * 40
PREVIOUS = "b" * 40
UPSTREAM = "c" * 40
DIGEST = "sha256:" + "d" * 64
REPO_ID = 1468972869


class ReleaseArtifactTests(unittest.TestCase):
    def setUp(self):
        self.github = release.GitHub({
            "repository": "Jomak-x/factory", "repository_id": REPO_ID,
            "gh": "/usr/bin/gh", "gh_config_dir": "/private/config",
        })
        self.run = {
            "path": release.WORKFLOW, "event": "push", "head_branch": "main", "head_sha": MAIN,
            "repository": {"id": REPO_ID}, "head_repository": {"id": REPO_ID},
            "id": 42, "run_attempt": 2, "status": "completed", "conclusion": "success",
        }
        self.artifact = {
            "id": 11, "name": f"factory-main-{MAIN}-2", "expired": False, "size_in_bytes": 500,
            "digest": DIGEST,
            "workflow_run": {
                "id": 42, "head_sha": MAIN, "head_branch": "main",
                "repository_id": REPO_ID, "head_repository_id": REPO_ID,
            },
        }

    def test_accepts_successful_main_push_with_matching_digest(self):
        self.github.api = Mock(side_effect=[
            {"workflow_runs": [self.run]}, {"artifacts": [self.artifact]}, self.artifact,
        ])
        self.assertEqual(self.github.artifact(MAIN), (11, DIGEST))
        self.assertIn(f"head_sha={MAIN}", self.github.api.call_args_list[0].args[0])
        self.assertIn("factory-ci.yml/runs", self.github.api.call_args_list[0].args[0])
        self.assertIn(f"factory-main-{MAIN}-2", self.github.api.call_args_list[1].args[0])

    def test_does_not_consider_pr_fork_or_noncurrent_commits(self):
        for change in ({"event": "pull_request"}, {"head_sha": PREVIOUS}, {"head_repository": {"id": 9}}):
            with self.subTest(change=change):
                self.github.api = Mock(return_value={"workflow_runs": [{**self.run, **change}]})
                with self.assertRaisesRegex(ValueError, "configured main"):
                    self.github.artifact(MAIN)

    def test_waits_for_latest_successful_attempt_and_validates_artifact(self):
        self.github.api = Mock(return_value={"workflow_runs": [{**self.run, "conclusion": "failure"}]})
        self.assertIsNone(self.github.artifact(MAIN))
        self.github.api = Mock(side_effect=[
            {"workflow_runs": [self.run]}, {"artifacts": [self.artifact]}, {**self.artifact, "digest": None},
        ])
        with self.assertRaisesRegex(ValueError, "artifact metadata"):
            self.github.artifact(MAIN)

    def test_download_checks_zip_digest_and_contents(self):
        from hashlib import sha256
        from zipfile import ZipFile

        content = io.BytesIO()
        with ZipFile(content, "w") as archive:
            archive.writestr(release.BUNDLE_NAME, b"release bytes")
        data = content.getvalue()
        self.github.api = Mock(side_effect=lambda _path, output: output.write(data))
        with tempfile.TemporaryDirectory() as folder:
            bundle = Path(folder) / release.BUNDLE_NAME
            self.github.download((11, "sha256:" + sha256(data).hexdigest()), bundle)
            self.assertEqual(bundle.read_bytes(), b"release bytes")
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, "digest"):
                self.github.download((11, DIGEST), Path(folder) / release.BUNDLE_NAME)


class ReleaseLifecycleTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.path = Path(workspace.name).resolve()
        self.root = self.path / "deployment"
        self.root.mkdir(mode=0o700)
        (self.root / "backups").mkdir(mode=0o700)
        self.releases = self.root / "releases"
        self.releases.mkdir(mode=0o700)
        self.directory = self.releases / MAIN
        self.factory = self.path / "factory-data"
        self.omnigent = self.path / "omnigent-data"
        self.config = {"root": self.root, "state": [self.factory, self.omnigent], "factory_data": self.factory}
        self.github = Mock(main=Mock(return_value=MAIN))
        for path in self.config["state"]:
            path.mkdir()
            (path / "old").write_text(path.name)
        self.pin = self.root / "current"
        self.previous = self.releases / PREVIOUS
        self.previous.mkdir()
        (self.previous / "installed.json").write_text("{}")
        self.pin.symlink_to(self.previous)

    def bundle(self, pin=UPSTREAM, unsafe=None):
        manifest = {"schema": 1, "factory_commit": MAIN, "omnigent_commit": UPSTREAM,
                    "omnigent_tree": "e" * 40, "python": "3.12", "platform": "linux-x86_64"}
        bundle = self.path / release.BUNDLE_NAME
        with tarfile.open(bundle, "w:gz") as archive:
            for name, data in (("manifest.json", json.dumps(manifest)), ("factory/deploy/release/omnigent.ref", pin)):
                content = data.encode()
                member = tarfile.TarInfo(name)
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))
            if unsafe:
                archive.addfile(unsafe)
        return bundle

    def test_stage_refuses_wrong_pin_symlink_or_traversal(self):
        install = Mock()
        for bundle in (
            lambda: self.bundle(pin=PREVIOUS),
            lambda: self.bundle(unsafe=tarfile.TarInfo("factory/../../escape")),
        ):
            with self.assertRaises(ValueError):
                release.stage(bundle(), self.directory, MAIN, DIGEST, installer=install)
            self.assertFalse(self.directory.exists())
        link = tarfile.TarInfo("factory/escape")
        link.type = tarfile.SYMTYPE
        link.linkname = "/tmp"
        with self.assertRaisesRegex(ValueError, "unsupported"):
            release.stage(self.bundle(unsafe=link), self.directory, MAIN, DIGEST, installer=install)
        install.assert_not_called()

    def test_stage_and_activate_without_moving_persistent_data(self):
        install = Mock()
        receipt = release.stage(self.bundle(), self.directory, MAIN, DIGEST, installer=install)
        self.assertEqual(receipt["artifact_digest"], DIGEST)
        with self.assertRaisesRegex(ValueError, "current successful build"):
            release.stage(self.bundle(), self.directory, MAIN, "sha256:" + "0" * 64, installer=install)
        install.assert_called_once_with(self.directory)
        services = Mock()
        release.activate(self.config, services, self.directory, self.github)
        self.assertEqual(self.pin.resolve(), self.directory)
        self.assertEqual((self.omnigent / "old").read_text(), self.omnigent.name)
        self.assertFalse((self.root / "promotion.json").exists())
        self.assertEqual([call[0] for call in services.mock_calls], ["stop", "start", "healthy"])

    def test_rolls_runtime_and_both_state_directories_back_on_failed_health(self):
        database, edits = self.private_workspace("taken_over")
        services = Mock()
        release.stage(self.bundle(), self.directory, MAIN, DIGEST, installer=Mock())

        def health():
            if self.pin.resolve() == self.directory:
                for path in self.config["state"]:
                    (path / "old").write_text("changed by candidate")
                with sqlite3.connect(database) as db:
                    db.execute("DELETE FROM repository_reservations")
                edits.write_text("candidate edit")
                raise RuntimeError("failed health")

        services.healthy.side_effect = health
        with self.assertRaisesRegex(RuntimeError, "failed health"):
            release.activate(self.config, services, self.directory, self.github)
        self.assertEqual(self.pin.resolve(), self.previous)
        for path in self.config["state"]:
            self.assertEqual((path / "old").read_text(), path.name)
        with sqlite3.connect(database) as db:
            self.assertEqual(db.execute("SELECT run_id,attempt,kind FROM repository_reservations").fetchone(),
                             ("repair", 1, "takeover"))
        self.assertEqual(edits.read_text(), "operator edits")
        self.assertEqual(len(list(self.path.glob(".factory-rollback-*/attempt/old"))), 2)
        self.assertFalse((self.root / "promotion.json").exists())
        self.assertEqual(services.stop.call_count, 2)
        self.assertEqual(services.start.call_count, 2)

    def private_workspace(self, state):
        database = self.factory / "factory.sqlite3"
        with sqlite3.connect(database) as db:
            db.executescript("""
                CREATE TABLE projects (id TEXT, status TEXT, issue_intake INTEGER);
                CREATE TABLE runs (id TEXT, project_id TEXT, state TEXT, attempt INTEGER);
                CREATE TABLE repository_reservations (run_id TEXT, attempt INTEGER, kind TEXT);
                INSERT INTO projects VALUES ('project','paused',0);
                INSERT INTO repository_reservations VALUES ('repair',1,'takeover');
            """)
            db.execute("INSERT INTO runs VALUES ('repair','project',?,1)", (state,))
        checkout = self.factory / "workspaces" / "repair-1"
        checkout.mkdir(parents=True)
        edits = checkout / "orders.py"
        edits.write_text("operator edits")
        return database, edits

    def test_private_workspace_must_be_released_before_switching_releases(self):
        database, edits = self.private_workspace("draft")
        release.stage(self.bundle(), self.directory, MAIN, DIGEST, installer=Mock())
        services = Mock()
        with self.assertRaisesRegex(ValueError, "private repair workspace"):
            release.activate(self.config, services, self.directory, self.github)
        services.stop.assert_not_called()
        with sqlite3.connect(database) as db:
            db.execute("UPDATE runs SET state='taken_over'")
        release.ensure_idle(self.factory)
        with sqlite3.connect(database) as db:
            db.execute("UPDATE runs SET state='draft'")
            db.execute("DELETE FROM repository_reservations")
        release.ensure_idle(self.factory)
        self.assertEqual(edits.read_text(), "operator edits")

    def test_failed_candidate_keeps_new_private_claim_and_checkout_for_recovery(self):
        services = Mock()
        release.stage(self.bundle(), self.directory, MAIN, DIGEST, installer=Mock())
        def fail_with_private_checkout():
            self.private_workspace("awaiting_ci")
            raise RuntimeError("candidate failed health")
        services.healthy.side_effect = fail_with_private_checkout
        with self.assertRaisesRegex(ValueError, "private repair workspace"):
            release.activate(self.config, services, self.directory, self.github)
        self.assertEqual(self.pin.resolve(), self.directory)
        self.assertEqual([call[0] for call in services.mock_calls], ["stop", "start", "healthy", "stop"])
        journal = json.loads((self.root / "promotion.json").read_text())
        self.assertTrue(Path(journal["backup"]).is_dir())
        with sqlite3.connect(self.factory / "factory.sqlite3") as db:
            self.assertEqual(db.execute("SELECT kind FROM repository_reservations").fetchone(), ("takeover",))
        self.assertEqual((self.factory / "workspaces/repair-1/orders.py").read_text(), "operator edits")

    def test_failed_health_protects_a_new_post_merge_handback_without_a_claim(self):
        self.check_private_handback_rollback("merged", released=False)

    def test_failed_health_restores_snapshot_after_post_merge_handback_was_released(self):
        self.check_private_handback_rollback("merged", released=True)

    def test_failed_health_keeps_open_unreserved_checkout_until_released(self):
        self.check_private_handback_rollback("awaiting_ci", released=False)

    def test_failed_health_restores_after_unreserved_draft_checkout_was_released(self):
        self.check_private_handback_rollback("draft", released=True)

    def check_private_handback_rollback(self, state, *, released):
        services = Mock()
        release.stage(self.bundle(), self.directory, MAIN, DIGEST, installer=Mock())

        def fail_health():
            if self.pin.resolve() != self.directory:
                return
            database, edits = self.private_workspace(state)
            with sqlite3.connect(database) as db:
                db.execute("DELETE FROM repository_reservations")
                db.execute("ALTER TABLE runs ADD COLUMN candidate_sha TEXT")
                db.execute("UPDATE runs SET candidate_sha=?", (MAIN,))
                db.execute("CREATE TABLE events (idx INTEGER PRIMARY KEY, run_id TEXT, kind TEXT, data TEXT)")
                db.execute("INSERT INTO events(run_id,kind,data) VALUES ('repair','ci_repair_takeover',?)",
                           (json.dumps({"attempt": 1, "candidate_sha": MAIN, "workspace": str(edits.parent)}),))
                if released:
                    db.execute("INSERT INTO events(run_id,kind,data) VALUES ('repair','repository_released','{}')")
            raise RuntimeError("candidate failed health")

        services.healthy.side_effect = fail_health
        with self.assertRaisesRegex((ValueError, RuntimeError), "candidate failed health" if released else "private repair workspace"):
            release.activate(self.config, services, self.directory, self.github)
        self.assertEqual(self.pin.resolve(), self.previous if released else self.directory)
        self.assertEqual((self.root / "promotion.json").exists(), not released)
        edits = self.factory / "workspaces/repair-1/orders.py"
        if released:
            self.assertFalse(edits.exists())
            self.assertTrue(list(self.path.glob(".factory-rollback-*/attempt/workspaces/repair-1/orders.py")))
        else:
            self.assertEqual(edits.read_text(), "operator edits")

    def test_main_advancing_before_promotion_restarts_previous(self):
        services = Mock()
        self.github.main.return_value = PREVIOUS
        with self.assertRaisesRegex(ValueError, "main advanced"):
            release.activate(self.config, services, self.directory, self.github)
        self.assertEqual(self.pin.resolve(), self.previous)
        self.assertEqual([call[0] for call in services.mock_calls], ["stop", "start"])
        self.assertEqual(list((self.root / "backups").iterdir()), [])

    def test_busy_project_does_not_stop_services(self):
        with sqlite3.connect(self.factory / "factory.sqlite3") as db:
            db.executescript("""
                CREATE TABLE projects (id TEXT, status TEXT, issue_intake INTEGER);
                CREATE TABLE runs (project_id TEXT, state TEXT);
                INSERT INTO projects VALUES ('project', 'active', 0);
                INSERT INTO runs VALUES ('project', 'publish');
            """)
        services = Mock()
        with self.assertRaisesRegex(ValueError, "active dispatch"):
            release.activate(self.config, services, self.directory, self.github)
        services.stop.assert_not_called()

    def test_exited_mayhem_active_work_keeps_release_waiting(self):
        with sqlite3.connect(self.factory / "factory.sqlite3") as db:
            db.executescript("""
                CREATE TABLE projects (id TEXT, status TEXT, issue_intake INTEGER, mayhem_exited INTEGER);
                CREATE TABLE runs (project_id TEXT, state TEXT);
                INSERT INTO projects VALUES ('mayhem', 'complete', 0, 1);
                INSERT INTO runs VALUES ('mayhem', 'review');
            """)
        for state in ("review", "awaiting_ci"):
            with self.subTest(state=state):
                with sqlite3.connect(self.factory / "factory.sqlite3") as db:
                    db.execute("UPDATE runs SET state=?", (state,))
                services = Mock()
                with self.assertRaisesRegex(ValueError, "active dispatch"):
                    release.activate(self.config, services, self.directory, self.github)
                services.stop.assert_not_called()
        with sqlite3.connect(self.factory / "factory.sqlite3") as db:
            db.execute("UPDATE runs SET state='ready_to_publish'")
        release.ensure_idle(self.factory)

    def test_exited_mayhem_awaiting_ci_during_stop_blocks_promotion(self):
        database = self.factory / "factory.sqlite3"
        with sqlite3.connect(database) as db:
            db.executescript("""
                CREATE TABLE projects (id TEXT, status TEXT, issue_intake INTEGER, mayhem_exited INTEGER);
                CREATE TABLE runs (project_id TEXT, state TEXT);
                INSERT INTO projects VALUES ('mayhem', 'complete', 0, 1);
                INSERT INTO runs VALUES ('mayhem', 'ready_to_publish');
            """)

        def begin_awaiting_ci():
            with sqlite3.connect(database) as db:
                db.execute("UPDATE runs SET state='awaiting_ci'")

        services = Mock()
        services.stop.side_effect = begin_awaiting_ci
        with self.assertRaisesRegex(ValueError, "active dispatch"):
            release.activate(self.config, services, self.directory, self.github)
        self.assertEqual([call[0] for call in services.mock_calls], ["stop", "start"])
        self.assertEqual(self.pin.resolve(), self.previous)
        self.assertEqual(list((self.root / "backups").iterdir()), [])

    def test_enrollment_fetches_real_zip_and_only_switches_on_promotion(self):
        from hashlib import sha256
        from zipfile import ZipFile

        bundle = self.bundle()
        zip_path = self.path / "artifact.zip"
        with ZipFile(zip_path, "w") as archive:
            archive.write(bundle, release.BUNDLE_NAME)
        digest = "sha256:" + sha256(zip_path.read_bytes()).hexdigest()
        repo = {"id": REPO_ID, "full_name": "Jomak-x/factory", "default_branch": "main"}
        run = {"id": 42, "run_attempt": 1, "path": release.WORKFLOW, "event": "push", "head_branch": "main",
               "head_sha": MAIN, "status": "completed", "conclusion": "success",
               "repository": repo, "head_repository": repo}
        artifact = {"id": 11, "name": f"factory-main-{MAIN}-1", "expired": False,
                    "size_in_bytes": zip_path.stat().st_size, "digest": digest, "workflow_run": {
                        "id": 42, "head_branch": "main", "head_sha": MAIN,
                        "repository_id": REPO_ID, "head_repository_id": REPO_ID,
                    }}
        replies = {
            "": repo,
            "/git/ref/heads/main": {"ref": "refs/heads/main", "object": {"sha": MAIN}},
            "/actions/workflows/factory-ci.yml/runs": {"workflow_runs": [run]},
            "/actions/runs/42/artifacts": {"artifacts": [artifact]},
            "/actions/artifacts/11": artifact,
        }
        (self.path / "replies.json").write_text(json.dumps(replies))
        gh = self.path / "gh"
        gh.write_text(f"#!{sys.executable}\n" + '''
import json
import os
from pathlib import Path
import sys

assert "GH_TOKEN" not in os.environ and "GITHUB_TOKEN" not in os.environ
assert sys.argv[1:6] == ["api", "--hostname", "github.com", "--method", "GET"]
prefix = "repos/Jomak-x/factory"
assert sys.argv[6].startswith(prefix)
endpoint = sys.argv[6][len(prefix):].split("?", 1)[0]
base = Path(__file__).parent
if endpoint == "/actions/artifacts/11/zip":
    sys.stdout.buffer.write((base / "artifact.zip").read_bytes())
else:
    print(json.dumps(json.loads((base / "replies.json").read_text())[endpoint]))
''')
        gh.chmod(0o700)
        config = {**self.config, "repository": "Jomak-x/factory", "repository_id": REPO_ID,
                  "gh": gh, "gh_config_dir": self.path}
        installer = Mock()
        stage = release.stage
        with (
            patch.dict(os.environ, {"GH_TOKEN": "unused-fixture", "GITHUB_TOKEN": "unused-fixture"}),
            patch.object(release, "stage", side_effect=lambda *args: stage(*args, installer=installer)),
            patch.object(release, "Services") as services,
        ):
            release.update(config, prepare_only=True)
            services.assert_not_called()
            self.assertEqual(self.pin.resolve(), self.previous)
            release.update(config)
        installer.assert_called_once_with(self.directory)
        self.assertEqual(self.pin.resolve(), self.directory)
        self.assertEqual(json.loads((self.directory / "installed.json").read_text())["artifact_digest"], digest)
        self.assertEqual([call[0] for call in services.return_value.mock_calls], ["stop", "start", "healthy"])


if __name__ == "__main__":
    unittest.main()
