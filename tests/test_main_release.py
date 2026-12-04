import io
import json
from pathlib import Path
import sqlite3
import tarfile
import tempfile
import unittest
from unittest.mock import Mock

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
        self.root.mkdir()
        (self.root / "backups").mkdir()
        self.releases = self.root / "releases"
        self.releases.mkdir()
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
        services = Mock()
        release.stage(self.bundle(), self.directory, MAIN, DIGEST, installer=Mock())

        def health():
            if self.pin.resolve() == self.directory:
                for path in self.config["state"]:
                    (path / "old").write_text("changed by candidate")
                raise RuntimeError("failed health")

        services.healthy.side_effect = health
        with self.assertRaisesRegex(RuntimeError, "failed health"):
            release.activate(self.config, services, self.directory, self.github)
        self.assertEqual(self.pin.resolve(), self.previous)
        for path in self.config["state"]:
            self.assertEqual((path / "old").read_text(), path.name)
        self.assertEqual(len(list(self.path.glob(".factory-rollback-*/attempt/old"))), 2)
        self.assertFalse((self.root / "promotion.json").exists())
        self.assertEqual(services.stop.call_count, 2)
        self.assertEqual(services.start.call_count, 2)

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


if __name__ == "__main__":
    unittest.main()
